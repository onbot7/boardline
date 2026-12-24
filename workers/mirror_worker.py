#!/usr/bin/env python3
"""Boardline mirror/recognition worker.

Runs the scrcpy mirror (live) or the self-playing Demo board (--demo), keeps
the latest decoded frame, recognises the board on the existing cadence rules
(game.STABLE_SECONDS, ~12 reads/s, 1.5 s geometry check) and serves JSON-lines
over a unix socket.  No Qt imports.

Events emitted (server -> client):
  {"ev":"ready","mode":"demo"|"live"}
  {"ev":"board","placement":"...","fen":"...","side":"white"|"black",
   "white":true|false,"box":[x,y,r,b],"size":[w,h],"seq":N}
  {"ev":"unreadable","reason":"...","box":[...],"side":...,"size":[...]}
  {"ev":"geometry","ok":bool,"changed":bool,"box":[...],"white":bool,
   "side":"white"|"black","size":[w,h],"reason":"..."}
  {"ev":"error","message":"..."}
  {"ev":"reply","id":N,"ok":bool,...} / {"ev":"pong","id":N}

Commands accepted (client -> server), one JSON object per line:
  {"cmd":"play","uci":"e2e4","points":[[x,y],[x,y]],"size":[w,h],"drag":false}
  {"cmd":"play","uci":"e7e5","points":null}          (demo opponent move)
  {"cmd":"pointer","action":0|1|2,"point":[x,y],"size":[w,h]}
  {"cmd":"geometry","id":N}
  {"cmd":"find","id":N,"fen":optional,"white":optional}
  {"cmd":"set_fen","id":N,"fen":"...","box":optional}
  {"cmd":"calibrate","id":N,"box":[...],"white":optional,"fen":optional}
  {"cmd":"reset","id":N,"white":optional}
  {"cmd":"ping","id":N} / {"cmd":"shutdown","id":N}
"""

import argparse
import contextlib
import json
import os
import selectors
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import chess
from PIL import Image

import core
import frame_ring
from board import (Reader, ThemeMismatch, analyse_tiles, detect_board,
                   detect_side, theme_cache_path, theme_colours, theme_hash,
                   themes_match)
from game import Demo, STABLE_SECONDS
from mirror import connect

_UNSET = object()
GEOMETRY_INTERVAL = core.GEOMETRY_INTERVAL
READ_INTERVAL = 0.08
#: Persistent sprites learned from a complete opening calibration, keyed
#: per board theme.  Lets a later session read a mid-game board directly
#: instead of failing with "Ambiguous opening", without ever applying one
#: theme's sprites to another theme.
SPRITE_DIR = os.path.join(os.path.expanduser('~'), '.cache', 'boardline')
SPRITE_CACHE = os.path.join(SPRITE_DIR, 'sprites.npz')
THEME_MESSAGE = ('Theme mismatch. Start the bot game and calibrate once '
                 '(find) for this theme.')
PAUSED_MESSAGE = 'Auto-calibration paused. Press f to find the board.'
#: Max queued bytes per socket client before a stalled reader is dropped.
MAX_CLIENT_BUFFER = 1 << 20


def log(text):
    print(time.strftime('%H:%M:%S  ') + text, flush=True)


def derived_path(socket_path, suffix):
    """Path derived from the worker socket (strip a trailing .sock)."""
    base = socket_path[:-5] if socket_path.endswith('.sock') else socket_path
    return base + suffix


class FrameWriter(threading.Thread):
    """Publish the newest frame at <=15 fps to the shm ring (JPEG fallback).

    The shared-memory ring replaces the JPEG file encode/write/stat/decode
    path; a JPEG file is only written when the ring cannot be initialised.
    """

    def __init__(self, path, quality=70, max_side=1600, fps=15, ring_path=None):
        super().__init__(name='frame-writer', daemon=True)
        self.path = path
        self.ring_path = ring_path
        self.ring = None
        self.quality = quality
        self.max_side = max_side
        self.interval = 1.0 / fps
        self.latest = None
        self.cond = threading.Condition()
        self.running = True
        self.written = 0
        self.seq = 0
        self.error = None

    def submit(self, image):
        with self.cond:
            self.latest = image
            self.cond.notify()

    def stop(self):
        with self.cond:
            self.running = False
            self.latest = None
            self.cond.notify_all()

    def close_ring(self):
        if self.ring is not None:
            self.ring.close()
            self.ring = None

    def _ensure_ring(self):
        if self.ring is None and self.ring_path:
            try:
                self.ring = frame_ring.FrameRingWriter(self.ring_path)
            except Exception as e:
                self.error = f'ring init failed: {e}'
                log(f'ring init failed: {e}')
        return self.ring

    def run(self):
        last = 0.0
        while True:
            with self.cond:
                while self.running and self.latest is None:
                    self.cond.wait(0.1)
                if not self.running:
                    return
                image = self.latest
                self.latest = None
            wait = self.interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
                with self.cond:
                    if self.latest is not None:
                        image = self.latest
                        self.latest = None
                if not self.running:
                    return
            try:
                im = image
                if im.mode != 'RGB':
                    im = im.convert('RGB')
                w, h = im.size
                longest = max(w, h)
                if longest > self.max_side:
                    scale = self.max_side / longest
                    im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                                   Image.Resampling.BILINEAR)
                ring = self._ensure_ring()
                if ring is not None:
                    ring.publish(im)
                    self.seq += 1
                    self.written += 1
                    last = time.monotonic()
                    continue
                tmp = f'{self.path}.tmp{os.getpid()}'
                im.save(tmp, 'JPEG', quality=self.quality)
                os.replace(tmp, self.path)
                self.seq += 1
                self.written += 1
                last = time.monotonic()
            except Exception as e:
                if self.error != str(e):
                    self.error = str(e)
                    log(f'frame write failed: {e}')
                time.sleep(0.3)


def placement_to_fen(placement, white_bottom):
    """Best-effort FEN from a Reader placement (a1..h8 order).

    The worker has no move history or turn tracking, so active colour is
    only the side at the bottom; the placement and side fields are the
    authoritative data for the controller.
    """
    rows = [placement[i:i + 8] for i in range(0, 64, 8)][::-1]
    out_rows = []
    for row in rows:
        out = ''
        empty = 0
        for ch in row:
            if ch == '.':
                empty += 1
            else:
                if empty:
                    out += str(empty)
                    empty = 0
                out += ch
        if empty:
            out += str(empty)
        out_rows.append(out or '8')
    active = 'w' if white_bottom else 'b'
    return '/'.join(out_rows) + f' {active} - - 0 1'


def repoint_reader(reader, box, size, white):
    reader.box = tuple(box)
    reader.size = tuple(size)
    if reader.white != white:
        reader.white = white
        reader.order = [i ^ (56 if white else 7) for i in range(64)]
    x, y, right, bottom = reader.box
    w, h = right - x, bottom - y
    reader.points = [(round(x + (i % 8 + .5) * w / 8),
                      round(y + (i // 8 + .5) * h / 8)) for i in reader.order]


class DemoSource:
    """game.Demo wrapped in the small device interface the worker uses.

    Emulates the mirror pipeline's decimation: seq advances at 30 fps and the
    rendered image is only exposed on every second frame (~15/s).
    """

    error = None

    def __init__(self, white):
        self.white = bool(white)
        self.demo = Demo(self.white)
        self.seq = 0
        self.drag = False
        self._image = self.demo.image
        self._next = time.monotonic()

    @property
    def image(self):
        return self._image

    def pulse(self, now):
        if now < self._next:
            return
        # Skip missed intervals instead of spinning if the worker was blocked.
        steps = int((now - self._next) * 30) + 1
        for _ in range(min(steps, 6)):
            self.seq += 1
            if self.seq % 2 == 0:
                self._image = self.demo.image
            self._next += 1 / 30
        if steps > 6:
            self._next = now

    def play(self, points, size):
        self.demo.play([tuple(p) for p in points], tuple(size))

    def move(self, move):
        self.demo.move(move)

    def pointer(self, action, point, size):
        # Demo has no touch surface; direct taps are not needed in headless demo.
        return None

    def reset(self, white):
        self.white = bool(white)
        self.demo = Demo(self.white)
        self._image = self.demo.image
        self._next = time.monotonic()


class Worker:
    def __init__(self, args):
        self.args = args
        self.path = args.socket
        self.frame_path = args.frame or derived_path(self.path, '.frame.jpg')
        # None means auto: calibrate by looking at where each colour sits.
        self.side_white = (None if getattr(args, 'side', 'auto') == 'auto'
                           else args.side == 'white')
        self.lock = threading.RLock()
        self.selector = selectors.DefaultSelector()
        self.clients = {}
        self.outbuf = {}
        self.server = None
        self.source = None
        self.stack = contextlib.ExitStack()
        self.frame_writer = None
        self._last_frame_image = None
        self.running = True
        self.mode = 'demo' if args.demo else 'live'
        self.reader = None
        self.geometry_ok = False
        self.geometry_reason = None
        self.geo_fail = 0
        self.theme_fail = 0
        self.candidate = _UNSET
        self.candidate_changed = 0.0
        self.last_emitted = _UNSET
        self.latest_placement = None
        self.unreadable_emitted = False
        self.last_read = 0.0
        self.last_geometry = 0.0
        self.last_auto = 0.0
        self.board_events = 0
        self.sprite_error = None
        self.auto_failures = 0
        self.auto_jumps = 0
        self.auto_last_box = None
        self.auto_blocked = False
        self.auto_theme_mismatch = False
        self.auto_theme_attempts = 0
        self.auto_passes = 0
        self.auto_probe = None
        self.last_frame_notify = 0
        self.last_state = None
        self.ring_path = None

    # ------------------------------------------------------------- startup

    def start(self):
        if os.path.exists(self.path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(self.path)
            except OSError:
                os.unlink(self.path)
            else:
                probe.close()
                raise RuntimeError(f'Another worker is already listening on {self.path}')
            finally:
                probe.close()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(self.path)
        server.listen(8)
        server.setblocking(False)
        self.server = server
        self.selector.register(server, selectors.EVENT_READ, data=None)
        os.makedirs(os.path.dirname(os.path.abspath(self.frame_path)), exist_ok=True)
        self.ring_path = frame_ring.ring_path(self.path)
        self.frame_writer = FrameWriter(self.frame_path, ring_path=self.ring_path)
        self.frame_writer.start()
        log(f'listening on {self.path} ({self.mode}), frames -> {self.ring_path}')
        if self.args.demo:
            self.source = DemoSource(True if self.side_white is None else self.side_white)
            self._calibrate_demo()
        else:
            try:
                self.source = self.stack.enter_context(connect())
            except Exception as e:
                log(f'connection failed: {e}')
                raise
            log(f'connected scrcpy {getattr(self.source, "version", "?")}')
            stopped = getattr(self.source, 'stopped_scrcpy', 0)
            if stopped:
                log(f'stopped {stopped} existing scrcpy server(s) on the phone')
        self._publish_frame(force=True)

    def _calibrate_demo(self):
        image = self.source.image
        box = (0, 0, 640, 640)
        try:
            reader = core.make_reader(image, box, self.side_white)
        except ValueError as e:
            log(f'demo calibration failed: {e}')
            raise
        self._adopt_reader(reader)
        self.last_geometry = time.monotonic()
        log(f'calibrated demo box={box} white={reader.white}')

    def _reset_auto_state(self):
        self.sprite_error = None
        self.auto_failures = 0
        self.auto_jumps = 0
        self.auto_last_box = None
        self.auto_blocked = False
        self.auto_theme_mismatch = False
        self.auto_theme_attempts = 0
        self.auto_passes = 0
        self.auto_probe = None

    def _theme_hash_for(self, image, box):
        data = analyse_tiles(image, box)
        light, dark = theme_colours(data)
        return theme_hash(light, dark, data.neutral)

    def _theme_matches_reader(self, reader, image, box):
        try:
            data = analyse_tiles(image, box)
        except (ValueError, OSError):
            return False
        return themes_match(data, reader.theme_light, reader.theme_dark,
                            reader.neutral)

    def _save_sprites(self, reader):
        if self.args.demo:
            return
        try:
            if reader.save_sprites(derived_path(self.path, '.sprites.npz')):
                os.makedirs(SPRITE_DIR, exist_ok=True)
                reader.save_sprites(theme_cache_path(SPRITE_DIR, reader.theme_hash))
                log(f'saved calibration sprites ({reader.theme_hash})')
        except Exception as e:
            log(f'sprites not saved: {e}')

    def _adopt_reader(self, reader):
        self.reader = reader
        self.geometry_ok = True
        self.geometry_reason = None
        self.geo_fail = 0
        self.theme_fail = 0
        self.candidate = _UNSET
        self.candidate_changed = 0.0
        self.last_emitted = _UNSET
        self.latest_placement = None
        self.unreadable_emitted = False
        self._reset_auto_state()
        self._save_sprites(reader)

    def _sprites_fallback(self, image, box, white=None):
        """Read the live board with sprites from an earlier calibration."""
        if white is None:
            # Trust the board's own appearance over a cached orientation:
            # sprites from a White-bottom session must not misread a game
            # where the user is playing Black.
            try:
                white = detect_side(image, box)
            except ValueError:
                white = None
        paths = [derived_path(self.path, '.sprites.npz')]
        try:
            theme_path = theme_cache_path(SPRITE_DIR, self._theme_hash_for(image, box))
            if theme_path not in paths:
                paths.append(theme_path)
        except Exception as e:
            log(f'theme probe failed: {e}')
        if SPRITE_CACHE not in paths:
            paths.append(SPRITE_CACHE)
        mismatch = None
        for path in paths:
            if not os.path.exists(path):
                continue
            try:
                reader = Reader.from_sprites(image, box, path, white=white)
            except ThemeMismatch as e:
                mismatch = str(e)
                log(f'sprite theme mismatch ({path}): {e}')
                continue
            except Exception as e:
                log(f'sprite resync failed ({path}): {e}')
                continue
            log(f'resynced from sprites {path} ({reader.theme_hash}): '
                f'{reader.opening.fen()}')
            self.sprite_error = None
            return reader
        if mismatch is None:
            try:
                if any(name.startswith('sprites-')
                       for name in os.listdir(SPRITE_DIR)):
                    mismatch = 'Theme mismatch - calibrate this board theme first'
            except OSError:
                pass
        self.sprite_error = mismatch
        return None

    def _emit(self, event):
        self._broadcast(event)

    def _broadcast(self, event, exclude=None):
        data = (json.dumps(event, separators=(',', ':')) + '\n').encode()
        for sock in list(self.clients):
            if sock is not exclude:
                self._write(sock, data)

    def _send(self, sock, event):
        self._write(sock, (json.dumps(event, separators=(',', ':')) + '\n').encode())

    def _write(self, sock, data):
        """Send without blocking; a slow reader (viewer) keeps its connection."""
        if sock not in self.clients:
            return
        pending = self.outbuf.get(sock)
        if pending:
            if len(pending) + len(data) > MAX_CLIENT_BUFFER:
                self._drop(sock)
                return
            pending.extend(data)
            return
        try:
            sent = sock.send(data)
        except BlockingIOError:
            sent = 0
        except OSError:
            self._drop(sock)
            return
        if sent < len(data):
            self.outbuf[sock] = bytearray(data[sent:])
            try:
                self.selector.modify(sock,
                                      selectors.EVENT_READ | selectors.EVENT_WRITE,
                                      data=sock)
            except (KeyError, OSError, ValueError):
                self._drop(sock)

    def _flush(self, sock):
        pending = self.outbuf.get(sock)
        if not pending:
            return
        try:
            sent = sock.send(pending)
        except BlockingIOError:
            return
        except OSError:
            self._drop(sock)
            return
        if sent:
            del pending[:sent]
        if not pending and sock in self.clients:
            self.outbuf.pop(sock, None)
            try:
                self.selector.modify(sock, selectors.EVENT_READ, data=sock)
            except (KeyError, OSError, ValueError):
                pass

    def _reply(self, sock, req_id, ok, **fields):
        if req_id is None:
            return
        self._send(sock, {'ev': 'reply', 'id': req_id, 'ok': bool(ok), **fields})

    # ------------------------------------------------------------- socket

    def _accept(self):
        while True:
            try:
                sock, _ = self.server.accept()
            except BlockingIOError:
                return
            sock.setblocking(False)
            self.clients[sock] = b''
            self.selector.register(sock, selectors.EVENT_READ, data=sock)
            log('client connected')
            self._send_snapshot(sock)

    def _publish_frame(self, force=False, image=None):
        if self.frame_writer is None:
            return
        if image is None:
            image = self.source.image if self.source else None
        if image is None:
            return
        if force or image is not self._last_frame_image:
            self._last_frame_image = image
            self.frame_writer.submit(image)

    def _send_snapshot(self, sock):
        self._send(sock, {'ev': 'ready', 'mode': self.mode, 'socket': self.path,
                          'frame_path': self.frame_path,
                          'ring_path': getattr(self, 'ring_path', None)})
        if self.frame_writer is not None and self.frame_writer.seq:
            self._send(sock, {'ev': 'frame',
                              'seq': int(self.frame_writer.seq)})
        if self.last_state is not None:
            self._send(sock, {'ev': 'state', **self.last_state})
        if self.reader is not None and self.geometry_ok:
            self._send(sock, self._geometry_event(self.reader, changed=True, snapshot=True))
            if self.last_emitted not in (_UNSET, None) and isinstance(self.last_emitted, str):
                self._send(sock, self._board_event(self.last_emitted))

    def _drop(self, sock):
        if sock in self.clients:
            self.clients.pop(sock, None)
            self.outbuf.pop(sock, None)
            try:
                self.selector.unregister(sock)
            except Exception:
                pass
            try:
                sock.close()
            except OSError:
                pass
            log('client disconnected')

    def _read_client(self, sock):
        try:
            chunk = sock.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            self._drop(sock)
            return
        if not chunk:
            self._drop(sock)
            return
        buf = self.clients.get(sock, b'') + chunk
        while b'\n' in buf and sock in self.clients:
            line, buf = buf.split(b'\n', 1)
            if not line.strip():
                continue
            try:
                cmd = json.loads(line.decode('utf-8'))
            except (ValueError, UnicodeDecodeError) as e:
                log(f'bad command line: {e}')
                continue
            try:
                with self.lock:
                    self._handle_command(sock, cmd)
            except Exception as e:  # keep the worker alive on command bugs
                log(f'command error: {type(e).__name__}: {e}')
                self._reply(sock, cmd.get('id'), False, reason=f'{type(e).__name__}: {e}')
        if sock in self.clients:
            self.clients[sock] = buf

    # ----------------------------------------------------------- events

    def _geometry_event(self, reader, changed, snapshot=False, ok=True, reason=None):
        event = {
            'ev': 'geometry', 'ok': bool(ok), 'changed': bool(changed),
            'box': [int(v) for v in reader.box] if ok else None,
            'white': bool(reader.white) if ok else None,
            'side': ('white' if reader.white else 'black') if ok else None,
            'size': [int(v) for v in reader.size] if ok else None,
        }
        if snapshot:
            event['snapshot'] = True
        if reason is not None:
            event['reason'] = reason
        return event

    def _board_event(self, placement):
        reader = self.reader
        return {
            'ev': 'board',
            'placement': placement,
            'fen': placement_to_fen(placement, reader.white),
            'side': 'white' if reader.white else 'black',
            'white': bool(reader.white),
            'box': [int(v) for v in reader.box],
            'size': [int(v) for v in reader.size],
            'seq': getattr(self.source, 'seq', 0),
            'time': time.time(),
        }

    # ------------------------------------------------------- recognition

    def _unreadable_event(self, reason):
        event = {'ev': 'unreadable', 'reason': reason,
                 'time': time.time()}
        if self.reader is not None:
            event['box'] = [int(v) for v in self.reader.box]
            event['side'] = 'white' if self.reader.white else 'black'
            event['size'] = [int(v) for v in self.reader.size]
        self._emit(event)

    def _check_geometry(self, image, now):
        reader = self.reader
        # Orientation does not change mid-game; the brightness heuristic is
        # unreliable in endgames, so never let it flip the calibrated side.
        white = reader.white
        try:
            box = detect_board(image)
        except ValueError as e:
            # Overlays, animations and transitions can hide the board for a
            # moment. Ignore one noisy frame instead of dropping the match.
            self.geo_fail += 1
            if self.geo_fail < 2:
                return
            was_ok = self.geometry_ok
            self.geometry_ok = False
            self.geometry_reason = str(e)
            if was_ok:
                event = {'ev': 'geometry', 'ok': False, 'changed': True,
                         'reason': str(e), 'size': [int(v) for v in image.size]}
                self._emit(event)
                log(f'geometry lost: {e}')
            return
        self.geo_fail = 0
        if not self._theme_matches_reader(reader, image, box):
            # Coach hints, arrows and selection highlights can tint tiles.
            # If the reader can still read the position, the theme is fine.
            try:
                still_reads = reader.read(image) is not None
            except ValueError:
                still_reads = False
            if still_reads:
                self.theme_fail = 0
                return
            self.theme_fail += 1
            if self.theme_fail < 2:
                return
            was_ok = self.geometry_ok
            self.geometry_ok = False
            self.geometry_reason = THEME_MESSAGE
            if was_ok:
                self._emit({'ev': 'geometry', 'ok': False, 'changed': True,
                            'reason': THEME_MESSAGE, 'size': [int(v) for v in image.size]})
                log('geometry lost: board theme changed')
            if not self.unreadable_emitted:
                self.unreadable_emitted = True
                event = {'ev': 'unreadable', 'reason': THEME_MESSAGE,
                         'time': time.time(), 'box': [int(v) for v in reader.box],
                         'side': 'white' if reader.white else 'black',
                         'size': [int(v) for v in reader.size]}
                self._emit(event)
                log(f'unreadable: {THEME_MESSAGE}')
            return
        self.theme_fail = 0
        if core.box_moved(reader.box, box) or white != reader.white:
            repoint_reader(reader, box, image.size, white)
            self.geometry_ok = True
            self.geometry_reason = None
            self.candidate = _UNSET
            self.candidate_changed = 0.0
            self.last_emitted = _UNSET
            self.latest_placement = None
            self.unreadable_emitted = False
            self._emit(self._geometry_event(reader, changed=True))
            log(f'geometry changed box={tuple(box)} white={white}')
        elif not self.geometry_ok:
            self.geometry_ok = True
            self.geometry_reason = None
            self.unreadable_emitted = False
            self.last_emitted = _UNSET
            self._emit(self._geometry_event(reader, changed=False))
            log('geometry restored')

    def _try_auto_calibrate(self, image):
        if self.auto_blocked:
            if not self.unreadable_emitted:
                self.unreadable_emitted = True
                self._emit({'ev': 'unreadable', 'reason': PAUSED_MESSAGE,
                            'size': [int(v) for v in image.size]})
            return False
        try:
            box = detect_board(image)
            white = detect_side(image, box)
        except ValueError as e:
            self.geometry_ok = False
            self.geometry_reason = str(e)
            self.auto_failures += 1
            if self.auto_failures >= 3:
                self.auto_blocked = True
                log('auto-calibration paused after repeated geometry failures')
                self.unreadable_emitted = True
                self._emit({'ev': 'geometry', 'ok': False, 'changed': True,
                            'reason': PAUSED_MESSAGE,
                            'size': [int(v) for v in image.size]})
                self._emit({'ev': 'unreadable', 'reason': PAUSED_MESSAGE,
                            'size': [int(v) for v in image.size]})
            elif not self.unreadable_emitted:
                self.unreadable_emitted = True
                self._emit({'ev': 'unreadable', 'reason': str(e),
                            'size': [int(v) for v in image.size]})
            return False
        self.auto_failures = 0
        if self.auto_last_box is not None and core.box_moved(self.auto_last_box, box, 60):
            self.auto_jumps += 1
            if self.auto_jumps >= 2:
                self.auto_blocked = True
                log(f'auto-calibration paused after box jumps {self.auto_last_box} -> {box}')
                self.auto_last_box = None
                self.unreadable_emitted = True
                self._emit({'ev': 'geometry', 'ok': False, 'changed': True,
                            'reason': PAUSED_MESSAGE,
                            'size': [int(v) for v in image.size]})
                self._emit({'ev': 'unreadable', 'reason': PAUSED_MESSAGE,
                            'size': [int(v) for v in image.size]})
                return False
        else:
            self.auto_jumps = 0
        self.auto_last_box = box
        if self.auto_theme_mismatch:
            # After a sprite theme mismatch wait for two consecutive geometry
            # checks with the same box and side before one retry.
            if self.auto_probe == (tuple(box), white):
                self.auto_passes += 1
            else:
                self.auto_probe = (tuple(box), white)
                self.auto_passes = 1
            if self.auto_passes < 2:
                if not self.unreadable_emitted:
                    self.unreadable_emitted = True
                    self._emit({'ev': 'unreadable', 'reason': THEME_MESSAGE,
                                'size': [int(v) for v in image.size]})
                return False
            self.auto_theme_mismatch = False
            self.auto_passes = 0
        error = None
        reader = None
        try:
            # Auto-detect the side when the frame is unambiguous.
            reader = core.make_reader(image, box, None)
        except ValueError as e:
            error = e
        if reader is None:
            try:
                # Fall back to the requested --side when auto side detection
                # is ambiguous (Reader still rejects a contradictory board).
                reader = core.make_reader(image, box, self.side_white)
            except ValueError as e:
                error = e
        if reader is None:
            # Mid-game launch: the opening cannot be guessed from the board.
            # Read the position directly with sprites learned in an earlier
            # calibration, so no manual FEN is needed.
            reader = self._sprites_fallback(image, box)
            if reader is None:
                if self.sprite_error:
                    self.auto_theme_attempts += 1
                    if self.auto_theme_attempts >= 2:
                        self.auto_blocked = True
                        log('auto-calibration paused after repeated theme mismatch')
                        self.unreadable_emitted = True
                        self._emit({'ev': 'geometry', 'ok': False, 'changed': True,
                                    'reason': THEME_MESSAGE,
                                    'size': [int(v) for v in image.size]})
                        self._emit({'ev': 'unreadable', 'reason': THEME_MESSAGE,
                                    'size': [int(v) for v in image.size]})
                    else:
                        self.auto_theme_mismatch = True
                        self.auto_passes = 0
                        self.auto_probe = (tuple(box), white)
                        self.unreadable_emitted = True
                        self._emit({'ev': 'unreadable', 'reason': THEME_MESSAGE,
                                    'size': [int(v) for v in image.size]})
                    self.geometry_ok = False
                    self.geometry_reason = THEME_MESSAGE
                    return False
                error = error or ValueError('Ambiguous opening. Clear hints or reset the game.')
        if reader is None:
            self.geometry_ok = False
            self.geometry_reason = str(error)
            if not self.unreadable_emitted:
                self.unreadable_emitted = True
                self._emit({'ev': 'unreadable', 'reason': str(error),
                            'size': [int(v) for v in image.size]})
            return False
        self._adopt_reader(reader)
        self.last_geometry = self.last_auto = time.monotonic()
        self._emit(self._geometry_event(reader, changed=True))
        log(f'auto-calibrated box={tuple(reader.box)} white={reader.white}')
        return True

    def _recognize(self, image, now):
        if self.reader is None or now - self.last_read < READ_INTERVAL:
            return
        self.last_read = now
        reason = 'Board unreadable'
        try:
            seen = self.reader.read(image)
        except ValueError as e:
            seen = None
            reason = str(e)
        if seen != self.candidate:
            self.candidate = seen
            self.candidate_changed = now
        if seen is None:
            if now - self.candidate_changed >= STABLE_SECONDS and not self.unreadable_emitted:
                self.unreadable_emitted = True
                self.latest_placement = None
                self.last_emitted = _UNSET
                self._unreadable_event(reason)
                log(f'unreadable: {reason}')
            return
        if now - self.candidate_changed < STABLE_SECONDS:
            return
        if seen == self.last_emitted:
            return
        self.last_emitted = seen
        self.latest_placement = seen
        self.unreadable_emitted = False
        self.board_events += 1
        event = self._board_event(seen)
        self._emit(event)
        log(f"board {event['side']} box={tuple(event['box'])} {seen}")

    def _process_frames(self, now):
        image = self.source.image if self.source else None
        if image is None:
            return
        if self.reader is None:
            if not self.args.demo and now - self.last_auto >= GEOMETRY_INTERVAL:
                self.last_auto = now
                self._try_auto_calibrate(image)
            return
        if now - self.last_geometry >= GEOMETRY_INTERVAL:
            self.last_geometry = now
            self._check_geometry(image, now)
        if self.reader is not None:
            self._recognize(image, now)

    # ---------------------------------------------------------- commands

    def _reader_payload(self, reader):
        return {
            'box': [int(v) for v in reader.box],
            'white': bool(reader.white),
            'side': 'white' if reader.white else 'black',
            'size': [int(v) for v in reader.size],
            'opening_fen': reader.opening.fen(),
            'start_fen': reader.start_board.fen(),
            'turn_inferred': bool(getattr(reader, 'turn_inferred', False)),
            # Cached labels name the templates, not the current squares.
            'labels': core.position(reader.opening),
        }

    def _calibrate_command(self, fields, require_fen=False):
        image = self.source.image if self.source else None
        if image is None:
            return False, 'No frame yet', None
        fen = fields.get('fen')
        if require_fen and not fen:
            return False, 'FEN required', None
        board = None
        if fen:
            try:
                board = chess.Board(fen)
            except ValueError as e:
                return False, f'Invalid FEN: {e}', None
            if not board.is_valid():
                return False, 'Invalid FEN: position is not legal.', None
        box = fields.get('box')
        if box is not None:
            try:
                box = tuple(int(v) for v in box)
            except (TypeError, ValueError):
                return False, 'Invalid box', None
        elif self.reader is not None:
            box = self.reader.box
        else:
            try:
                box = detect_board(image)
            except ValueError as e:
                return False, str(e), None
        white = fields.get('white')
        if white is not None:
            white = bool(white)
        try:
            reader = core.make_reader(image, box, white, board)
        except ValueError as e:
            # Mid-game board, or a Find whose known FEN went stale because
            # the opponent moved: read the current frame with cached sprites.
            reader = None if require_fen else self._sprites_fallback(image, box, white)
            if reader is None:
                reason = THEME_MESSAGE if self.sprite_error else str(e)
                return False, reason, None
        now = time.monotonic()
        self.reader = reader
        self.geometry_ok = True
        self.geometry_reason = None
        self.geo_fail = 0
        self.theme_fail = 0
        self.candidate = core.position(reader.opening)
        self.candidate_changed = now - STABLE_SECONDS
        self.last_emitted = _UNSET
        self.latest_placement = None
        self.unreadable_emitted = False
        self.last_geometry = self.last_auto = now
        self._reset_auto_state()
        self._save_sprites(reader)
        return True, None, reader

    def _handle_command(self, sock, cmd):
        name = cmd.get('cmd')
        req_id = cmd.get('id')
        if name == 'ping':
            self._send(sock, {'ev': 'pong', 'id': req_id})
            return
        if name == 'state':
            state = cmd.get('state')
            if isinstance(state, dict):
                self.last_state = state
                self._broadcast({'ev': 'state', **state}, exclude=sock)
            if req_id is not None:
                self._reply(sock, req_id, True)
            return
        if name == 'shutdown':
            self._reply(sock, req_id, True)
            log('shutdown requested')
            self.running = False
            return
        if name == 'geometry':
            image = self.source.image if self.source else None
            if image is None:
                self._reply(sock, req_id, False, reason='No frame yet')
                return
            try:
                box = detect_board(image)
                white = detect_side(image, box)
            except ValueError as e:
                self._reply(sock, req_id, False, reason=str(e), size=list(image.size))
                return
            # This is also the controller's pre-send probe. It must never
            # re-anchor a reader or clear a previous theme rejection.
            changed = False
            if self.reader is not None:
                if not self._theme_matches_reader(self.reader, image, box):
                    self.geometry_ok = False
                    self.geometry_reason = THEME_MESSAGE
                    self._reply(sock, req_id, False, reason=THEME_MESSAGE, size=list(image.size))
                    return
                changed = (core.box_moved(self.reader.box, box) or white != self.reader.white
                           or self.reader.size != image.size)
            self._reply(sock, req_id, True, box=[int(v) for v in box],
                        white=bool(white), side='white' if white else 'black',
                        size=[int(v) for v in image.size], changed=changed)
            return
        if name in ('find', 'set_fen', 'calibrate'):
            ok, reason, reader = self._calibrate_command(cmd, require_fen=(name == 'set_fen'))
            if not ok:
                self._reply(sock, req_id, False, reason=reason)
                return
            log(f'{name} box={tuple(reader.box)} white={reader.white}')
            self._reply(sock, req_id, True, **self._reader_payload(reader))
            return
        if name == 'reset':
            white = cmd.get('white')
            white = self.side_white if white is None else bool(white)
            if self.args.demo:
                self.source.reset(True if white is None else white)
                image = self.source.image
                try:
                    reader = core.make_reader(image, (0, 0, 640, 640), white)
                except ValueError as e:
                    self._reply(sock, req_id, False, reason=str(e))
                    return
                now = time.monotonic()
                self.reader = reader
                self.geometry_ok = True
                self.geometry_reason = None
                self.candidate = reader.labels
                self.candidate_changed = now - STABLE_SECONDS
                self.last_emitted = _UNSET
                self.latest_placement = None
                self.unreadable_emitted = False
                self.last_geometry = self.last_auto = now
                self._reset_auto_state()
                self._reply(sock, req_id, True, **self._reader_payload(reader))
                log(f'reset demo white={white}')
            else:
                self.reader = None
                self.geometry_ok = False
                self.geometry_reason = None
                self.candidate = _UNSET
                self.candidate_changed = 0.0
                self.last_emitted = _UNSET
                self.latest_placement = None
                self.unreadable_emitted = False
                self.last_auto = 0.0
                self._reset_auto_state()
                self._reply(sock, req_id, True, calibrated=False)
                log('reset live')
            return
        if name == 'play':
            self._play_command(sock, req_id, cmd)
            return
        if name == 'pointer':
            action = int(cmd.get('action', 0))
            point = tuple(int(v) for v in cmd.get('point', (0, 0)))
            size = tuple(int(v) for v in cmd.get('size', (0, 0)))
            if self.args.demo:
                self._reply(sock, req_id, True, ignored=True)
                return
            try:
                self.source.pointer(action, point, size)
            except (OSError, RuntimeError, ValueError) as e:
                self._reply(sock, req_id, False, reason=str(e))
                return
            self._reply(sock, req_id, True)
            return
        self._reply(sock, req_id, False, reason=f'Unknown command: {name}')

    def _live_play_guard(self, image, expected):
        """Return a refusal reason when the live frame cannot support a tap."""
        reader = self.reader
        if reader is None:
            return 'Board not calibrated'
        if image is None:
            return 'No frame yet'
        if not self.geometry_ok:
            return self.geometry_reason or 'Board changed'
        try:
            box = detect_board(image)
        except ValueError as e:
            return f'Board not visible ({e})'
        if core.box_moved(reader.box, box):
            return 'Board changed'
        if not self._theme_matches_reader(reader, image, box):
            return THEME_MESSAGE
        if expected is not None:
            if expected != self.latest_placement:
                return 'Board changed'
            if reader.read(image) != expected:
                return 'Board changed'
        return None

    def _play_command(self, sock, req_id, cmd):
        uci = cmd.get('uci')
        points = cmd.get('points')
        size = cmd.get('size')
        drag = bool(cmd.get('drag', False))
        if points is not None:
            if size is None:
                self._reply(sock, req_id, False, reason='size required with points')
                return
            try:
                pts = [tuple(int(v) for v in p) for p in points]
                sz = tuple(int(v) for v in size)
            except (TypeError, ValueError):
                self._reply(sock, req_id, False, reason='bad points/size')
                return
            if len(pts) != 2:
                self._reply(sock, req_id, False, reason='play needs two touch points')
                return
            if not self.args.demo:
                reason = self._live_play_guard(self.source.image if self.source else None,
                                               cmd.get('expected'))
                if reason is not None:
                    self._reply(sock, req_id, False, reason=reason)
                    return
            try:
                if not self.args.demo:
                    self.source.drag = drag
                self.source.play(pts, sz)
            except Exception as e:
                self._reply(sock, req_id, False, reason=str(e))
                log(f'play failed: {e}')
                return
            log(f'play {uci or ""} points={pts} size={sz}')
            self._reply(sock, req_id, True, played=uci)
            return
        if uci:
            try:
                move = chess.Move.from_uci(uci)
            except ValueError as e:
                self._reply(sock, req_id, False, reason=f'Invalid UCI: {e}')
                return
            if not self.args.demo:
                self._reply(sock, req_id, False, reason='play requires points for live device')
                return
            try:
                self.source.move(move)
            except Exception as e:
                self._reply(sock, req_id, False, reason=str(e))
                log(f'play uci failed: {e}')
                return
            log(f'play demo move {uci}')
            self._reply(sock, req_id, True, played=uci)
            return
        self._reply(sock, req_id, False, reason='missing points or uci')

    # -------------------------------------------------------------- loop

    def _recognition_loop(self):
        """Run recognition off the selector loop.

        reader.read() and detect_board()/detect_side() take tens of
        milliseconds each; running them inline stalled command pickup and
        frame publishing, which showed up as input/recognition lag.
        """
        while self.running:
            now = time.monotonic()
            with self.lock:
                self._process_frames(now)
            time.sleep(0.01)

    def run(self):
        self.start()
        threading.Thread(target=self._recognition_loop, daemon=True).start()
        try:
            while self.running:
                now = time.monotonic()
                if self.args.demo:
                    self.source.pulse(now)
                self._publish_frame()
                if (self.frame_writer is not None
                        and self.frame_writer.seq != self.last_frame_notify):
                    self.last_frame_notify = self.frame_writer.seq
                    self._emit({'ev': 'frame', 'seq': int(self.last_frame_notify)})
                for key, mask in self.selector.select(0.01):
                    if key.data is None:
                        self._accept()
                        continue
                    sock = key.data
                    if mask & selectors.EVENT_WRITE:
                        self._flush(sock)
                    if mask & selectors.EVENT_READ and sock in self.clients:
                        self._read_client(sock)
        finally:
            self.cleanup()

    def cleanup(self):
        for sock in list(self.clients):
            self._drop(sock)
        if self.server is not None:
            try:
                self.selector.unregister(self.server)
            except Exception:
                pass
            try:
                self.server.close()
            except OSError:
                pass
        try:
            self.selector.close()
        except Exception:
            pass
        if self.frame_writer is not None:
            self.frame_writer.stop()
            self.frame_writer.join(timeout=1.0)
            self.frame_writer.close_ring()
            try:
                if os.path.exists(self.ring_path):
                    os.unlink(self.ring_path)
            except OSError:
                pass
        try:
            self.stack.close()
        except Exception as e:
            log(f'device cleanup: {e}')
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
        except OSError:
            pass
        log('worker stopped')


def main():
    parser = argparse.ArgumentParser(description='Boardline mirror/recognition worker')
    parser.add_argument('--demo', action='store_true', help='use the Demo board, no phone')
    parser.add_argument('--socket', default=f'/tmp/boardline-{os.getuid()}.sock')
    parser.add_argument('--frame', default=None,
                        help='JPEG frame path (default <socket base>.frame.jpg)')
    parser.add_argument('--side', choices=['auto', 'white', 'black'], default='auto',
                        help='side at the bottom; auto detects it from the board')
    args = parser.parse_args()
    worker = Worker(args)
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.cleanup()
    except Exception as e:
        log(f'fatal: {e}')
        worker.cleanup()
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
