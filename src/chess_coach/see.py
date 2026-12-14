"""Static exchange evaluation (SEE): the material result of a whole exchange on one square.

`see(board, move)` plays out every capture on the target square of `move`, each side
taking back with its least valuable attacker and stopping when going on would lose.
Pins of the attackers are ignored (the usual approximation); the king takes part only
as the last attacker, never into a defended square.
"""

from __future__ import annotations

import chess

# Piece values in pawns, for exchanges, the endgame definition and material counts.
# The king counts 0 in material; its special place in an exchange is handled in `see`.
PIECE_VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}

_ORDER = (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN, chess.KING)


def _least_attacker(board: chess.Board, color: chess.Color, square: chess.Square) -> chess.Square | None:
    attackers = board.attackers(color, square)
    for piece_type in _ORDER:
        found = attackers & board.pieces(piece_type, color)
        if found:
            return next(iter(found))
    return None


def see(board: chess.Board, move: chess.Move) -> int:
    """The material result in pawns of the capture `move` and the exchange after it.

    Positive: the side making the capture wins material. A move that is not a capture
    gives 0. `board` is left unchanged.
    """
    if not board.is_capture(move):
        return 0
    work = board.copy(stack=False)
    target = move.to_square
    mover = work.piece_at(move.from_square)
    if mover is None:
        return 0
    if work.is_en_passant(move):
        captured = PIECE_VALUES[chess.PAWN]
        work.remove_piece_at(chess.square(chess.square_file(target), chess.square_rank(move.from_square)))
    else:
        victim = work.piece_at(target)
        captured = PIECE_VALUES[victim.piece_type] if victim else 0
    on_square = PIECE_VALUES[mover.piece_type]
    gains = [captured]
    if move.promotion:
        gains[0] += PIECE_VALUES[move.promotion] - PIECE_VALUES[chess.PAWN]
        on_square = PIECE_VALUES[move.promotion]
    work.remove_piece_at(move.from_square)
    side = not mover.color
    while True:
        square = _least_attacker(work, side, target)
        if square is None:
            break
        piece_type = work.piece_type_at(square)
        work.remove_piece_at(square)
        if piece_type == chess.KING and work.attackers(not side, target):
            break
        gains.append(on_square - gains[-1])
        on_square = PIECE_VALUES[piece_type]
        side = not side
    for depth in range(len(gains) - 1, 0, -1):
        gains[depth - 1] = -max(-gains[depth - 1], gains[depth])
    return gains[0]
