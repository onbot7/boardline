"""Boardline board analysis: geometry detection, tile features, position reading.

Public surface (used by the UI, the mirror loop and the acceptance tests):

    position(board)            64-character piece placement, a1..h8 order
    recover(board, target)     short legal move path from board to target
    successors(board, pending) {placement: move path} one-ply lookahead map
    detect_board(image)        (x, y, right, bottom) box of the chessboard
    detect_side(image, box)    True when White sits at the bottom of the box
    Reader(image, box, white=None, board=None)  calibrated tile reader

Side detection heuristic
------------------------
Every chessboard screenshot has a light square in its top-left corner,
whatever colour sits at the bottom (both a8 and h1 are light squares).  The
square colour of each tile therefore follows from its position alone.  For
every occupied tile we compare the piece luminance against the luminance of
that tile's *own* square: white pieces are lighter than their square and
black pieces darker, on every common theme.  Naive medians of the outer
ranks fail on themed boards (the Chess.com green theme puts black pieces on
dark squares whose brightness is close to the pieces themselves); comparing
each piece to its own square removes the theme from the equation entirely.
Only tiles on light squares are scored, where the piece-vs-square contrast
is largest and the sign of the delta directly names the piece colour.
"""

import hashlib
import os
from dataclasses import dataclass

import chess
import numpy as np
from PIL import Image

#: Mean piece coverage (mask channel) above which a tile counts as occupied.
OCCUPIED = 0.13
#: Median piece-vs-square luminance gap below which the side is ambiguous.
SIDE_MARGIN = 0.03
#: Clearly piece-like pixels a tile needs before its delta is trusted.
PIECE_PIXELS = 8
#: L1 RGB distance between cached and live square backgrounds above which
#: the cached sprites belong to a different board theme.
THEME_DISTANCE = 60


def position(board):
    """Return the piece placement of board as a 64-character a8..h1 string."""
    return ''.join(piece.symbol() if (piece := board.piece_at(sq)) else '.'
                   for sq in chess.SQUARES)


def recover(board, target, max_plies=4, budget=80000):
    """Find a short legal move path from board to the target placement.

    Used when the physical board jumped ahead by moves that were never
    observed (played while tracking was paused).  Returns a tuple of moves,
    or None when no path within max_plies reaches the target.
    Iterative deepening: the shortest path wins; longer detours that land
    on the same placement are never preferred.
    """
    if not isinstance(target, str) or len(target) != 64:
        return None
    if target == position(board):
        return ()
    if target.count('K') != 1 or target.count('k') != 1:
        return None
    # Build the target masks once in python-chess square order (a1 first).
    # Piece masks alone do not distinguish the two colours.
    wanted = chess.Board.empty()
    for sq, symbol in enumerate(target):
        if symbol != '.':
            if symbol not in 'pnbrqkPNBRQK':
                return None
            wanted.set_piece_at(sq, chess.Piece.from_symbol(symbol))
    trial = board.copy(stack=False)
    nodes = 0

    def search(left):
        nonlocal nodes
        wrong = ((trial.pawns ^ wanted.pawns) | (trial.knights ^ wanted.knights)
                 | (trial.bishops ^ wanted.bishops) | (trial.rooks ^ wanted.rooks)
                 | (trial.queens ^ wanted.queens) | (trial.kings ^ wanted.kings))
        if not left:
            if not wrong and trial.occupied_co == wanted.occupied_co:
                return tuple(trial.move_stack)
            return None
        # Every missing destination costs one move of its colour, except
        # castling, which can fill two. Captures never increase piece counts.
        for color in chess.COLORS:
            have, need = trial.occupied_co[color], wanted.occupied_co[color]
            turns = (left + int(trial.turn == color)) // 2
            lost = have.bit_count() - need.bit_count()
            if lost < 0 or lost > left - turns:
                return None
            missing = need & (~have | wrong)
            if missing.bit_count() > turns:
                if (not turns or missing.bit_count() > turns + 1
                        or not (missing & wanted.kings and missing & wanted.rooks)
                        or not trial.has_castling_rights(color)):
                    return None
        for move in trial.legal_moves:
            if nodes >= budget:
                return None
            nodes += 1
            trial.push(move)
            result = search(left - 1)
            trial.pop()
            if result is not None:
                return result
        return None

    for limit in range(1, max_plies + 1):
        found = search(limit)
        if found is not None or nodes >= budget:
            return found
    return None


def successors(board, pending=None):
    """Yield (placement, move path) for the position and one reply ahead.

    The optional pending move is our own move already sent to the device but
    possibly not visible yet; its result is yielded first so a fast opponent
    reply can be recognised from a single frame.
    """
    trial = board.copy(stack=False)
    prefix = ()
    if pending:
        trial.push(pending)
        prefix = (pending,)
        yield position(trial), prefix
    for move in list(trial.legal_moves):
        trial.push(move)
        yield position(trial), prefix + (move,)
        trial.pop()


def detect_board(image):
    """Locate a centered portrait board by its seven repeating grid edges."""
    w, h = image.size
    if w < 192 or h < w:
        raise ValueError("Use portrait mode or drag the board.")
    gray = np.asarray(image.convert('L'), dtype=np.float32)
    center = w / 2
    # Middle ranks remain mostly empty, even after the opening move.
    edges = np.abs(gray[::5, 2:] - gray[::5, :-2])
    widths = np.arange(round(w*.72), w+1)
    offsets = np.arange(-3, 4)
    lines = np.rint(center + widths[:, None]*offsets/8).astype(int)
    scores = np.zeros(len(widths))
    for offset in offsets:
        edge = edges[:, lines[:, offset+3]-1]
        scores += np.minimum(edge, 85).mean(axis=0)
    side = int(widths[scores.argmax()])
    cell = side/8
    x = round((w-side)/2)
    # Sample near tile edges to avoid the pieces. The light top-left square
    # stays light after a 180-degree rotation.
    files = np.arange(8)
    cols = np.rint(x+(files[:, None]+[.11, .89])*cell).astype(int)
    stripe = gray[:, cols].mean(axis=2)
    contrast = np.median(stripe[:, ::2]-stripe[:, 1::2], axis=1)
    integral = np.r_[0, np.cumsum(np.clip(contrast, -80, 80))]
    starts = np.arange(h-side+1)
    boundaries = np.rint(np.arange(9)*cell).astype(int)
    ranks = np.diff(integral[starts[:, None]+boundaries], axis=1)
    quality = (ranks[:, ::2]-ranks[:, 1::2]).sum(axis=1)/side
    y = int(quality.argmax())
    if quality[y] < 16:
        raise ValueError("Board not found. Drag to calibrate.")
    return x, y, x+side, y+side


class ThemeMismatch(ValueError):
    """Saved sprites were learned from a different board theme."""


def theme_colours(data):
    """Median RGB of the light and dark square backgrounds of a board.

    Uses the parity of each tile's grid position: the top-left playable
    square is always light, whatever colour sits at the bottom of the board.
    Square medians ignore last-move highlights, arrows and pieces.
    """
    bg = np.asarray(data.bg, dtype=np.float32).reshape(64, 3)
    index = np.arange(64)
    light = ((index % 8 + index // 8) % 2) == 0
    return np.median(bg[light], axis=0), np.median(bg[~light], axis=0)


def theme_hash(light, dark, neutral):
    """Stable short key for one board theme (rounded square colours + mode)."""
    def fmt(colour):
        return ','.join(str(int(round(float(v)))) for v in colour)
    key = f'{fmt(light)}|{fmt(dark)}|{int(bool(neutral))}'
    return hashlib.sha1(key.encode('ascii')).hexdigest()[:12]


def theme_cache_path(directory, hash_value):
    """Per-theme sprite cache file path."""
    return os.path.join(directory, f'sprites-{hash_value}.npz')


def themes_match(data, light, dark, neutral):
    """True when live tile backgrounds belong to the cached theme."""
    current_light, current_dark = theme_colours(data)
    distance = max(float(np.abs(current_light - light).sum()),
                   float(np.abs(current_dark - dark).sum()))
    return distance <= THEME_DISTANCE and bool(data.neutral) == bool(neutral)


@dataclass
class TileData:
    """Per-tile statistics in screen order (tile 0 is the top-left tile).

    bg      (64, 3)      background colour per tile (median of tile border)
    mask    (64, 32, 32) piece coverage in [0, 1], background subtracted
    light   (64, 32, 32) luminance of the same pixels
    delta   (64,)        mean piece luminance minus mean square luminance
    occ     (64,)        mean piece coverage over the tile centre
    pieces  (64,)        count of clearly piece-like pixels in the centre
    neutral              True on coloured themes whose pieces are neutral
                         greys (Chess.com and friends)
    """

    bg: np.ndarray
    mask: np.ndarray
    light: np.ndarray
    delta: np.ndarray
    occ: np.ndarray
    pieces: np.ndarray
    neutral: bool


def analyse_tiles(image, box, neutral=None):
    """Extract per-tile statistics from the board box of image.

    neutral selects the piece-separation mode; None measures the theme from
    the tile backgrounds and returns the decision so callers can cache it.
    """
    crop = image.crop(box).resize((256, 256), Image.Resampling.BILINEAR)
    tiles = np.asarray(crop, dtype=np.float32).reshape(8, 32, 8, 32, 3)
    tiles = tiles.transpose(0, 2, 1, 3, 4).reshape(64, 32, 32, 3)
    corners = tiles[:, [2, 2, 29, 29], [2, 29, 2, 29]]
    bg = np.median(corners, axis=1)[:, None, None]
    mask = np.clip((np.max(abs(tiles-bg), axis=3)-15)/30, 0, 1)
    if neutral is None:
        neutral = bool(np.percentile(np.ptp(bg, axis=3), 20) >= 24)
    if neutral:
        # On coloured themes the pieces are neutral greys; colourlessness
        # separates them from tinted squares, arrows and move hints.
        mask = np.clip((23-np.ptp(tiles, axis=3))/9, 0, 1)
    light = tiles.mean(axis=3)/255
    centre_mask = mask[:, 4:-4, 4:-4]
    centre_light = light[:, 4:-4, 4:-4]
    weight = centre_mask.sum(axis=(1, 2))
    piece_lum = (centre_mask*centre_light).sum(axis=(1, 2))/np.maximum(weight, 1)
    square_lum = bg.mean(axis=(1, 2, 3))/255
    return TileData(
        bg=bg,
        mask=mask,
        light=light,
        delta=piece_lum-square_lum,
        occ=centre_mask.mean(axis=(1, 2)),
        pieces=(centre_mask > .5).sum(axis=(1, 2)),
        neutral=neutral,
    )


def side_from_tiles(data):
    """Decide which colour sits at the bottom of the board.

    True for White at the bottom, False for Black, None when the frame does
    not show enough pieces to decide.  See the module docstring: each
    occupied tile on a light square is scored by its piece-vs-square
    luminance delta, and the two board halves are compared.
    """
    index = np.arange(64)
    light_square = (index % 8 + index // 8) % 2 == 0
    occupied = data.occ >= OCCUPIED
    strong = occupied & (data.pieces >= PIECE_PIXELS)
    # Score every occupied tile, not only light-square ones: white pieces
    # are brighter than their square on both colours and black pieces are
    # darker, so the median delta per half separates the sides even in
    # endgames with few pieces. Light-square pieces are the fallback.
    usable = strong
    if usable[:32].sum() < 2 or usable[32:].sum() < 2:
        usable = occupied
    if usable[:32].sum() < 1 or usable[32:].sum() < 1:
        usable = occupied & light_square
    if not usable.any():
        return None
    top = data.delta[:32][usable[:32]]
    bottom = data.delta[32:][usable[32:]]
    if len(top) and len(bottom):
        gap = float(np.median(bottom) - np.median(top))
        if abs(gap) < SIDE_MARGIN:
            lights = occupied & light_square
            t2 = data.delta[:32][lights[:32]]
            b2 = data.delta[32:][lights[32:]]
            if len(t2) and len(b2):
                gap = float(np.median(b2) - np.median(t2))
        return None if abs(gap) < SIDE_MARGIN else bool(gap > 0)
    # All usable pieces sit in one half: their colour names the side.
    delta = float(np.median(data.delta[usable]))
    return None if abs(delta) < SIDE_MARGIN else bool(delta > 0)


def detect_side(image, box):
    """Return True when White is at the bottom of the detected board."""
    side = side_from_tiles(analyse_tiles(image, box))
    if side is None:
        raise ValueError("Could not tell which side is at the bottom.")
    return side


def opening_from_occupancy(white, black):
    """Recover a short opening from two piece-occupancy bitboards.

    Searches legal openings up to five plies deep for a position whose white
    and black occupied sets match the observed bitboards (this also covers a
    reply played while calibration was running).  A unique match is required;
    anything ambiguous is an error because tracking the wrong opening would
    silently corrupt the move history.
    """
    target = (black, white)
    trial = chess.Board()
    for depth in range(5):
        found = {}

        def search(left):
            for color in chess.COLORS:
                turns = (left + int(trial.turn == color)) // 2
                if (target[color] & ~trial.occupied_co[color]).bit_count() > turns:
                    return
                if (trial.occupied_co[color] & ~target[color]).bit_count() > left:
                    return
            if not left:
                if tuple(trial.occupied_co) == target:
                    found[trial.fen()] = trial.copy()
                return
            for move in list(trial.legal_moves):
                trial.push(move)
                search(left-1)
                trial.pop()

        search(depth)
        if len(found) == 1:
            return next(iter(found.values()))
        if found:
            break
    raise ValueError('Ambiguous opening. Clear hints or reset the game.')


def bits(mask):
    """Pack a boolean array into an integer bitboard."""
    return sum(1 << int(i) for i in np.flatnonzero(mask))


class Reader:
    """Reads a calibrated 8x8 board region into chess positions.

    Calibration builds a sprite template for every square of the opening
    position (both square colours included).  Reading a live frame compares
    it against those templates; a robust fallback tolerates a few outlier
    pixels per tile (coach badges, arrows, compression noise).
    """

    def __init__(self, image, box, white=None, board=None):
        x, y, right, bottom = box
        w, h = right-x, bottom-y
        if min(w, h) < 192 or abs(w-h) > max(w, h)*.045:
            raise ValueError("Drag a square around all 64 squares.")
        self.size, self.box, self.white = image.size, box, white
        self.neutral = None
        data = self.analyse(image)
        self.theme_light, self.theme_dark = theme_colours(data)
        self.theme_neutral = bool(self.neutral)
        self.theme_hash = theme_hash(self.theme_light, self.theme_dark,
                                     self.theme_neutral)
        if white is None:
            side = side_from_tiles(data)
            if side is None:
                raise ValueError("Wrong side? Press F to flip.")
            self.white = side
        self.order = np.arange(64) ^ (56 if self.white else 7)
        self.points = [(round(x + (i % 8 + .5)*w/8), round(y + (i // 8 + .5)*h/8))
                       for i in self.order]
        self.templates = self.features(image)
        occupancy = self.templates[:, 0].mean(axis=(1, 2))
        brightness = (self.templates[:, 1].sum(axis=(1, 2))
                      / np.maximum(1, self.templates[:, 0].sum(axis=(1, 2))))
        if board is None:
            # White pieces are brighter than black ones on the outer ranks;
            # the midpoint of the two rank medians splits piece colours.
            if np.median(brightness[:8]) <= np.median(brightness[-8:]):
                raise ValueError("Wrong side? Press F to flip.")
            cutoff = (np.median(brightness[:16])+np.median(brightness[-16:]))/2
            occupied = occupancy >= OCCUPIED
            self.opening = opening_from_occupancy(
                bits(occupied & (brightness > cutoff)),
                bits(occupied & (brightness <= cutoff)))
            self.labels = position(self.opening)
            for pawn in 'Pp':
                sizes = occupancy[np.array(list(self.labels)) == pawn]
                if len(sizes) and sizes.max() > np.median(sizes)*1.45:
                    raise ValueError('Release the dragged piece, then click Find board.')
            self.start_board = chess.Board()
        else:
            self.opening = board.copy(stack=False)
            self.labels = position(board)
            self.start_board = board.copy(stack=False)
        if self.read(image) != self.labels:
            raise ValueError("Pieces unclear. Adjust the selection.")

    def save_sprites(self, path):
        """Persist the learned piece sprites to a cache file.

        Sprites learned from a complete opening (all twelve piece types
        present) let a later session read a board position directly, without
        knowing the opening or asking the user for a FEN.  Returns True when
        saved; incomplete sprite sets (mid-game calibrations) are skipped.
        """
        if not set(self.labels) >= set('PNBRQKpnbrqk'):
            return False
        tmp = str(path) + '.tmp.npz'
        np.savez_compressed(tmp, templates=self.templates,
                            labels=np.array(list(self.labels)),
                            white=np.array(bool(self.white)),
                            neutral=np.array(bool(self.neutral)),
                            theme_light=np.asarray(self.theme_light, dtype=np.float32),
                            theme_dark=np.asarray(self.theme_dark, dtype=np.float32),
                            theme_hash=np.array(str(self.theme_hash)))
        os.replace(tmp, path)
        return True

    @classmethod
    def from_sprites(cls, image, box, path, white=None):
        """Rebuild a reader from cached sprites and read the live position.

        The placement is read directly from the frame; no opening assumption
        is made.  The saved theme identity is checked against the live frame
        first: sprites from another theme are refused with ThemeMismatch so
        a different app or piece-set theme can never be misread.  Side to
        move is resolved by check when possible, otherwise the side at the
        bottom is assumed to move.  Raises ValueError when the board cannot
        be read or the deduced position is illegal.
        """
        data = np.load(path)
        if 'theme_light' not in data.files or 'theme_dark' not in data.files:
            raise ThemeMismatch('Theme mismatch - calibrate this board theme first')
        cached_light = np.asarray(data['theme_light'], dtype=np.float32)
        cached_dark = np.asarray(data['theme_dark'], dtype=np.float32)
        cached_neutral = bool(data['neutral'])
        try:
            current = analyse_tiles(image, box)
        except (ValueError, OSError):
            raise ThemeMismatch('Theme mismatch - calibrate this board theme first') from None
        if not themes_match(current, cached_light, cached_dark, cached_neutral):
            raise ThemeMismatch('Theme mismatch - calibrate this board theme first')
        stored_white = bool(data['white'])
        white = stored_white if white is None else bool(white)
        templates = data['templates']
        labels = ''.join(str(v) for v in data['labels'])
        if white != stored_white:
            # Sprites are square-indexed in the saved orientation. Loading
            # them for the other orientation rotates the square mapping 180
            # degrees, so rotate templates and labels to match.
            templates = templates[::-1]
            labels = labels[::-1]
        x, y, right, bottom = box
        w, h = right - x, bottom - y
        self = cls.__new__(cls)
        self.size, self.box, self.white = image.size, box, white
        self.neutral = cached_neutral
        self.theme_light, self.theme_dark = cached_light, cached_dark
        self.theme_neutral = cached_neutral
        self.theme_hash = theme_hash(cached_light, cached_dark, cached_neutral)
        self.order = np.arange(64) ^ (56 if white else 7)
        self.points = [(round(x + (i % 8 + .5) * w / 8),
                        round(y + (i // 8 + .5) * h / 8)) for i in self.order]
        self.templates = templates
        self.labels = labels
        placement = self.read(image)
        if placement is None:
            raise ValueError('Saved sprites could not read this board.')
        board = chess.Board(None)
        for sq, ch in zip(chess.SQUARES, placement):
            if ch != '.':
                board.set_piece_at(sq, chess.Piece.from_symbol(ch))
        wking, bking = board.king(chess.WHITE), board.king(chess.BLACK)
        if wking is not None and board.is_attacked_by(chess.BLACK, wking):
            board.turn = chess.WHITE
        elif bking is not None and board.is_attacked_by(chess.WHITE, bking):
            board.turn = chess.BLACK
        else:
            board.turn = chess.WHITE if white else chess.BLACK
        if not board.is_valid():
            raise ValueError('Saved sprites gave an illegal position.')
        self.turn_inferred = not board.is_check()
        self.opening = board
        self.start_board = board.copy(stack=False)
        return self

    def analyse(self, image):
        """Measure tile statistics, caching the board-theme decision."""
        if image.size != self.size:
            raise ValueError("Screen rotated. Recalibrate.")
        data = analyse_tiles(image, self.box, self.neutral)
        self.neutral = data.neutral
        return data

    def features(self, image):
        """Return per-square (coverage, luminance) templates in square order."""
        data = self.analyse(image)
        stacked = np.stack([data.mask, data.mask*data.light], axis=1)[:, :, 4:-4, 4:-4]
        return stacked[self.order]

    def read(self, image):
        """Return the position string of the live frame, or None if unclear."""
        actual = self.features(image).reshape(64, -1)
        known = self.templates.reshape(64, -1)
        # Squared distances to all known sprites, including both square colors.
        error = (((actual*actual).sum(1)[:, None] + (known*known).sum(1)
                  - 2*actual@known.T)/actual.shape[1])
        if error.min(axis=1).max() <= .085 and error.min(axis=1).mean() <= .026:
            return ''.join(self.labels[i] for i in error.argmin(axis=1))
        # Robust fallback: coach badges, arrows and compression add a few
        # outlier pixels to a tile. Cap those outliers and re-rank the best
        # standard candidates instead of rejecting the whole frame.
        top = np.argsort(error, axis=1)[:, :12]
        robust = np.empty(64, dtype=np.float32)
        choice = np.empty(64, dtype=np.int32)
        for i in range(64):
            diff = actual[i]-known[top[i]]
            loss = np.minimum(diff*diff, .25).mean(axis=1)
            j = int(loss.argmin())
            robust[i] = loss[j]
            choice[i] = top[i, j]
        if robust.max() > .055 or robust.mean() > .02:
            return None
        return ''.join(self.labels[i] for i in choice)
