"""Headless Boardline session: the Window logic without any Qt imports.

State machine owning Match, the stale-match flow, geometry checks, Set FEN,
Find board, touch injection and the autoplay tick.  Output goes through an
emit(text) callback instead of widgets, so the same code can drive a local
Demo/Mirror device or a remote mirror worker over the unix socket.

Invariants kept from main.py (tested by checks.py and the headless smoke):

- send() never recalibrates; it verifies geometry with recalibrate=False and
  turns a change or Match.mismatch into the stale flow.
- Periodic tick geometry checks and Find board / touch presses may recalibrate.
- Mirror touches outside the calibrated board are ignored unless whole screen
  is explicitly enabled.
- Set FEN restores tracking from any position.
"""

import inspect
import time

import chess

from board import Reader, detect_board, detect_side, opening_from_occupancy, position
from game import Demo, Match, PROMOTION_NAMES, STABLE_SECONDS
from players import MODEL, choose

#: Seconds between automatic geometry checks of the live frame.
GEOMETRY_INTERVAL = 1.5
#: Pixel drift of the board box that counts as "the board moved".
BOX_TOLERANCE = 5


def make_reader(image, box, white=None, board=None):
    """Build a Reader labelled with a known position when one is available."""
    if board is None:
        return Reader(image, box, white)
    if 'board' in inspect.signature(Reader).parameters:
        return Reader(image, box, white, board=board)
    reader = Reader(image, box, white)
    reader.opening = board.copy(stack=False)
    reader.labels = position(board)
    reader.start_board = board.copy(stack=False)
    return reader


def side_name(white):
    """Human-readable colour name for status messages."""
    return 'White' if white else 'Black'


def box_moved(old, new, tolerance=BOX_TOLERANCE):
    """True when the detected board box drifted beyond the tolerance."""
    return any(abs(int(a) - int(b)) > tolerance for a, b in zip(old, new))


class Session:
    """Headless equivalent of main.Window's tracking and move-play logic.

    ``device`` may be a game.Demo (local demo), a mirror.Mirror (local live)
    or a remote proxy supplied by workers/control.py.  Remote devices expose
    ``remote = True`` plus find/set_fen/calibrate/reset/request_geometry and
    make_reader(reply); everything else uses the same Session code path.
    """

    def __init__(self, white=True, emit=None, device=None, live=None,
                 engine=None, pool=None, seconds=8.0, mode='stockfish',
                 model=MODEL, start_fen=None, auto_side=False):
        self.white = bool(white)
        self.auto_side = bool(auto_side)
        self.emit = emit or (lambda text: print(text, flush=True))
        self.device = device
        if live is None:
            live = (device is not None and not isinstance(device, Demo)
                    and not getattr(device, 'demo', False))
        self.live = bool(live)
        self.engine, self.pool = engine, pool
        self.seconds = seconds
        self.mode = mode
        self.model = model
        self.match = None
        self.job = None
        self.context = None
        self.revision = 0
        self.failed = False
        self.detect = False
        self.stale = False
        self.status = ''
        self.last_status = ''
        self.last_box = None
        self.history_match = None
        self.moves_line = 'Moves'
        self.move_line = ''
        self.last_outside = 0.0
        self.next_check = 0.0
        self.last_seq = -1
        self.last_observe = 0.0
        self.pressed = None
        self.whole = False
        self.drag = False
        self.demo_next = 0.0
        self.start_fen = start_fen
        self.fen_applied = not bool(start_fen)
        self._error_reported = False
        self._auto_cal = -1e9
        self._last_placement = None
        self._new_game_seen = None
        self._new_game_count = 0

    # ------------------------------------------------------------- output

    def append(self, text):
        """Emit one timestamp-friendly log string (multi-line allowed)."""
        self.emit(text)

    def report(self, text):
        """Set the status line and log it when it changes."""
        self.status = text
        if text != self.last_status:
            self.append(text)
            self.last_status = text

    def snapshot(self):
        """Small dict describing the current state for status/state files."""
        m = self.match
        suggestion = None
        promote = None
        last_move = None
        box = None
        size = None
        if m:
            if m.ready and m.suggestion:
                try:
                    san = m.board.san(m.suggestion)
                except (ValueError, AssertionError):
                    san = m.suggestion.uci()
                suggestion = {'uci': m.suggestion.uci(), 'san': san,
                              'from': m.suggestion.from_square,
                              'to': m.suggestion.to_square}
            if m.pending is not None and m.pending.promotion:
                p = m.pending
                promote = {'from': p.from_square, 'to': p.to_square,
                           'piece_name': PROMOTION_NAMES[p.promotion],
                           'from_name': chess.square_name(p.from_square),
                           'to_name': chess.square_name(p.to_square)}
            if m.board.move_stack:
                move = m.board.peek()
                last_move = {'uci': move.uci(), 'from': move.from_square,
                             'to': move.to_square}
            if m.reader is not None:
                box = [int(v) for v in m.reader.box]
                size = [int(v) for v in m.reader.size]
        if size is None and self.device is not None:
            ds = getattr(self.device, 'size', None)
            if ds:
                size = [int(v) for v in ds]
            else:
                image = getattr(self.device, 'image', None)
                isize = getattr(image, 'size', None) if image is not None else None
                if isize:
                    try:
                        size = [int(v) for v in isize]
                    except (TypeError, ValueError):
                        size = None
        return {
            'side': side_name(self.white),
            'white_bottom': bool(self.white),
            'mode': 'live' if self.live else 'demo',
            'status': self.status,
            'move': self.move_line,
            'auto': bool(m and m.auto),
            'stale': bool(self.stale),
            'ready': bool(m and m.ready),
            'failed': bool(self.failed),
            'fen': m.board.fen() if m else '',
            'moves': self.moves_line if m else 'Moves',
            'suggestion': suggestion,
            'promote': promote,
            'last_move': last_move,
            'box': box,
            'size': size,
            'think': float(self.seconds),
        }

    def pause_analysis(self):
        """Stop any pending suggestion; used before recalibration and edits."""
        self.revision += 1
        self.failed = False
        if self.match:
            self.match.suggestion = None
            self.match.auto = False

    def _remote(self):
        return bool(getattr(self.device, 'remote', False))

    # ----------------------------------------------------------- geometry

    def _repoint_reader(self, reader, box, size, white):
        reader.box = tuple(box)
        reader.size = tuple(size)
        if reader.white != white:
            reader.white = white
            reader.order = [i ^ (56 if white else 7) for i in range(64)]
        x, y, right, bottom = reader.box
        w, h = right - x, bottom - y
        reader.points = [(round(x + (i % 8 + .5) * w / 8),
                          round(y + (i // 8 + .5) * h / 8)) for i in reader.order]

    def _apply_geometry_change(self, box, white, size):
        """Recalibrate the existing reader in place (tick/Find semantics)."""
        m = self.match
        if not m:
            return
        self.pause_analysis()
        m.pending = m.candidate = None
        m.ready = False
        self.pressed = None
        self._repoint_reader(m.reader, box, size, white)
        m.white = white
        m.changed = time.monotonic()
        m.status = 'Checking position'
        m.candidate = None
        m.failed_seen = None
        self.white = white
        self.last_box = tuple(box)
        self.stale = False
        self.append(f'Board moved to {tuple(box)}; recalibrated {side_name(white)} bottom.')

    def check_geometry(self, image, recalibrate=True):
        """Verify the live frame still matches the calibrated board.

        Returns True when the board box and side are unchanged.  On a change
        the analysis is paused; with recalibrate the existing reader is
        re-pointed at the new geometry, otherwise the match goes stale.
        """
        m = self.match
        if not (self.live and image and m):
            return True
        try:
            if self._remote():
                box, white = self.device.request_geometry()
                size = self.device.size or m.reader.size
            else:
                box = detect_board(image)
                white = detect_side(image, box)
                size = image.size
        except ValueError as e:
            self.mark_stale(m, f'Board not visible ({e}). Press Find board or Set FEN.')
            return False
        if not box_moved(m.reader.box, box) and white == m.reader.white:
            self.stale = False
            return True
        if recalibrate:
            self._apply_geometry_change(box, white, size)
            return True
        self.mark_stale(m, 'Board changed. Press Find board or Set FEN.')
        return False

    def mark_stale(self, match, message):
        """Park the match until the user recalibrates or sets a FEN."""
        self.pause_analysis()
        self.stale = True
        match.pending = match.suggestion = match.candidate = None
        match.ready = match.auto = False
        self.pressed = None
        self.report(message)

    # -------------------------------------------------------- connection

    def set_whole(self, enabled):
        self.whole = bool(enabled)
        if self.whole:
            self.append('Whole screen input enabled: mirror clicks can reach outside the board.')

    def outside_touch(self, point):
        """Rate-limited notice for mirror clicks outside the board."""
        now = time.monotonic()
        if now - self.last_outside < 2:
            return
        self.last_outside = now
        self.append(f'Click outside board ignored at {tuple(point)}')
        self.report('Click outside board ignored')

    def forward_touch(self, action, point, size):
        """Inject a mirror touch; verify geometry before every new press."""
        if not self.live or not self.device:
            return
        if self.match and not self.whole:
            x, y, right, bottom = self.match.reader.box
            if not (x <= point[0] <= right and y <= point[1] <= bottom):
                self.outside_touch(point)
                if action == 1:
                    self.pressed = None
                return
        if action == 0:
            if self.match and getattr(self.device, 'image', None) and \
                    not self.check_geometry(self.device.image):
                self.pressed = None
                return
            self.pressed = point
            if self.match:
                self.toggle_auto(False)
        try:
            self.device.pointer(action, point, size)
            if action == 1:
                self.pressed = None
                self.append(f'Touch sent at {tuple(point)}')
        except (OSError, RuntimeError) as e:
            self.append(f'Touch failed: {e}')
            self.pressed = None

    # ------------------------------------------------------- calibration

    def reset(self):
        """Drop the current match and rebuild the demo or device state."""
        self.pause_analysis()
        self.match = None
        self.history_match = None
        self.last_box = None
        self.stale = False
        self.detect = False
        self.pressed = None
        self.move_line = ''
        self.moves_line = 'Moves'
        self.demo_next = 0.0
        self.last_seq = -1
        if self._remote():
            reply = self.device.reset(self.white)
            if not self.live:
                if reply.get('ok') and reply.get('labels') is not None:
                    self._adopt_calibration(reply)
                else:
                    self.report('Reset failed: ' + str(reply.get('reason', 'unknown')))
            else:
                self.report('Drag to calibrate, enter Set FEN, or use Control phone for direct taps.')
            return
        if not self.live:
            self.device = Demo(self.white)
            self.calibrate((0, 0, 640, 640))
        else:
            self.report('Drag to calibrate, enter Set FEN, or use Control phone for direct taps.')

    def _sync_remote_placement(self, reply):
        if not self._remote():
            return
        labels = reply.get('labels')
        if labels is not None:
            self.device.latest_placement = labels
            if self.match:
                self.match.candidate = labels
                self.match.changed = time.monotonic() - STABLE_SECONDS

    def _adopt_calibration(self, reply):
        reader = self.device.make_reader(reply)
        self.white = reader.white
        self.match = Match(reader, self.white)
        self.history_match = None
        self.moves_line = 'Moves'
        self.move_line = ''
        self.last_box = reader.box
        self.stale = False
        self.detect = False
        self.pressed = None
        self._sync_remote_placement(reply)
        self.append(f'Board detected {reader.box}\n{self.match.board.fen()}')
        return True

    def calibrate(self, box, automatic=True):
        """Build a fresh Reader from the current frame and start tracking."""
        self.pause_analysis()
        self.pressed = None
        if self._remote():
            # In auto-side mode the worker already picked the side from the
            # board/sprites; never override it with control's placeholder.
            reply = self.device.calibrate(
                box, None if (automatic or self.auto_side) else self.white)
            if not reply.get('ok'):
                message = str(reply.get('reason', 'Calibration failed.'))
                if 'Ambiguous opening' in message:
                    message += ' Use Set FEN for a mid-game position, or reset the game and drag-calibrate.'
                else:
                    message += ' Use Set FEN or drag across the board to calibrate.'
                self.report(message)
                return False
            return self._adopt_calibration(reply)
        image = self.device.image if self.device else None
        if image is None:
            self.report('No frame to calibrate from. Use Set FEN or drag across the board.')
            return False
        self.last_box = box
        try:
            reader = Reader(image, box, None if automatic else self.white)
        except ValueError as e:
            message = str(e)
            if 'Ambiguous opening' in message:
                message += ' Use Set FEN for a mid-game position, or reset the game and drag-calibrate.'
            else:
                message += ' Use Set FEN or drag across the board to calibrate.'
            self.report(message)
            return False
        self.white = reader.white
        self.match = Match(reader, self.white)
        self.history_match = None
        self.moves_line = 'Moves'
        self.move_line = ''
        self.last_box = box
        self.stale = False
        self.append(f'Board detected {box}\n{self.match.board.fen()}')
        return True

    def find(self):
        """Find board: locate the board on the newest frame."""
        self.pause_analysis()
        self.pressed = None
        if not self.device or not getattr(self.device, 'image', None):
            self.detect = True
            self.report('Waiting for a frame to find the board...')
            return False
        self.detect = False
        return self.find_in_image(self.device.image)

    def find_in_image(self, image):
        """Locate and (re)calibrate the board, keeping a healthy match."""
        self.pressed = None
        if self._remote():
            known = self.match.board if self.match else None
            reply = self.device.find(fen=known.fen() if known else None,
                                     white=(self.white if known else None))
            if not reply.get('ok'):
                reason = str(reply.get('reason', 'Board not found.'))
                if self.match:
                    self.report(f'{reason} Current match kept. Use Set FEN or drag to calibrate.')
                else:
                    self.report(f'{reason} Use Set FEN or drag across the board to calibrate.')
                return False
            if self.match:
                m = self.match
                reader = self.device.make_reader(reply)
                m.reader = reader
                m.pending = m.suggestion = m.candidate = None
                m.ready = m.auto = False
                m.changed = time.monotonic()
                m.status = 'Checking position'
                self.last_box = reader.box
                self.stale = False
                self._sync_remote_placement(reply)
                self.append(f'Board re-found {reader.box}\n{m.board.fen()}')
                return True
            return self._adopt_calibration(reply)
        if self.match:
            m = self.match
            try:
                box = detect_board(image)
            except ValueError as e:
                self.report(f'{e} Current match kept. Use Set FEN or drag to calibrate.')
                return False
            try:
                reader = make_reader(image, box, self.white, m.board)
            except ValueError as e:
                self.report(f'{e} Current match kept. Use Set FEN if the position changed.')
                return False
            m.reader = reader
            m.pending = m.suggestion = m.candidate = None
            m.ready = m.auto = False
            m.changed = time.monotonic()
            m.status = 'Checking position'
            self.last_box = box
            self.stale = False
            self.append(f'Board re-found {box}\n{m.board.fen()}')
            return True
        try:
            box = detect_board(image)
        except ValueError as e:
            self.report(f'{e} Use Set FEN or drag across the board to calibrate.')
            return False
        return self.calibrate(box)

    def set_fen(self, fen=None):
        """Start tracking from an explicit FEN on the current frame."""
        if fen is None:
            self.append('Set FEN cancelled.')
            return False
        text = (fen or '').strip()
        if not text:
            self.report('Invalid FEN: empty input.')
            return False
        try:
            board = chess.Board(text)
        except ValueError as e:
            self.report(f'Invalid FEN: {e}')
            return False
        if not board.is_valid():
            self.report('Invalid FEN: position is not legal.')
            return False
        if self._remote():
            box = self.match.reader.box if self.match else self.last_box
            reply = self.device.set_fen(text, box=box)
            if not reply.get('ok'):
                self.report(f'Could not start from FEN: {reply.get("reason", "unknown error")}')
                return False
            return self._finish_set_fen(self.device.make_reader(reply), board, reply)
        if not self.device or self.device.image is None:
            self.report('No live frame available. Connect Android or wait for a frame, then Set FEN.')
            return False
        image = self.device.image
        box = self.match.reader.box if self.match else self.last_box
        if box is None:
            try:
                box = detect_board(image)
            except ValueError as e:
                self.report(f'{e} Drag across the board or Find board, then Set FEN.')
                return False
        try:
            reader = make_reader(image, box, None, board)
        except ValueError as e:
            self.report(f'Could not start from FEN: {e}')
            return False
        return self._finish_set_fen(reader, board, None)

    def _finish_set_fen(self, reader, board, reply):
        self.pause_analysis()
        old_white = self.white
        self.white = reader.white
        self.match = Match(reader, self.white)
        self.pressed = None
        self.history_match = None
        self.moves_line = 'Moves'
        self.move_line = ''
        self.last_box = reader.box
        self.detect = False
        self.stale = False
        if reply is not None:
            self._sync_remote_placement(reply)
        if self.white != old_white:
            self.append(f'Side mismatch: live board shows {side_name(self.white)} at the bottom; '
                        f'flipped view from {side_name(old_white)}.')
        if board.turn != self.white:
            self.append(f'Side mismatch: FEN has {side_name(board.turn)} to move with '
                        f'{side_name(self.white)} at the bottom. Waiting for {side_name(board.turn)}; '
                        f'press Flip side (F) if needed.')
        self.append(f'FEN set {reader.box}\n{self.match.board.fen()}')
        self.report(f'Tracking {side_name(self.white)} bottom from FEN.')
        return True

    def switch_side(self):
        """Flip which colour we play and recalibrate on the live frame."""
        self.white = not self.white
        self.reset()
        if self.device and getattr(self.device, 'image', None):
            return self.find_in_image(self.device.image)
        return False

    # --------------------------------------------------------- move play

    def toggle_auto(self, active):
        if self.match:
            self.match.auto = bool(active)
            self.append('Autoplay enabled' if active else 'Autoplay paused')

    def send(self):
        """Play the suggested move; never recalibrates, refuses on change."""
        if not self.match or self.pressed:
            if not self.match:
                self.append('No match to play a move on.')
            return
        if self.stale:
            self.mark_stale(self.match, 'Board changed. Press Find board or Set FEN.')
            return
        if self.live and getattr(self.device, 'image', None) and \
                not self.check_geometry(self.device.image, recalibrate=False):
            self.append('Move refused: board position or side changed.')
            return
        move = self.match.suggestion
        try:
            if self.live:
                self.device.drag = self.drag
            if self._remote() and move is not None:
                self.device.next_uci = move.uci()
            self.match.send(self.device, time.monotonic())
            if self.match.mismatch:
                self.mark_stale(self.match, 'Board changed. Press Find board or Set FEN.')
                return
            if self.match.pending:
                self.append('Pending confirmation: ' + self.match.pending.uci())
            if not self.live and self._remote():
                self.demo_next = time.monotonic() + 1.0
        except (OSError, RuntimeError) as e:
            self.mark_stale(self.match, f'Touch failed: {e}. Check the board and press f.')

    def finish_job(self):
        """Collect a finished engine/AI job and apply its move."""
        if not self.job or not self.job.done():
            return
        job, self.job = self.job, None
        if not self.match or self.context != (self.revision, self.match.board.fen()):
            self.append('Discarded stale result.')
            return
        try:
            move = job.result()
            if self.match.board.turn == self.white:
                self.match.suggestion = move
            else:
                self.device.move(move)
                if not self.live:
                    self.demo_next = time.monotonic() + 1.0
        except Exception as e:
            self.failed = True
            self.match.auto = False
            self.append(str(e) if isinstance(e, RuntimeError) else type(e).__name__)

    # ------------------------------------------------------ tracking loop

    def _looks_like_opening(self, placement):
        """True when placement is a fresh game position (unique opening)."""
        if not isinstance(placement, str) or len(placement) != 64:
            return False
        white = black = 0
        for idx, ch in enumerate(placement):
            if ch == '.':
                continue
            if ch in 'PNBRQK':
                white |= 1 << idx
            elif ch in 'pnbrqk':
                black |= 1 << idx
            else:
                return False
        try:
            opening_from_occupancy(white, black)
        except ValueError:
            return False
        return True

    def _remote_board(self, data):
        box, white = self._update_remote_geometry(data)
        placement = data.get('placement')
        if placement is None and data.get('fen'):
            placement = data['fen'].split(' ')[0]
        self.device.latest_placement = placement
        self._last_placement = placement
        m = self.match
        if not m:
            return
        if box is not None and (box_moved(m.reader.box, box) or white != m.reader.white):
            self._apply_geometry_change(box, white, self.device.size or m.reader.size)
            m = self.match
        if placement is not None and m:
            # The worker already applied STABLE_SECONDS; treat the stable
            # event as immediately trustworthy inside Match.observe.
            m.candidate = placement
            m.changed = time.monotonic() - STABLE_SECONDS

    def _remote_unreadable(self, data):
        box, white = self._update_remote_geometry(data)
        self.device.latest_placement = None
        reason = data.get('reason')
        m = self.match
        if isinstance(reason, str) and ('Theme mismatch' in reason
                                        or reason.startswith('Auto-calibration paused')):
            message = ('Theme mismatch. Start the bot game and calibrate once '
                       '(find) for this theme.' if 'Theme mismatch' in reason
                       else reason)
            if m:
                self.mark_stale(m, message)
            else:
                self.report(message)
            return
        if m and box is not None and (box_moved(m.reader.box, box) or white != m.reader.white):
            self._apply_geometry_change(box, white, self.device.size or m.reader.size)

    def _remote_geometry(self, data):
        size = data.get('size')
        if not data.get('ok', True):
            if size and hasattr(self.device, 'set_size'):
                self.device.set_size(tuple(size))
            reason = data.get('reason', 'Board not visible')
            if self.match:
                self.mark_stale(self.match,
                                f'Board not visible ({reason}). Press Find board or Set FEN.')
            return
        box, white = self._update_remote_geometry(data)
        m = self.match
        if box is None:
            return
        if not m:
            # Board appeared on its own (worker auto-calibration, including
            # mid-game sprite resync): adopt it once instead of waiting for a
            # manual Find board.
            now = time.monotonic()
            if now - self._auto_cal > 2.0:
                self._auto_cal = now
                self.calibrate(tuple(box), automatic=False)
            return
        if box_moved(m.reader.box, box) or white != m.reader.white:
            self._apply_geometry_change(box, white, self.device.size or m.reader.size)

    def _update_remote_geometry(self, data):
        box = data.get('box')
        size = data.get('size')
        if size and hasattr(self.device, 'set_size'):
            self.device.set_size(tuple(size))
        white = data.get('white')
        if white is None and 'side' in data:
            side = data['side']
            white = side == 'white' if isinstance(side, str) else bool(side)
        if box is not None and white is not None:
            box = tuple(int(v) for v in box)
            self.device.set_geometry(box, bool(white), tuple(size) if size else None)
            return box, bool(white)
        return None, None

    def handle_event(self, data):
        """Consume one JSON event from workers/mirror_worker.py."""
        ev = data.get('ev')
        if ev == 'board':
            self._remote_board(data)
        elif ev == 'unreadable':
            self._remote_unreadable(data)
        elif ev == 'geometry':
            self._remote_geometry(data)
        elif ev == 'error':
            self.append(str(data.get('message', 'Worker error')))
        elif ev == 'ready':
            self.append(f"Worker ready ({data.get('mode', '?')})")
        # replies/pongs are consumed by the socket client

    def tick(self, now=None):
        """Main loop: fresh frames, geometry checks, observation, analysis."""
        now = time.monotonic() if now is None else now
        if self.device is not None and getattr(self.device, 'error', None):
            if not self._error_reported:
                self.append(str(self.device.error))
                self._error_reported = True
            return
        image = self.device.image if self.device else None
        if not self.fen_applied and image:
            self.fen_applied = True
            self.set_fen(self.start_fen)
        if self.detect and image:
            self.detect = False
            self.find_in_image(image)
        self.finish_job()
        m = self.match
        if not m or self.pressed:
            return
        # Recognition is throttled to ~12/s; remote devices have no frame
        # sequence, so freshness falls back to the time gate like Demo.
        seq = getattr(self.device, 'seq', None)
        fresh = seq is None or seq != self.last_seq
        if seq is not None:
            self.last_seq = seq
        if not fresh or now - self.last_observe < .08:
            return
        self.last_observe = now
        if self.live and image and now >= self.next_check:
            self.next_check = now + GEOMETRY_INTERVAL
            if not self.check_geometry(image):
                return
        if self.stale:
            return
        count = len(m.board.move_stack)
        try:
            m.observe(image, now)
        except ValueError as e:
            self.reset()
            self.report(str(e))
            return
        if len(m.board.move_stack) != count:
            self.failed = False
            self.append('Confirmed: ' + ' '.join(x.uci() for x in m.board.move_stack[count:]))
        # A brand new game on the phone starts from the normal opening. When
        # the old match cannot explain the frame, check whether the placement
        # is a fresh opening; if so, reset and calibrate instead of staying
        # on "Board mismatch".
        if m.status.startswith('Board mismatch'):
            if self._looks_like_opening(self._last_placement):
                if self._new_game_seen == self._last_placement:
                    self._new_game_count += 1
                else:
                    self._new_game_seen = self._last_placement
                    self._new_game_count = 1
                if self._new_game_count >= 2:
                    self._new_game_count = 0
                    self._new_game_seen = None
                    self.append('New game detected; recalibrating.')
                    self.reset()
                    self.find()
                    return
            else:
                self._new_game_seen = None
                self._new_game_count = 0
        if not self.live:
            if self._remote():
                opponent = (m.board.turn != self.white and not m.pending
                            and not m.board.is_game_over() and now >= self.demo_next
                            and m.candidate == position(m.board))
            else:
                opponent = (self.device.board.turn != self.white
                            and now >= self.device.next
                            and self.device.board.fen() == m.board.fen()
                            and not m.board.is_game_over())
        else:
            opponent = False
        if not self.failed and not self.job and (opponent or (m.ready and not m.suggestion)):
            self.context = self.revision, m.board.fen()
            ai = self.mode == 'ai' and not opponent
            model = self.model if ai else None
            if ai and not model:
                self.failed = True
                m.auto = False
                self.append('Select a model.')
            elif self.engine is not None and self.pool is not None:
                self.job = self.pool.submit(choose, m.board.copy(), self.engine,
                                            self.seconds, model, self.emit)
        if m.ready and m.suggestion and m.auto:
            self.send()
        self.report('Analysis paused. See output and retry.' if self.failed else m.status)
        ready = bool(m.ready and m.suggestion)
        self.move_line = (f'{m.board.san(m.suggestion)}   {m.suggestion.uci()}'
                          if ready else '')
        if self.history_match is not m or count != len(m.board.move_stack):
            self.history_match = m
            try:
                moves = m.history_san()
            except (ValueError, AssertionError, IndexError) as e:
                moves = ''
                self.append(f'Move history unavailable: {e}')
            self.moves_line = 'Moves: ' + moves[-130:] if moves else 'Moves'
