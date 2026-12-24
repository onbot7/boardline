"""Offline tests for side detection and cached sprite orientation.

Run with: env LD_LIBRARY_PATH="$PWD/.runtime/lib" PYTHONPATH="$PWD" .venv/bin/python tests/test_sides.py
"""
import os
import sys
import tempfile
import unittest

import chess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from board import (Reader, analyse_tiles, detect_board, position,
                   side_from_tiles)
from game import practice_image

BROWN = ('#eddcc1', '#937150')


class SideTests(unittest.TestCase):
    def test_opening_side_detection(self):
        board = chess.Board()
        for white_bottom in (True, False):
            with self.subTest(white_bottom=white_bottom):
                image = practice_image(board, white_bottom, BROWN)
                box = detect_board(image)
                data = analyse_tiles(image, box)
                self.assertIs(side_from_tiles(data), white_bottom)

    def test_midgame_side_detection(self):
        # Material spread across both halves: white pieces mostly on the top
        # half, black pieces on the bottom half. The side at bottom is black.
        board = chess.Board('r5k1/6pp/5p2/p7/1q6/2N4P/RP3PP1/K3R3 w - - 0 1')
        for white_bottom in (True, False):
            with self.subTest(white_bottom=white_bottom):
                image = practice_image(board, white_bottom, BROWN)
                box = detect_board(image)
                data = analyse_tiles(image, box)
                self.assertIs(side_from_tiles(data), white_bottom)

    def test_reader_reads_both_orientations(self):
        board = chess.Board()
        board.push_san('e4')
        for white_bottom in (True, False):
            with self.subTest(white_bottom=white_bottom):
                image = practice_image(board, white_bottom, BROWN)
                box = detect_board(image)
                reader = Reader(image, box, white_bottom)
                self.assertEqual(reader.read(image), position(board))

    def test_from_sprites_rotates_for_other_orientation(self):
        board = chess.Board()
        white_image = practice_image(board, True, BROWN)
        box = detect_board(white_image)
        reader = Reader(white_image, box, True)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'sprites.npz')
            self.assertTrue(reader.save_sprites(path))
            # Same board drawn with Black at the bottom; sprites saved for
            # White-at-bottom must be rotated 180 degrees, not misread.
            black_image = practice_image(board, False, BROWN)
            self.assertEqual(detect_board(black_image), box)
            reloaded = Reader.from_sprites(black_image, box, path, white=False)
            self.assertEqual(position(reloaded.opening), position(board))
            self.assertIs(reloaded.white, False)
            self.assertEqual(reloaded.read(black_image), position(board))
            # The stored orientation still reads its own orientation.
            same = Reader.from_sprites(white_image, box, path, white=True)
            self.assertEqual(same.read(white_image), position(board))


if __name__ == '__main__':
    unittest.main()
