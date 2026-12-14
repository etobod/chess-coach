"""Plan 083 M1 AC-01: static exchange evaluation of a capture (`chess_coach.see`)."""

import chess
import pytest

from chess_coach import see

# (FEN, capture, result in pawns for the side making the capture), from AC-01.
CASES = [
    # An undefended knight taken by a pawn.
    ("4k3/8/8/3n4/4P3/8/8/4K3 w - - 0 1", "e4d5", 3),
    # A queen takes a pawn that a pawn defends: 1 - 9.
    ("4k3/8/4p3/3p4/8/8/8/3QK3 w - - 0 1", "d1d5", -8),
    # A rook takes a rook defended once by a rook; the second white rook behind it (x-ray) takes back.
    ("3r3k/8/8/3r4/8/8/3R4/3R3K w - - 0 1", "d2d5", 5),
    # En passant of an undefended pawn.
    ("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1", "e5d6", 1),
    # The black king defends the knight but may not take back on a square the b3 bishop covers.
    ("8/8/4k3/3n4/8/1B6/8/3RK3 w - - 0 1", "d1d5", 3),
    # The black king is the last attacker and the square is not defended: it takes the rook, 3 - 5.
    ("8/8/4k3/3n4/8/8/8/3RK3 w - - 0 1", "d1d5", -2),
]


@pytest.mark.parametrize("fen, uci, expected", CASES)
def test_see_values(fen, uci, expected):
    board = chess.Board(fen)
    before = (board.fen(), list(board.move_stack))

    assert see.see(board, chess.Move.from_uci(uci)) == expected
    assert (board.fen(), list(board.move_stack)) == before


def test_piece_values():
    assert {piece: see.PIECE_VALUES[piece] for piece in (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK,
                                                         chess.QUEEN)} == {
        chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}
