"""Endgames lens: passive king in endgame (move level) and wasted win (game level)."""

from __future__ import annotations

import chess

from chess_coach.lenses import dictionary
from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import GameFacts, PlyFacts, player_eval
from chess_coach.settings import Settings

LENS = "endgames"


def _king_square(ply: PlyFacts) -> int | None:
    color = chess.WHITE if ply.player_color == "white" else chess.BLACK
    return ply.board_before().king(color)


def _passive_king(facts: GameFacts, settings: Settings) -> list[Candidate]:
    minimum = settings.get("lenses.min_quality")
    needed = int(settings.get("lenses.passive_king_moves"))
    player = facts.player_plies()
    found = []
    for index, ply in enumerate(player):
        if ply.phase != "endgame" or not dictionary.at_least(ply.quality, minimum) or index < needed:
            continue
        square = _king_square(ply)
        if square is None or chess.Move.from_uci(ply.uci).from_square == square:
            continue
        before = player[index - needed:index]
        if all(earlier.phase == "endgame" and _king_square(earlier) == square for earlier in before):
            found.append(Candidate(ply=ply.ply, lens=LENS, category="passive_king",
                                   details={"king_square": chess.square_name(square), "still_moves": needed}))
    return found


def _reached(ply: PlyFacts, limit: float) -> bool:
    if ply.phase != "endgame":
        return False
    if ply.tablebase_after == "win":
        return True
    value = player_eval(ply)
    return value is not None and value >= limit


def winning_peak(facts: GameFacts, settings: Settings) -> PlyFacts | None:
    """The first endgame ply of either side after which the player is winning: at or above
    `thresholds.wasted_win_eval`, or a tablebase win; None when the game never gets there."""
    limit = float(settings.get("thresholds.wasted_win_eval"))
    return next((ply for ply in facts.plies if _reached(ply, limit)), None)


def thrown_ply(facts: GameFacts, peak: PlyFacts) -> PlyFacts | None:
    """The move that let a winning endgame go: the player's later endgame move with the largest win%
    drop, else (no drop) the player's last move."""
    later = [ply for ply in facts.player_plies() if ply.ply > peak.ply and ply.phase == "endgame"]
    worst = max(later, key=lambda ply: ply.win_drop or 0.0, default=None)
    if worst is None or not (worst.win_drop or 0.0) > 0:
        player = facts.player_plies()
        return player[-1] if player else None
    return worst


def _wasted_win(facts: GameFacts, settings: Settings) -> list[Candidate]:
    if facts.result == "win":
        return []
    peak = winning_peak(facts, settings)
    if peak is None:
        return []
    worst = thrown_ply(facts, peak)
    if worst is None:
        return []
    limit = float(settings.get("thresholds.wasted_win_eval"))
    return [Candidate(ply=worst.ply, lens=LENS, category="wasted_win",
                      details={"peak_ply": peak.ply, "wasted_win_eval": limit})]


def analyze(facts: GameFacts, settings: Settings) -> list[Candidate]:
    return _passive_king(facts, settings) + _wasted_win(facts, settings)
