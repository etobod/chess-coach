"""The mistake dictionary (v0): every category key with its lens.

The texts are `category.<key>` and `lens.<lens>` in the locale catalogues.
"""

from __future__ import annotations

# Category key -> lens, in the order the lenses are listed in the brainstorm.
CATEGORIES: dict[str, str] = {
    "hasty_move": "tactics",
    "missed_opponent_threat": "tactics",
    "missed_own_chance": "tactics",
    "bad_exchange": "plans",
    # The plan categories: only the coach review of a plan note gives them, never a lens rule (D-10).
    "aimless_plan": "plans",
    "ignoring_opponent_plan": "plans",
    "passive_king": "endgames",
    "wasted_win": "endgames",
    "bad_opening": "opening",
    "left_repertoire": "opening",
    "other_opening": "other",
    "other_middlegame": "other",
    "other_endgame": "other",
}

# The plan categories a note review can give (D-10).
PLAN_CATEGORIES = ("aimless_plan", "ignoring_opponent_plan")

# Categories about the whole game; one wins its ply over a move category, which it keeps.
GAME_LEVEL = ("wasted_win", "bad_opening")

# Move categories on one ply: the first in this order wins. Leaving the repertoire is the
# last: a move that also has a more specific cause keeps it (plan 022, answer 1 A of 018).
MOVE_PRIORITY = ("hasty_move", "missed_opponent_threat", "missed_own_chance", "bad_exchange", "passive_king",
                 "left_repertoire")

# A qualifying move of the player's no lens named gets the "other" category of its phase.
OTHER_BY_PHASE = {"opening": "other_opening", "middlegame": "other_middlegame", "endgame": "other_endgame"}

# Move qualities from the mildest; `lenses.min_quality` names one of them.
QUALITY_ORDER = ("inaccuracy", "mistake", "blunder")


def at_least(quality: str | None, minimum: str) -> bool:
    """Whether a move's quality is `minimum` or worse."""
    if quality not in QUALITY_ORDER:
        return False
    return QUALITY_ORDER.index(quality) >= QUALITY_ORDER.index(minimum)
