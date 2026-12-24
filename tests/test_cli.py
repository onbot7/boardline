"""Offline tests for Boardline theme safety and sprite caches.

Run with: .venv/bin/python tests/test_cli.py
(checks.py stays the contract for ./run --test and is not modified here.)
"""

import os
import sys
import tempfile
from types import SimpleNamespace

import chess
import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import board as board_mod
import core
import workers.mirror_worker as worker_mod
from board import (Reader, ThemeMismatch, detect_board, position,
                   theme_cache_path, theme_colours)
from game import practice_image


BROWN = ('#eddcc1', '#937150')
GREEN = ('#ebecd0', '#739552')


def midgame(white=True, colors=BROWN):
    b = chess.Board()
    for san in 'e4 e5 Nf3 Nc6 Bb5 a6 Bxc6 dxc6 O-O'.split():
        b.push_san(san)
    return b, practice_image(b, white, colors)


def test_save_and_from_sprites_same_theme():
    with tempfile.TemporaryDirectory() as td:
        start = chess.Board()
        img = practice_image(start, True, BROWN)
        reader = Reader(img, (0, 0, 640, 640), True)
        path = os.path.join(td, 'sprites.npz')
        assert reader.save_sprites(path)
        data = np.load(path)
        assert 'theme_light' in data.files and 'theme_dark' in data.files
        assert str(data['theme_hash']) == reader.theme_hash

        board, live = midgame(True, BROWN)
        loaded = Reader.from_sprites(live, (0, 0, 640, 640), path)
        assert loaded.theme_hash == reader.theme_hash
        assert loaded.read(live) == position(board)
        assert loaded.neutral == reader.neutral
    print('save_sprites/from_sprites same theme passed')


def test_theme_mismatch_refused():
    with tempfile.TemporaryDirectory() as td:
        start = chess.Board()
        brown_reader = Reader(practice_image(start, True, BROWN),
                              (0, 0, 640, 640), True)
        path = os.path.join(td, 'sprites.npz')
        assert brown_reader.save_sprites(path)

        board, green_live = midgame(True, GREEN)
        try:
            Reader.from_sprites(green_live, (0, 0, 640, 640), path)
        except ThemeMismatch as e:
            assert 'Theme mismatch' in str(e)
        else:
            raise AssertionError('sprites from another theme were accepted')

        # Old cache without theme identity must also be refused.
        legacy = os.path.join(td, 'legacy.npz')
        np.savez_compressed(
            legacy, templates=brown_reader.templates,
            labels=np.array(list(brown_reader.labels)),
            white=np.array(True), neutral=np.array(bool(brown_reader.neutral)))
        try:
            Reader.from_sprites(green_live, (0, 0, 640, 640), legacy)
        except ThemeMismatch:
            pass
        else:
            raise AssertionError('unidentified legacy sprites were accepted')
    print('theme mismatch and missing identity refused passed')


def test_theme_hash_and_cache_identity():
    start = chess.Board()
    brown = Reader(practice_image(start, True, BROWN), (0, 0, 640, 640), True)
    green = Reader(practice_image(start, True, GREEN), (0, 0, 640, 640), True)
    assert brown.theme_hash != green.theme_hash
    again = Reader(practice_image(start, True, BROWN), (0, 0, 640, 640), True)
    assert brown.theme_hash == again.theme_hash
    assert theme_cache_path('/tmp/x', brown.theme_hash) == \
        f'/tmp/x/sprites-{brown.theme_hash}.npz'
    light, dark = theme_colours(brown.analyse(practice_image(start, True, BROWN)))
    assert light.shape == (3,) and dark.shape == (3,)
    print('theme hash and per-theme cache path passed')


def make_worker(tmp):
    args = SimpleNamespace(demo=False, side='white', socket=os.path.join(tmp, 'bl.sock'),
                           frame=None, engine=None, time=8.0, session='x',
                           log=None, status=None, cmd_file=None, state=None, fen=None)
    worker = worker_mod.Worker(args)
    worker.path = os.path.join(tmp, 'bl.sock')
    events = []
    worker._emit = lambda event: events.append(event)
    old_dir, old_cache = worker_mod.SPRITE_DIR, worker_mod.SPRITE_CACHE
    worker_mod.SPRITE_DIR = os.path.join(tmp, 'cache')
    worker_mod.SPRITE_CACHE = os.path.join(worker_mod.SPRITE_DIR, 'sprites.npz')
    os.makedirs(worker_mod.SPRITE_DIR, exist_ok=True)
    return worker, events, old_dir, old_cache


def test_worker_refuses_theme_mismatch_and_blocks():
    with tempfile.TemporaryDirectory() as td:
        worker, events, old_dir, old_cache = make_worker(td)
        try:
            # Save brown sprites under the brown per-theme cache key.
            start = chess.Board()
            brown_img = practice_image(start, True, BROWN)
            brown = Reader(brown_img, (0, 0, 640, 640), True)
            brown.save_sprites(theme_cache_path(worker_mod.SPRITE_DIR,
                                                brown.theme_hash))
            board, green_live = midgame(True, GREEN)
            box = detect_board(green_live)

            # First probe: mismatch refused, clear user message emitted.
            assert not worker._try_auto_calibrate(green_live)
            assert worker.reader is None
            assert any(e.get('ev') == 'unreadable'
                       and 'Theme mismatch' in e.get('reason', '')
                       for e in events), events
            assert worker.auto_theme_mismatch

            # Wait for two stable geometry passes before the single retry.
            assert not worker._try_auto_calibrate(green_live)
            assert not worker._try_auto_calibrate(green_live)
            # Retry mismatched again: now blocked until explicit find.
            assert worker.auto_blocked
            assert worker.reader is None
            assert any(e.get('ev') == 'unreadable'
                       and 'Theme mismatch' in e.get('reason', '')
                       for e in events), events
            events.clear()
            assert not worker._try_auto_calibrate(green_live)
            assert worker.auto_blocked and not events

            # Matching theme sprites still resync without a FEN.
            worker._reset_auto_state()
            brown_board, brown_live = midgame(True, BROWN)
            worker.path = os.path.join(td, 'new.sock')
            reader = worker._sprites_fallback(brown_live, box)
            assert reader is not None
            assert reader.read(brown_live) == position(brown_board)
        finally:
            worker_mod.SPRITE_DIR, worker_mod.SPRITE_CACHE = old_dir, old_cache
    print('worker theme mismatch refusal and auto-block passed')


def test_control_stays_uncalibrated_on_theme_mismatch():
    class FakeRemote:
        remote = True
        error = None
        size = (720, 1440)
        image = SimpleNamespace(size=(720, 1440))

        def set_size(self, size):
            self.size = size

        def set_geometry(self, box, white, size=None):
            raise AssertionError('geometry adopted after theme mismatch')

        def calibrate(self, box, white=None, fen=None):
            raise AssertionError('auto-calibrated after theme mismatch')

    logs = []
    session = core.Session(white=True, emit=logs.append,
                           device=FakeRemote(), live=True)
    session.handle_event({'ev': 'unreadable',
                          'reason': 'Theme mismatch. Start the bot game and calibrate once (find) for this theme.',
                          'size': [720, 1440]})
    assert session.match is None
    assert session.status == ('Theme mismatch. Start the bot game and '
                              'calibrate once (find) for this theme.')
    assert any('Theme mismatch' in line for line in logs), logs
    print('control stays uncalibrated with theme message passed')


def test_frame_ring_roundtrip():
    import frame_ring
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, 'ring.frames')
        writer = frame_ring.FrameRingWriter(path)
        try:
            first = Image.new('RGB', (64, 48), (12, 34, 56))
            writer.publish(first)
            reader = frame_ring.FrameRingReader(path=path)
            try:
                view = reader.latest()
                assert view is not None
                assert (view.width, view.height, view.stride) == (64, 48, 192)
                assert view.valid()
                assert bytes(view.buffer[:3]) == bytes((12, 34, 56))
                assert reader.latest().seq == view.seq
                second = Image.new('RGB', (32, 24), (7, 8, 9))
                writer.publish(second)
                newer = reader.latest()
                assert newer.seq > view.seq
                assert (newer.width, newer.height) == (32, 24)
                assert bytes(newer.buffer[:3]) == bytes((7, 8, 9))
            finally:
                reader.close()
        finally:
            writer.close()
    print('shared-memory frame ring roundtrip passed')


def main():
    test_save_and_from_sprites_same_theme()
    test_theme_mismatch_refused()
    test_theme_hash_and_cache_identity()
    test_worker_refuses_theme_mismatch_and_blocks()
    test_control_stays_uncalibrated_on_theme_mismatch()
    test_frame_ring_roundtrip()
    print('All theme safety tests passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
