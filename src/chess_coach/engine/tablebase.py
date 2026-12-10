"""The Lichess endgame tablebase for positions with few pieces.

Following D-03 a tablebase win or loss counts as mate in 1 for the winner, so
its win% is that of any mate; draws, cursed wins and blessed losses count as 0.
"""

from __future__ import annotations

import chess
import httpx

from chess_coach.settings import Settings
from chess_coach.sources.http import HttpError, PoliteClient, RateLimited

TABLEBASE_URL = "https://tablebase.lichess.ovh/standard"
ENGINE_KEY = "tablebase"
_DRAWISH = ("draw", "cursed-win", "blessed-loss")


def wanted(board: chess.Board, settings: Settings) -> bool:
    """Whether the tablebase should be asked about this position."""
    if not settings.get("tablebase.enabled"):
        return False
    # Tablebases hold no positions with castling rights.
    if board.castling_rights:
        return False
    return len(board.piece_map()) <= int(settings.get("tablebase.max_pieces"))


def probe(board: chess.Board, client: PoliteClient, settings: Settings):
    """The tablebase's `Evaluation` (White's view), or None when not asked, unknown or failed."""
    from chess_coach.engine.evaluate import Evaluation

    if not wanted(board, settings):
        return None
    try:
        data = client.get(TABLEBASE_URL, params={"fen": board.fen()}).json()
    except (HttpError, RateLimited, httpx.HTTPError, ValueError):
        # The engine answers instead.
        return None
    if not isinstance(data, dict):
        return None
    category = data.get("category")
    moves = data.get("moves") if isinstance(data.get("moves"), list) else []
    best = moves[0].get("uci") if moves and isinstance(moves[0], dict) else None
    best = best if isinstance(best, str) and best else None
    lines = [[best]] if best else []
    if category in ("win", "loss"):
        mover_wins = category == "win"
        white_wins = mover_wins == (board.turn == chess.WHITE)
        return Evaluation(mate=1 if white_wins else -1, best_move=best, lines=lines, source="tablebase")
    if category in _DRAWISH:
        return Evaluation(cp=0, best_move=best, lines=lines, source="tablebase")
    return None
