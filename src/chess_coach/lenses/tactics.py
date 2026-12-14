"""Tactics lens: hasty move, missed opponent threat and missed own chance.

Each looks at one move of the player that is at least `lenses.min_quality`:
- hasty move: a blunder played under `thresholds.fast_move_seconds` with tension, by the
  rule `thresholds.tension_see` sets (only captures with SEE >= 0, or any capture);
- missed opponent threat: the opponent's best reply wins material or mates;
- missed own chance: the move gives back part of what the opponent's previous move gave.
"""

from __future__ import annotations

import math

import chess

from chess_coach.lenses import dictionary
from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import PIECE_VALUES, GameFacts, PlyFacts, player_eval
from chess_coach.settings import Settings

LENS = "tactics"


def material(board: chess.Board, color: chess.Color) -> int:
    """Material of `color` minus that of the other side, in pawns."""
    total = 0
    for piece in board.piece_map().values():
        value = PIECE_VALUES[piece.piece_type]
        total += value if piece.color == color else -value
    return total


def _hasty(ply: PlyFacts, settings: Settings) -> dict | None:
    if ply.quality != "blunder" or ply.time_spent is None or not ply.tension:
        return None
    limit = settings.get("thresholds.fast_move_seconds")
    if ply.time_spent >= limit:
        return None
    return {"time_spent": ply.time_spent, "fast_move_seconds": limit}


def _threat(ply: PlyFacts, settings: Settings) -> dict | None:
    if ply.tablebase_after is not None:
        if ply.tablebase_after == "loss" and ply.tablebase_before != "loss":
            return {"threat": "tablebase_loss"}
        return None
    if player_eval(ply) == -math.inf:
        return {"threat": "mate", "line": ply.reply_line}
    color = chess.WHITE if ply.player_color == "white" else chess.BLACK
    board = ply.board_before()
    start = material(board, color)
    board.push_uci(ply.uci)
    plies = int(settings.get("lenses.threat_pv_plies"))
    played = []
    for uci in ply.reply_line[:plies]:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            break
        if move not in board.legal_moves:
            break
        board.push(move)
        played.append(uci)
        if board.is_checkmate():
            if board.turn == color:
                return {"threat": "mate", "line": played}
            break
    lost = start - material(board, color)
    if lost >= int(settings.get("lenses.threat_material_pawns")):
        return {"threat": "material", "material_lost": lost, "line": played}
    return None


def _own_chance(ply: PlyFacts, previous: PlyFacts | None, settings: Settings) -> dict | None:
    if previous is None or previous.is_player or previous.win_drop is None or ply.win_drop is None:
        return None
    if not dictionary.at_least(previous.quality, settings.get("lenses.opponent_min_quality")):
        return None
    if ply.win_drop < float(settings.get("lenses.own_chance_share")) * previous.win_drop:
        return None
    return {"opponent_win_drop": previous.win_drop, "opponent_quality": previous.quality}


def analyze(facts: GameFacts, settings: Settings) -> list[Candidate]:
    minimum = settings.get("lenses.min_quality")
    by_ply = facts.by_ply()
    candidates = []
    for ply in facts.player_plies():
        if not dictionary.at_least(ply.quality, minimum):
            continue
        found = (
            ("hasty_move", _hasty(ply, settings)),
            ("missed_opponent_threat", _threat(ply, settings)),
            ("missed_own_chance", _own_chance(ply, by_ply.get(ply.ply - 1), settings)),
        )
        for category, details in found:
            if details is not None:
                candidates.append(Candidate(ply=ply.ply, lens=LENS, category=category, details=details))
    return candidates
