"""Opening lens: bad position after opening (game level)."""

from __future__ import annotations

from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import GameFacts, player_eval
from chess_coach.settings import Settings

LENS = "opening"


def analyze(facts: GameFacts, settings: Settings) -> list[Candidate]:
    last_move = int(settings.get("thresholds.opening_move_number"))
    end = facts.by_ply().get(2 * last_move)
    if end is None:
        return []
    value = player_eval(end)
    limit = float(settings.get("thresholds.bad_opening_eval"))
    if value is None or value > limit:
        return []
    opening = [ply for ply in facts.player_plies() if ply.move_number <= last_move]
    if not opening:
        return []
    worst = max(opening, key=lambda ply: ply.win_drop or 0.0)
    # A mate is not a number JSON can hold: store it as None.
    shown = value if abs(value) != float("inf") else None
    return [Candidate(ply=worst.ply, lens=LENS, category="bad_opening",
                      details={"eval_after_opening": shown, "opening_move_number": last_move})]
