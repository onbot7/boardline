"""Offline tracker regressions. No ADB, Qt, engine, or sprite caches needed."""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import chess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core
import game
from board import position, recover


def after(line, start=None):
    result = start.copy() if start is not None else chess.Board()
    for token in line.split():
        result.push_san(token)
    return result


def tracker(board=None):
    board = chess.Board() if board is None else board
    return game.Match(SimpleNamespace(opening=board, start_board=board.root(),
                                      read=lambda frame: frame), board.turn)


class RecoveryTests(unittest.TestCase):
    def test_pending_move_occurs_once_in_noisy_two_ply_recovery(self):
        m = tracker()
        target = after('e4 e5 Nf3')
        m.pending = target.move_stack[0]
        frame = list(position(target))
        frame[chess.B8] = 'Q'
        m.observe(''.join(frame), 0)
        m.observe(''.join(frame), 1)
        self.assertEqual(m.board.move_stack, target.move_stack)
        self.assertEqual(m.board.fen(), target.fen())
        self.assertIsNone(m.pending)
        self.assertEqual(m.history_san(), '1. e4 e5 2. Nf3')

    def test_same_failed_frame_is_not_searched_again_during_backoff(self):
        m = tracker()
        m.auto = True
        m.suggestion = chess.Move.from_uci('e2e4')
        seen = position(after('e4 e5 Nf3 Nc6 Bb5 a6 Bxc6 dxc6'))
        with patch.object(m, '_explain_from', return_value=None) as search:
            m.observe(seen, 0)
            m.observe(seen, 1)
            attempts = search.call_count
            self.assertGreater(attempts, 0)
            m.observe(seen, 1.1)
            self.assertEqual(search.call_count, attempts)
            self.assertFalse(m.ready or m.auto or m.suggestion)
            self.assertEqual(m.board.fen(), chess.STARTING_FEN)
            m.observe(seen, 1.5)
            self.assertGreater(search.call_count, attempts)
        correct = position(after('e4'))
        m.observe(correct, 1.51)
        m.observe(correct, 1.85)
        self.assertEqual(position(m.board), correct)

    def test_history_cannot_flip_after_a_confirmed_move(self):
        m = tracker(after('e4'))
        before = m.board.fen()
        # A second consecutive white pawn move cannot be explained by flipping.
        frame = position(after('e4 d5 d4'))
        frame = list(frame)
        frame[chess.D5], frame[chess.D7] = '.', 'p'
        with patch('game.recover', return_value=None):
            m.observe(''.join(frame), 0)
            m.observe(''.join(frame), 1)
        self.assertEqual(m.board.fen(), before)
        self.assertFalse(m.ready)

    def test_special_moves_and_shortest_legal_path(self):
        for fen, moves in [
            (chess.STARTING_FEN, 'e4 e5 Nf3'),
            (chess.STARTING_FEN, 'e4 e5 Nf3 Nc6'),
            ('r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1', 'O-O O-O-O'),
            ('4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 20', 'exd6 Kd7'),
            ('4k3/P7/8/8/8/8/8/4K3 w - - 0 20', 'a8=N Kd7'),
        ]:
            with self.subTest(moves=moves):
                source = chess.Board(fen)
                target = after(moves, source)
                path = recover(source, position(target))
                self.assertIsNotNone(path)
                self.assertEqual(len(path), len(moves.split()))
                self.assertFalse(source.move_stack)
                for move in path:
                    self.assertTrue(source.is_legal(move))
                    source.push(move)
                self.assertEqual(position(source), position(target))

    def test_invalid_readings_and_budget(self):
        start = chess.Board()
        self.assertIsNone(recover(start, '.' * 63))
        self.assertIsNone(recover(start, position(after('e4')), budget=0))
        self.assertEqual(recover(start, position(start)), ())
        self.assertIsNone(recover(start, position(after('e4 e5')), max_plies=1))
        self.assertEqual(start.fen(), chess.STARTING_FEN)

    def test_alternate_promotion_choice_is_accepted(self):
        before = chess.Board('7k/P7/8/8/8/8/8/K7 w - - 0 1')
        chosen = chess.Move.from_uci('a7a8n')
        after_move = before.copy()
        after_move.push(chosen)
        m = tracker(before)
        m.pending = chess.Move.from_uci('a7a8q')
        m.observe(position(after_move), 0)
        m.observe(position(after_move), 1)
        self.assertEqual(m.board.move_stack, [chosen])
        self.assertIsNone(m.pending)

    def test_promote_status_and_snapshot(self):
        move = chess.Move.from_uci('h2h1q')
        board = chess.Board()
        board.set_piece_at(chess.H2, chess.Piece.from_symbol('p'))
        self.assertIn('h2 -> h1 = Queen', game.promote_text(move))
        session = core.Session(emit=lambda text: None)
        session.match = SimpleNamespace(
            ready=False, suggestion=None, pending=move, board=board,
            reader=None, auto=False)
        promote = session.snapshot()['promote']
        self.assertEqual(promote['from_name'], 'h2')
        self.assertEqual(promote['to_name'], 'h1')
        self.assertEqual(promote['piece_name'], 'Queen')


if __name__ == '__main__':
    unittest.main()
