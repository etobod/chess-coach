"""The key moments of a game: the player's own moves worth a plan note (B-31).

First the largest win% drops of at least `notes.min_swing_pct`, then, while there is
room, the player's first move of the middlegame and of the endgame. Computed on read,
so a settings change needs no job.
"""

from __future__ import annotations

from typing import Any

from chess_coach.lenses.facts import GameFacts
from chess_coach.settings import Settings

TRANSITIONS = ("middlegame", "endgame")


def key_moments(facts: GameFacts, settings: Settings) -> list[dict[str, Any]]:
    """The key moments, each `{ply, kind, win_drop}`, sorted by ply."""
    slots = int(settings.get("notes.key_moments"))
    if slots <= 0:
        return []
    threshold = float(settings.get("notes.min_swing_pct"))
    own = facts.player_plies()
    swings = sorted((ply for ply in own if ply.win_drop is not None and ply.win_drop >= threshold),
                    key=lambda ply: (-ply.win_drop, ply.ply))[:slots]
    moments = {ply.ply: {"ply": ply.ply, "kind": ply.quality or "swing", "win_drop": ply.win_drop}
               for ply in swings}
    for phase in TRANSITIONS:
        if len(moments) >= slots:
            break
        first = next((ply for ply in own if ply.phase == phase), None)
        if first is not None and first.ply not in moments:
            moments[first.ply] = {"ply": first.ply, "kind": phase, "win_drop": first.win_drop}
    return [moments[ply] for ply in sorted(moments)]
