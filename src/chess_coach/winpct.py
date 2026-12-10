"""Win% and move quality (D-03, the Lichess formula).

Win% is from White's point of view, 0..100. A move's quality comes from the
mover's win% drop, compared with the `thresholds` settings.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chess_coach.settings import Settings

# Constants of the Lichess formula (D-03); these are the formula, not tunable limits.
_K = 0.00368208
_CP_CLAMP = 1000
_MATE_BASE = 21
_MATE_CAP = 10


def _formula(cp: float) -> float:
    return 50 + 50 * (2 / (1 + math.exp(-_K * cp)) - 1)


def win_pct(cp: int | None = None, mate: int | None = None, mated: str | None = None) -> float:
    """White's win% for a centipawn score or a mate score, both from White's view.

    `mate=n` is mate in n (positive: White mates). For mate 0 (the side to move
    is mated) pass `mated='white'` or `mated='black'`, since 0 has no sign.
    """
    if (cp is None) == (mate is None):
        raise ValueError("give exactly one of cp or mate")
    if mate is not None:
        if mate == 0:
            if mated == "white":
                sign = -1
            elif mated == "black":
                sign = 1
            else:
                raise ValueError("mate=0 needs mated='white' or mated='black'")
        else:
            sign = 1 if mate > 0 else -1
        return _formula(sign * (_MATE_BASE - min(_MATE_CAP, abs(mate))) * 100)
    return _formula(max(-_CP_CLAMP, min(_CP_CLAMP, cp)))


def mover_drop(before: float, after: float, color: str) -> float:
    """How much the mover's win% fell, from White's-view win% before and after; never negative."""
    if color == "white":
        drop = before - after
    elif color == "black":
        drop = after - before
    else:
        raise ValueError(f"color must be 'white' or 'black', got {color!r}")
    return max(0.0, drop)


def quality(drop: float, win_before: float, settings: "Settings") -> str | None:
    """`blunder`, `mistake`, `inaccuracy` or None for a drop of the mover's win%.

    `win_before` is the mover's own win% before the move; below
    `thresholds.lost_position_win_pct` the position was already lost and the
    move is not judged.
    """
    if win_before < settings.get("thresholds.lost_position_win_pct"):
        return None
    if drop >= settings.get("thresholds.blunder_pp"):
        return "blunder"
    if drop >= settings.get("thresholds.mistake_pp"):
        return "mistake"
    if drop >= settings.get("thresholds.inaccuracy_pp"):
        return "inaccuracy"
    return None
