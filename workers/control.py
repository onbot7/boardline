#!/usr/bin/env python3
"""Boardline headless controller.

Connects to workers/mirror_worker.py over the unix socket, runs core.Session
(the headless Window logic) and drives Stockfish in a worker thread.  No Qt
imports.  Keys (cbreak stdin): p=play one, a=toggle autoplay, f=find board,
r=reset, q=quit.  The same commands can be written one per line to the
command file (default: <socket>.cmd), plus:
    fen <FEN>        set the tracked position from a FEN
    side white|black flip the played side and reset
    whole on|off     allow pointer touches outside the board
"""

import argparse
import glob
import json
import os
import queue
import select
import shutil
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import chess
import chess.engine

import core
from board import position
from players import MODEL


def derived_path(socket_path, suffix):
    base = socket_path[:-5] if socket_path.endswith('.sock') else socket_path
    return base + suffix


class SocketClient:
    """JSON-lines unix socket client with request/reply and event queue."""

    def __init__(self, path, timeout=20.0):
        self.path = path
        self.events = queue.Queue()
        self.pending = {}
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.next_id = 1
        self.closed = False
        deadline = time.monotonic() + timeout
        last = None
        sock = None
        while time.monotonic() < deadline:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(path)
                break
            except OSError as e:
                last = e
                if sock is not None:
                    sock.close()
                sock = None
                time.sleep(0.1)
        if sock is None:
            raise RuntimeError(f'Cannot connect to worker socket {path}: {last}')
        self.sock = sock
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    @property
    def wake_fd(self):
        return self.wake_r

    def _wake(self):
        try:
            os.write(self.wake_w, b'x')
        except OSError:
            pass

    def _reader(self):
        buf = b''
        while not self.closed:
            try:
                data = self.sock.recv(4096)
            except OSError:
                break
            if not data:
                break
            buf += data
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line.decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    continue
                ev = obj.get('ev')
                if ev in ('reply', 'pong') and 'id' in obj:
                    with self.lock:
                        entry = self.pending.pop(obj['id'], None)
                    if entry is not None:
                        entry['result'] = obj
                        entry['event'].set()
                        continue
                self.events.put(obj)
                self._wake()
        self.closed = True
        with self.lock:
            entries = list(self.pending.values())
            self.pending.clear()
        for entry in entries:
            entry['result'] = {'ev': 'reply', 'ok': False, 'reason': 'worker disconnected'}
            entry['event'].set()
        self.events.put({'ev': 'disconnected'})
        self._wake()

    def _send_json(self, payload):
        data = (json.dumps(payload, separators=(',', ':')) + '\n').encode()
        with self.send_lock:
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                self.closed = True
                return False

    def request(self, cmd, timeout=15.0, **fields):
        with self.lock:
            req_id = self.next_id
            self.next_id += 1
            entry = {'event': threading.Event(), 'result': None}
            self.pending[req_id] = entry
        payload = {'cmd': cmd, 'id': req_id, **fields}
        if not self._send_json(payload):
            with self.lock:
                self.pending.pop(req_id, None)
            raise RuntimeError('Worker socket closed')
        if not entry['event'].wait(timeout):
            with self.lock:
                self.pending.pop(req_id, None)
            raise RuntimeError(f'No reply to {cmd} within {timeout:.1f}s')
        result = entry['result']
        if result is None:
            raise RuntimeError(f'No reply to {cmd}')
        return result

    def send(self, cmd, **fields):
        payload = {'cmd': cmd, **fields}
        self._send_json(payload)

    def drain_events(self):
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                break
        try:
            while os.read(self.wake_r, 4096):
                pass
        except (BlockingIOError, OSError):
            pass
        return out

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        for fd in (getattr(self, 'wake_r', None), getattr(self, 'wake_w', None)):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.wake_r = self.wake_w = None


class FrameProxy:
    """Stand-in for a PIL image: only .size is needed by core.Session."""

    def __init__(self):
        self.size = None

    def __bool__(self):
        return self.size is not None


class RemoteReader:
    """Reader-compatible object fed by mirror_worker stable readings."""

    def __init__(self, reply, device):
        self.device = device
        self.size = tuple(int(v) for v in reply['size'])
        self.box = tuple(int(v) for v in reply['box'])
        self.white = bool(reply['white'])
        opening_fen = reply.get('opening_fen') or reply.get('start_fen')
        start_fen = reply.get('start_fen') or opening_fen
        self.opening = chess.Board(opening_fen)
        self.start_board = chess.Board(start_fen)
        self.turn_inferred = bool(reply.get('turn_inferred', False))
        self.labels = reply.get('labels') or position(self.opening)
        self.set_geometry(self.box, self.white, self.size)

    def set_geometry(self, box, white, size):
        self.box = tuple(int(v) for v in box)
        self.white = bool(white)
        self.size = tuple(int(v) for v in size)
        self.order = [i ^ (56 if self.white else 7) for i in range(64)]
        x, y, right, bottom = self.box
        w, h = right - x, bottom - y
        self.points = [(round(x + (i % 8 + .5) * w / 8),
                        round(y + (i // 8 + .5) * h / 8)) for i in self.order]

    def read(self, image):
        return self.device.latest_placement


class RemoteDevice:
    """Device proxy that forwards frames/touches to mirror_worker.py."""

    remote = True
    error = None

    def __init__(self, client, demo):
        self.client = client
        self.demo = bool(demo)
        self.live = not self.demo
        self.image = FrameProxy()
        self.seq = None  # time-gated like Demo; no per-frame IPC
        self.drag = False
        self.size = None
        self.geometry = None
        self.latest_placement = None
        self.next_uci = None

    def set_size(self, size):
        self.size = tuple(int(v) for v in size)
        self.image.size = self.size

    def set_geometry(self, box, white, size=None):
        self.geometry = (tuple(int(v) for v in box), bool(white))
        if size is not None:
            self.set_size(size)

    def request_geometry(self):
        reply = self.client.request('geometry')
        if not reply.get('ok'):
            raise ValueError(reply.get('reason', 'Board not visible'))
        box = tuple(int(v) for v in reply['box'])
        white = bool(reply['white'])
        self.set_geometry(box, white, reply.get('size'))
        return box, white

    def play(self, points, size):
        move, self.next_uci = self.next_uci, None
        fields = dict(uci=move, points=[[int(x), int(y)] for x, y in points],
                      size=[int(v) for v in size], drag=bool(self.drag))
        if self.demo:
            self.client.send('play', **fields)
            return
        # The worker may have received a different frame since our last
        # board event. Never treat a rejected command as a pending move.
        reply = self.client.request('play', expected=self.latest_placement, **fields)
        if not reply.get('ok'):
            raise RuntimeError(reply.get('reason') or 'Board changed')

    def pointer(self, action, point, size):
        self.client.send('pointer', action=int(action),
                         point=[int(point[0]), int(point[1])],
                         size=[int(v) for v in size])

    def move(self, move):
        self.client.send('play', uci=move.uci(), points=None,
                         size=list(self.size) if self.size else [0, 0], drag=False)

    def find(self, fen=None, white=None):
        fields = {}
        if fen:
            fields['fen'] = fen
        if white is not None:
            fields['white'] = bool(white)
        return self.client.request('find', **fields)

    def set_fen(self, fen, box=None):
        fields = {'fen': fen}
        if box is not None:
            fields['box'] = [int(v) for v in box]
        return self.client.request('set_fen', **fields)

    def calibrate(self, box, white=None, fen=None):
        fields = {'box': [int(v) for v in box]}
        if white is not None:
            fields['white'] = bool(white)
        if fen:
            fields['fen'] = fen
        return self.client.request('calibrate', **fields)

    def reset(self, white):
        return self.client.request('reset', white=bool(white))

    def make_reader(self, reply):
        reader = RemoteReader(reply, self)
        self.set_geometry(reader.box, reader.white, reader.size)
        return reader


class Control:
    TIME_MIN = 0.2
    TIME_MAX = 120.0
    TIME_STEP = 0.5

    def __init__(self, args):
        self.args = args
        self.key_buffer = ''
        self.socket = args.socket
        self.log_path = args.log or f'{args.socket}.log'
        self.status_path = args.status or f'{args.socket}.status'
        self.cmd_path = args.cmd_file or f'{args.socket}.cmd'
        self.state_path = args.state or derived_path(args.socket, '.state.json')
        self.log_file = None
        self.client = None
        self.device = None
        self.session = None
        self.engine = None
        self.pool = None
        self.running = True
        self.stdin_tty = False
        self.old_termios = None
        self.cmd_offset = 0
        self.last_status_write = 0.0
        self.last_state_write = 0.0
        self.last_state_file = 0.0
        self.last_cmd_poll = 0.0
        self.engine_name = ''
        self._shutdown_done = False

    # ------------------------------------------------------------- output

    def open_log(self):
        directory = os.path.dirname(os.path.abspath(self.log_path))
        os.makedirs(directory, exist_ok=True)
        self.log_file = open(self.log_path, 'a', encoding='utf-8')

    def log(self, text):
        lines = str(text).splitlines() or ['']
        stamp = time.strftime('%H:%M:%S  ')
        for line in lines:
            out = stamp + line
            print(out, flush=True)
            if self.log_file and not self.log_file.closed:
                self.log_file.write(out + '\n')
                self.log_file.flush()

    def write_status(self):
        if not self.session:
            return
        snap = self.session.snapshot()
        lines = [
            'Boardline headless',
            f"mode: {snap['mode']}   side at bottom: {snap['side']}   engine: {self.engine_name}",
            f"status: {snap['status']}",
            f"move: {snap['move']}",
            f"auto: {'on' if snap['auto'] else 'off'}   stale: {'yes' if snap['stale'] else 'no'}   "
            f"ready: {'yes' if snap['ready'] else 'no'}   failed: {'yes' if snap['failed'] else 'no'}",
            f"think: {snap['think']:g} s (←/→ adjust)   fen: {snap['fen'] or '-'}",
            f"{snap['moves']}",
            '',
            f"keys: p=play  a=auto  f=find  r=reset  q=quit  ←/→=time   commands: {self.cmd_path}",
            f"worker socket: {self.socket}   log: {self.log_path}",
        ]
        tmp = self.status_path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write('\n'.join(lines) + '\n')
            os.replace(tmp, self.status_path)
        except OSError:
            pass

    def build_state(self):
        if not self.session:
            return None
        snap = self.session.snapshot()
        return {
            'time': time.time(),
            'mode': snap['mode'],
            'side': snap['side'],
            'white_bottom': snap['white_bottom'],
            'status': snap['status'],
            'move': snap['move'],
            'auto': snap['auto'],
            'stale': snap['stale'],
            'ready': snap['ready'],
            'failed': snap['failed'],
            'fen': snap['fen'],
            'think': snap['think'],
            'moves': snap['moves'],
            'suggestion': snap['suggestion'],
            'promote': snap.get('promote'),
            'last_move': snap['last_move'],
            'box': snap['box'],
            'size': snap['size'],
            'engine': self.engine_name,
        }

    def push_state(self):
        """Push the current state over the worker socket to the viewer."""
        state = self.build_state()
        if state is None or self.client is None or self.client.closed:
            return
        try:
            self.client.send('state', state=state)
        except Exception:
            pass

    def write_state(self):
        """Atomically publish machine-readable viewer state (debug file)."""
        state = self.build_state()
        if state is None:
            return
        tmp = self.state_path + '.tmp'
        try:
            directory = os.path.dirname(os.path.abspath(self.state_path))
            os.makedirs(directory, exist_ok=True)
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(state, f, separators=(',', ':'))
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    # ------------------------------------------------------------- stdin

    def setup_stdin(self):
        try:
            fd = sys.stdin.fileno()
            if os.isatty(fd):
                import termios
                import tty
                self.old_termios = termios.tcgetattr(fd)
                tty.setcbreak(fd)
                self.stdin_tty = True
        except Exception:
            self.stdin_tty = False

    def restore_stdin(self):
        if self.stdin_tty and self.old_termios is not None:
            try:
                import termios
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self.old_termios)
            except Exception:
                pass

    def poll_stdin(self):
        try:
            fd = sys.stdin.fileno()
        except Exception:
            return []
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except Exception:
            return []
        if not ready:
            return []
        try:
            data = os.read(fd, 64)
        except OSError:
            return []
        if not data:
            return []
        return self.parse_keys(data.decode('utf-8', 'ignore'))

    def parse_keys(self, text):
        """Split terminal input into tokens; arrows come as ESC [ D / ESC [ C.

        A trailing incomplete escape waits in ``key_buffer`` for the next
        read so an arrow split across two reads is not sent as garbage.
        """
        self.key_buffer += text
        tokens = []
        buf = self.key_buffer
        i = 0
        while i < len(buf):
            ch = buf[i]
            if ch == '\x1b':
                if len(buf) - i < 2:
                    break
                nxt = buf[i + 1]
                if nxt in '[O':
                    if len(buf) - i < 3:
                        break
                    code = buf[i + 2]
                    if code == 'D':
                        tokens.append('left')
                    elif code == 'C':
                        tokens.append('right')
                    i += 3
                else:
                    i += 1
                continue
            tokens.append(ch)
            i += 1
        self.key_buffer = buf[i:]
        return tokens

    def poll_commands(self):
        if not self.cmd_path or not os.path.exists(self.cmd_path):
            return []
        try:
            size = os.path.getsize(self.cmd_path)
            if size < self.cmd_offset:
                self.cmd_offset = 0
            with open(self.cmd_path, 'rb') as f:
                f.seek(self.cmd_offset)
                data = f.read()
        except OSError:
            return []
        if not data:
            return []
        parts = data.split(b'\n')
        complete = parts[:-1]
        if complete:
            consumed = sum(len(p) + 1 for p in complete)
            self.cmd_offset += consumed
        return [p.decode('utf-8', 'replace').strip() for p in complete if p.strip()]

    # ----------------------------------------------------------- commands

    def play_one(self):
        if not self.session.match:
            self.log('No match yet.')
            return
        m = self.session.match
        if not (m.ready and m.suggestion):
            self.log('No move ready.')
            return
        self.session.send()

    def toggle_auto(self):
        if not self.session.match:
            self.log('No match yet.')
            return
        self.session.toggle_auto(not self.session.match.auto)

    def set_time(self, value):
        """Set the per-move thinking time (seconds), clamped to a safe range."""
        if self.session is None:
            return
        old = float(self.session.seconds)
        new = round(min(self.TIME_MAX, max(self.TIME_MIN, float(value))), 1)
        if new == old:
            return
        self.session.seconds = new
        self.args.time = new
        note = ''
        if new == self.TIME_MIN:
            note = ' (minimum)'
        elif new == self.TIME_MAX:
            note = ' (maximum)'
        self.log(f'Think time: {new:g} s{note} (was {old:g} s; '
                 'applies to the next analysis)')

    def adjust_time(self, delta):
        if self.session is None:
            return
        self.set_time(float(self.session.seconds) + delta)

    def run_command(self, text, key=False):
        text = text.strip()
        if not text:
            return
        if key:
            ch = text.lower()
            if ch == 'p':
                self.play_one()
            elif ch == 'a':
                self.toggle_auto()
            elif ch == 'f':
                self.session.find()
            elif ch == 'r':
                self.session.reset()
            elif ch == 'q':
                self.running = False
            elif ch == 'left':
                self.adjust_time(-self.TIME_STEP)
            elif ch == 'right':
                self.adjust_time(self.TIME_STEP)
            return
        self.log(f'Command: {text}')
        parts = text.split()
        name = parts[0].lower()
        if name in ('p', 'play'):
            self.play_one()
        elif name in ('a', 'auto'):
            self.toggle_auto()
        elif name in ('f', 'find'):
            self.session.find()
        elif name in ('r', 'reset'):
            self.session.reset()
        elif name in ('q', 'quit'):
            self.running = False
        elif name in ('-', 'dec', 'faster'):
            self.adjust_time(-self.TIME_STEP)
        elif name in ('+', 'inc', 'slower'):
            self.adjust_time(self.TIME_STEP)
        elif name == 'time':
            if len(parts) < 2:
                self.log(f'Think time: {self.session.seconds:g} s')
            else:
                try:
                    self.set_time(float(parts[1]))
                except ValueError:
                    self.log('time needs seconds, e.g. "time 3"')
        elif name == 'fen':
            fen = ' '.join(parts[1:])
            self.session.set_fen(fen)
        elif name == 'side' and len(parts) > 1:
            self.session.white = parts[1].lower() == 'white'
            self.session.reset()
        elif name == 'whole' and len(parts) > 1:
            self.session.set_whole(parts[1].lower() in ('on', '1', 'true', 'yes'))
        else:
            self.log(f'Unknown command: {text}')

    # -------------------------------------------------------------- setup

    def resolve_engine(self):
        engine = self.args.engine
        if not engine:
            engine = os.environ.get('STOCKFISH')
        if not engine:
            local = os.path.join(ROOT, 'engines', 'stockfish19')
            engine = local if os.path.exists(local) else 'stockfish'
        if not os.environ.get('EVALFILE'):
            directory = os.path.dirname(os.path.abspath(engine))
            nets = sorted(glob.glob(os.path.join(directory, '*.nnue')))
            if nets:
                os.environ['EVALFILE'] = nets[0]
        return engine

    def start(self):
        self.open_log()
        self.setup_stdin()
        self.log(f"Boardline headless control ({'demo' if self.args.demo else 'live'})")
        self.log(f'Connecting to worker {self.socket} ...')
        self.client = SocketClient(self.socket)
        self.device = RemoteDevice(self.client, demo=self.args.demo)
        engine_path = self.resolve_engine()
        cpus = os.cpu_count() or 4
        command = [engine_path]
        # Pin the engine to the two physical cores (0,1); SMT siblings (2,3)
        # are left for the mirror worker and the viewer. Falls back to no
        # pinning when taskset is missing or the machine has fewer than 4
        # logical CPUs.
        if cpus >= 4 and shutil.which('taskset'):
            command = ['taskset', '-c', '0,1', engine_path]
        self.log(f'Starting engine {" ".join(command)}')
        self.engine = chess.engine.SimpleEngine.popen_uci(command)
        threads = max(1, cpus - 2)
        self.engine.configure({'Threads': threads, 'Hash': 256})
        self.engine_name = str(self.engine.id.get('name', os.path.basename(engine_path)))
        self.log(f'Engine ready: {self.engine_name} (Threads={threads}, Hash=256)')
        self.pool = ThreadPoolExecutor(1)
        self.session = core.Session(
            white=self.args.side != 'black',
            auto_side=getattr(self.args, 'side', 'auto') == 'auto',
            emit=self.log,
            device=self.device,
            live=not self.args.demo,
            engine=self.engine,
            pool=self.pool,
            seconds=self.args.time,
            mode='stockfish',
            model=MODEL,
            start_fen=self.args.fen,
        )
        self.session.reset()
        self.write_status()
        self.write_state()
        self.push_state()

    def shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        if self.client is not None and not self.client.closed:
            try:
                self.client.request('shutdown', timeout=2.0)
            except Exception:
                pass
        if self.pool is not None:
            try:
                self.pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        if self.engine is not None:
            try:
                self.engine.quit()
            except Exception:
                try:
                    self.engine.close()
                except Exception:
                    pass
        if self.client is not None:
            self.client.close()
        self.restore_stdin()
        if self.session is not None:
            try:
                self.write_status()
            except Exception:
                pass
            try:
                self.write_state()
            except Exception:
                pass
        if self.log_file:
            self.log_file.close()

    # --------------------------------------------------------------- loop

    def run(self):
        self.start()
        try:
            try:
                stdin_fd = sys.stdin.fileno()
            except Exception:
                stdin_fd = None
            while self.running:
                for event in self.client.drain_events():
                    if event.get('ev') == 'disconnected':
                        self.log('Worker disconnected.')
                        self.running = False
                        break
                    self.session.handle_event(event)
                if not self.running:
                    break
                for ch in self.poll_stdin():
                    if ch in '\r\n \t':
                        continue
                    self.run_command(ch, key=True)
                    if not self.running:
                        break
                if not self.running:
                    break
                now = time.monotonic()
                if now - self.last_cmd_poll >= 0.02:
                    self.last_cmd_poll = now
                    for line in self.poll_commands():
                        self.run_command(line, key=False)
                        if not self.running:
                            break
                if not self.running:
                    break
                self.session.tick()
                now = time.monotonic()
                if now - self.last_state_write >= 0.05:
                    self.last_state_write = now
                    self.push_state()
                if now - self.last_state_file >= 0.25:
                    self.last_state_file = now
                    self.write_state()
                if now - self.last_status_write >= 0.25:
                    self.last_status_write = now
                    self.write_status()
                fds = [self.client.wake_fd]
                if stdin_fd is not None:
                    fds.append(stdin_fd)
                try:
                    select.select(fds, [], [], 0.005)
                except (OSError, ValueError):
                    time.sleep(0.005)
        finally:
            self.log('Shutting down.')
            self.shutdown()


def default_engine():
    local = os.path.join(ROOT, 'engines', 'stockfish19')
    return (os.environ.get('STOCKFISH') or
            (local if os.path.exists(local) else 'stockfish'))


def main():
    parser = argparse.ArgumentParser(description='Boardline headless controller')
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--side', choices=['auto', 'white', 'black'], default='auto',
                        help='side at the bottom; auto detects it after calibration')
    parser.add_argument('--time', type=float, default=8.0)
    parser.add_argument('--engine', default=default_engine())
    parser.add_argument('--socket', default=f'/tmp/boardline-{os.getuid()}.sock')
    parser.add_argument('--fen', help='start tracking from a FEN once a frame is available')
    parser.add_argument('--log', default=None)
    parser.add_argument('--status', default=None)
    parser.add_argument('--cmd-file', default=None)
    parser.add_argument('--state', default=None,
                        help='viewer state JSON path (default <socket base>.state.json)')
    args = parser.parse_args()
    control = Control(args)
    try:
        control.run()
    except KeyboardInterrupt:
        control.restore_stdin()
        return 130
    except Exception as e:
        control.log(f'fatal: {e}')
        try:
            control.shutdown()
        except Exception:
            pass
        return 1
    finally:
        control.restore_stdin()
    return 0


if __name__ == '__main__':
    sys.exit(main())
