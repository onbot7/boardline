"""Boardline game layer: practice board renderer, demo device, match tracker.

    practice_image(board, white)  render a board as a phone-like screenshot
    Demo(white)                   self-playing stand-in for the phone
    Match(reader, white)          tracks the live board, requests and sends
                                  moves, and reports human-readable status
"""

import subprocess
import time
from functools import cache

import chess
from PIL import Image, ImageDraw, ImageFont

from board import position, recover, successors

#: Seconds a freshly observed board must stay stable before it is trusted.
STABLE_SECONDS = 0.32
#: Seconds to wait for a sent move to appear on the board before giving up.
CONFIRM_SECONDS = 3.0
#: Seconds to remember a mismatching placement before re-running recovery.
#: Recovery is deterministic, so this only paces retries while the display
#: itself may still be animating; keep it short so tracking catches up fast.
FAIL_MEMORY_SECONDS = 0.4

PROMOTION_NAMES = {chess.QUEEN: 'Queen', chess.ROOK: 'Rook',
                   chess.BISHOP: 'Bishop', chess.KNIGHT: 'Knight'}


def promote_text(move):
    """Human status line for a promotion that must be done on the phone."""
    name = PROMOTION_NAMES[move.promotion]
    return (f'Promote manually: {chess.square_name(move.from_square)} -> '
            f'{chess.square_name(move.to_square)} = {name} '
            '(arrow shows where; pick it in the popup)')


@cache
def piece_font():
    """DejaVu Sans at sprite size, used to draw the practice pieces."""
    path = subprocess.check_output(['fc-match', '-f', '%{file}', 'DejaVu Sans'], text=True)
    return ImageFont.truetype(path, 64)


def practice_image(board, white, colors=('#eddcc1', '#937150')):
    """Render board as a 640x640 screenshot, White or Black at the bottom.

    The last played move is highlighted, mirroring how chess sites mark the
    from/to squares, so the reader exercises its highlight tolerance.
    """
    image = Image.new('RGB', (640, 640))
    draw = ImageDraw.Draw(image)
    for square in chess.SQUARES:
        i = square ^ (56 if white else 7)
        x, y = (i % 8)*80, (i // 8)*80
        color = colors[(i % 8 + i // 8) % 2]
        if board.move_stack and square in (board.peek().from_square, board.peek().to_square):
            color = '#c3bd50'
        draw.rectangle((x, y, x+79, y+79), fill=color)
        piece = board.piece_at(square)
        if piece:
            glyph = chess.Piece(piece.piece_type, chess.BLACK).unicode_symbol()
            draw.text((x+40, y+37), glyph, font=piece_font(), anchor='mm',
                      fill='white' if piece.color else 'black', stroke_width=1, stroke_fill='black')
    return image


class Demo:
    """A fake chess device that renders its board and plays tapped moves."""

    error = None

    def __init__(self, white):
        self.white = white
        self.board = chess.Board()
        self.image = practice_image(self.board, white)
        self.next = time.monotonic()+1

    def move(self, move):
        """Apply a move and refresh the rendered image."""
        self.board.push(move)
        self.image = practice_image(self.board, self.white)
        self.next = time.monotonic()+1

    def play(self, points, size):
        """Perform the tapped from/to squares as a move on the demo board."""
        a, b = [(y//80*8+x//80) ^ (56 if self.white else 7) for x, y in points]
        self.move(self.board.find_move(a, b))


class Match:
    """Tracks one game: reads the live board, replays unseen moves, keeps a
    pending sent move, and exposes a suggestion for the side to play."""

    def __init__(self, reader, white):
        self.reader = reader
        self.white = white
        self.board = reader.opening.copy()
        start = getattr(reader, 'start_board', None)
        self.start_board = start.copy(stack=False) if start is not None else chess.Board()
        self.pending = self.suggestion = None
        self.sent_at = 0
        self.candidate = None
        self.changed = time.monotonic()
        self.ready = self.auto = False
        self.status = 'Checking position'
        self.failed_seen = None
        self.failed_at = 0
        self._failed_key = None
        self.turn_inferred = bool(getattr(reader, 'turn_inferred', False))
        # True when send() refused a move because the live board no longer
        # matches the tracked position; the window turns this into the
        # stale-match flow instead of sending touches to random squares.
        self.mismatch = False

    def history_san(self):
        """Human-readable SAN history measured from the tracked start."""
        return self.start_board.variation_san(self.board.move_stack)

    def observe(self, image, now):
        """Consume one live frame; advance the board or update the status."""
        seen = self.reader.read(image)
        self.ready = False
        if seen != self.candidate:
            self.candidate, self.changed = seen, now
        if not seen or now - self.changed < STABLE_SECONDS:
            self.status = 'Waiting for a clear, stable board'
            return
        if seen != position(self.board):
            moves = self._explain(seen, now)
            if not moves:
                return
            self.failed_seen = None
            for move in moves:
                self.board.push(move)
            self.pending = self.suggestion = None
        if self.pending:
            self.status = (promote_text(self.pending)
                           if self.pending.promotion else 'Waiting for move confirmation')
            if not self.pending.promotion and now-self.sent_at > CONFIRM_SECONDS:
                self.auto = False
                self.pending = None
                self.status = 'Move not confirmed. Check the board or try Drag.'
        elif outcome := self.board.outcome():
            self.status = 'Game over: ' + outcome.result()
            self.auto = False
        elif self.board.turn != self.white:
            self.status = 'Waiting for opponent'
        else:
            self.ready = True
            self.status = 'Your move' if self.suggestion else 'Analyzing position'

    def _explain(self, seen, now):
        """Map an unexpected placement onto legal moves, or fail loudly.

        Accepts a successor of the current position (possibly after our
        pending move), one misread square against a unique successor, or a
        short legal recovery path.  Returns the move path or ().
        """
        # Cache failures before either search. A remote reader can supply the
        # same stable placement on every tick even when no new frame arrived.
        key = (self.board.fen(), self.pending)
        cached = (seen == self.failed_seen and key == self._failed_key
                  and now - self.failed_at < FAIL_MEMORY_SECONDS)
        # Promotion was suggested as a queen; if the human picked another
        # piece on the phone, accept that promotion instead of stalling.
        if (not cached and self.pending is not None and self.pending.promotion
                and isinstance(seen, str) and len(seen) == 64):
            for piece in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
                alt = chess.Move(self.pending.from_square, self.pending.to_square,
                                 promotion=piece)
                if alt in self.board.legal_moves:
                    trial = self.board.copy(stack=False)
                    trial.push(alt)
                    if position(trial) == seen:
                        return (alt,)
        if not cached and isinstance(seen, str) and len(seen) == 64:
            # A guessed turn can make a single reply look like a three-ply
            # detour (knight out, opponent moves, knight back). Check both
            # exact one-ply explanations first, but never flip known history.
            if (self.pending is None and not self.board.move_stack
                    and self.turn_inferred and not self.board.is_check()):
                for candidate in (self.board, self.board.copy(stack=False)):
                    if candidate is not self.board:
                        candidate.turn = not candidate.turn
                    if not candidate.is_valid():
                        continue
                    direct = next((p for pos, p in successors(candidate) if pos == seen), None)
                    if direct:
                        if candidate.turn != self.board.turn:
                            self.board.turn = self.start_board.turn = candidate.turn
                            self.auto = False
                        return direct
            path = self._explain_from(self.board, seen, self.pending)
            if path:
                return path
        if not cached:
            self.failed_seen, self.failed_at, self._failed_key = seen, now, key
        self.status = 'Board mismatch. Restore the position or reset.'
        self.auto = self.ready = False
        self.suggestion = None
        return ()

    def _explain_from(self, board, seen, pending):
        """Explain an unexpected placement from board, or return None."""
        if pending is not None and not board.is_legal(pending):
            return None
        trial = board.copy(stack=False)
        if pending is not None:
            trial.push(pending)
        prefix = tuple(trial.move_stack)
        # Prefer exact evidence, even if a shorter, noisy path looks plausible.
        path = recover(trial, seen, 4)
        if path is not None:
            return prefix + path

        # At most one misread square across the pending move and two replies.
        # The trial stack already contains the pending move; never prepend it
        # again. Reject ambiguous placements instead of guessing a move.
        if abs(trial.occupied.bit_count() - (64 - seen.count('.'))) > 3:
            return None
        nearby = {}
        def visit(remaining):
            diff = 0
            for sq, symbol in enumerate(seen):
                piece = trial.piece_at(sq)
                diff += (piece.symbol() if piece else '.') != symbol
                if diff > 1 + 4 * remaining:
                    return
            if diff == 1 and trial.move_stack:
                nearby.setdefault(position(trial), tuple(trial.move_stack))
            if remaining:
                for move in trial.legal_moves:
                    trial.push(move)
                    visit(remaining - 1)
                    trial.pop()
                    if len(nearby) > 1:
                        return

        visit(2)
        return next(iter(nearby.values())) if len(nearby) == 1 else None

    def send(self, device, now):
        """Play the suggestion on device, verifying the live board first.

        Sets mismatch=True and sends nothing when the frame no longer shows
        the tracked position; the caller decides how to surface that.
        """
        move = self.suggestion
        self.mismatch = False
        if not (self.ready and move and move in self.board.legal_moves):
            return
        if self.reader.read(device.image) != position(self.board):
            self.auto = self.ready = False
            self.mismatch = True
            return
        self.pending, self.suggestion = move, None
        self.sent_at = now
        self.ready = False
        self.changed = now
        self.status = 'Waiting for move confirmation'
        if isinstance(device, Demo):
            device.move(move)
        elif move.promotion:
            self.status = promote_text(move)
            self.auto = False
        else:
            device.play([self.reader.points[move.from_square], self.reader.points[move.to_square]],
                        self.reader.size)
