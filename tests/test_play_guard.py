"""Offline tests for the pre-tap guard: no touch on a stale or off-theme frame."""
import os
import sys
import tempfile
from types import SimpleNamespace

import chess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core
import workers.mirror_worker as worker_mod
from board import detect_board, position
from game import Match, practice_image

BROWN = ('#eddcc1', '#937150')
GREEN = ('#ebecd0', '#739552')


def make_worker(tmp):
    args = SimpleNamespace(demo=False, side='white', socket=os.path.join(tmp, 'bl.sock'),
                           frame=None, engine=None, time=8.0, session='x',
                           log=None, status=None, cmd_file=None, state=None, fen=None)
    worker = worker_mod.Worker(args)
    worker.path = os.path.join(tmp, 'bl.sock')
    worker._emit = lambda event: None
    old_dir, old_cache = worker_mod.SPRITE_DIR, worker_mod.SPRITE_CACHE
    worker_mod.SPRITE_DIR = os.path.join(tmp, 'cache')
    worker_mod.SPRITE_CACHE = os.path.join(worker_mod.SPRITE_DIR, 'sprites.npz')
    os.makedirs(worker_mod.SPRITE_DIR, exist_ok=True)
    return worker, old_dir, old_cache


class FakeSource:
    def __init__(self, image):
        self.image = image
        self.drag = False
        self.played = []

    def play(self, points, size):
        self.played.append((points, size))


def test_worker_play_guard():
    with tempfile.TemporaryDirectory() as td:
        worker, old_dir, old_cache = make_worker(td)
        try:
            board = chess.Board()
            for san in 'e4 e5 Nf3 Nc6'.split():
                board.push_san(san)
            image = practice_image(board, True, BROWN)
            box = detect_board(image)
            reader = core.make_reader(image, box, True, board)
            expected = position(board)
            points = [[100, 100], [200, 200]]
            cmd = {'uci': 'e2e4', 'points': points, 'size': list(image.size)}

            # 1. Healthy frame with matching placement: tap is allowed.
            worker.source = FakeSource(image)
            worker.reader = reader
            worker.geometry_ok = True
            worker.geometry_reason = None
            worker.latest_placement = expected
            replies = []
            worker._send = lambda sock, event: replies.append(event)
            worker._play_command(None, 1, dict(cmd, expected=expected))
            assert replies[-1]['ok'] and worker.source.played, replies

            # 2. A newer placement arrived: the stale command is refused.
            worker.source = FakeSource(image)
            worker.latest_placement = expected
            worker._play_command(None, 2, dict(cmd, expected='.' * 64))
            assert not replies[-1]['ok'] and not worker.source.played
            assert 'Board changed' in replies[-1]['reason']

            # 3. The frame itself moved on even though latest_placement was not
            #    refreshed yet: reader.read disagrees, refuse.
            ahead = board.copy()
            ahead.push_san('Bb5')
            moved = practice_image(ahead, True, BROWN)
            worker.source = FakeSource(moved)
            worker.latest_placement = expected
            worker._play_command(None, 3, dict(cmd, expected=expected))
            assert not replies[-1]['ok'] and not worker.source.played

            # 4. Geometry check failed earlier (theme switched): refuse.
            worker.source = FakeSource(image)
            worker.latest_placement = expected
            worker.geometry_ok = False
            worker.geometry_reason = worker_mod.THEME_MESSAGE
            worker._play_command(None, 4, dict(cmd, expected=expected))
            assert not replies[-1]['ok'] and not worker.source.played
            assert 'Theme mismatch' in replies[-1]['reason']

            # 5. Board drawn in another theme with the same placement: refuse.
            other = practice_image(board, True, GREEN)
            worker.source = FakeSource(other)
            worker.geometry_ok = True
            worker.latest_placement = expected
            worker._play_command(None, 5, dict(cmd, expected=expected))
            assert not replies[-1]['ok'] and not worker.source.played
            assert 'Theme mismatch' in replies[-1]['reason']

            # 6. No expected placement (manual pointer) still guarded by
            #    geometry/theme/board checks; healthy frame allowed.
            worker.source = FakeSource(image)
            worker.latest_placement = expected
            worker._play_command(None, 6, dict(cmd))
            assert replies[-1]['ok'] and worker.source.played
        finally:
            worker_mod.SPRITE_DIR, worker_mod.SPRITE_CACHE = old_dir, old_cache
    print('worker pre-tap guard passed')


def test_remote_play_surfaces_refusal():
    from workers.control import RemoteDevice

    class FakeClient:
        def __init__(self, reply):
            self.reply = reply
            self.sent = []

        def request(self, cmd, timeout=15.0, **fields):
            return self.reply

        def send(self, cmd, **fields):
            self.sent.append((cmd, fields))

    ok_client = FakeClient({'ev': 'reply', 'ok': True, 'played': 'e2e4'})
    device = RemoteDevice(ok_client, demo=False)
    device.size = (640, 640)
    device.latest_placement = 'x' * 64
    device.next_uci = 'e2e4'
    device.play([(1, 1), (2, 2)], (640, 640))
    assert device.next_uci is None

    bad_client = FakeClient({'ev': 'reply', 'ok': False, 'reason': 'Board changed'})
    device = RemoteDevice(bad_client, demo=False)
    device.size = (640, 640)
    device.latest_placement = 'x' * 64
    device.next_uci = 'e2e4'
    try:
        device.play([(1, 1), (2, 2)], (640, 640))
    except RuntimeError as e:
        assert 'Board changed' in str(e)
    else:
        raise AssertionError('rejected play did not raise')
    print('remote play refusal surfaces as RuntimeError passed')


def test_send_failure_marks_stale():
    class FakeDevice:
        remote = True
        error = None

        def __init__(self, image):
            self.image = image
            self.size = image.size
            self.drag = False

        def play(self, points, size):
            raise RuntimeError('Board changed')

        def pointer(self, action, point, size):
            pass

        def move(self, move):
            pass

        def set_size(self, size):
            self.size = tuple(size)

        def set_geometry(self, box, white, size=None):
            self.size = size or self.size

        def request_geometry(self):
            return (0, 0, 640, 640), True

    board = chess.Board()
    image = practice_image(board, True, BROWN)
    reader = core.make_reader(image, (0, 0, 640, 640), True, board)
    device = FakeDevice(image)
    logs = []
    session = core.Session(white=True, emit=logs.append, device=device, live=True)
    session.match = Match(reader, True)
    session.match.ready = True
    session.match.suggestion = chess.Move.from_uci('e2e4')
    session.send()
    assert session.stale
    assert session.match.pending is None and not session.match.auto
    assert any('Touch failed' in line and 'press f' in line for line in logs), logs
    print('send failure marks match stale passed')


if __name__ == '__main__':
    test_worker_play_guard()
    test_remote_play_surfaces_refusal()
    test_send_failure_marks_stale()
    print('All pre-tap guard tests passed')
