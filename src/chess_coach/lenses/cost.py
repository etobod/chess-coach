"""What each mistake category cost the player: win% lost and rating points lost.

The rating points come from the games a category decided: a game's decisive
mistake is the player's mistake with the largest win% drop; the player's win% before
it puts the game in a band (win, draw, loss). When the band's score is higher than
the result, the difference times `lenses.cost_k` is counted for the decisive
mistake's category.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from chess_coach.settings import Settings

SCORES = {"win": 1.0, "draw": 0.5, "loss": 0.0}


@dataclass
class CategoryCost:
    category: str
    mistakes: int = 0
    win_pct_lost: float = 0.0
    rating_points: float = 0.0
    decided_games: int = 0
    game_ids: set[int] = field(default_factory=set)

    @property
    def games(self) -> int:
        return len(self.game_ids)


def band_score(win_before: float, settings: Settings) -> float:
    """The score the position before the move was worth: 1, 0.5 or 0."""
    if win_before >= float(settings.get("lenses.band_win_pct")):
        return 1.0
    if win_before < float(settings.get("lenses.band_loss_pct")):
        return 0.0
    return 0.5


def analysed_games(conn: sqlite3.Connection, profile_id: int, last: int | None = None) -> list[tuple[int, str]]:
    """(id, result) of the profile's analysed games, newest first; the newest `last` when given."""
    sql = ("SELECT id, result FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL"
           " ORDER BY played_at DESC, id DESC")
    params: tuple = (profile_id,)
    if last is not None:
        sql += " LIMIT ?"
        params = (profile_id, last)
    return [(row[0], row[1]) for row in conn.execute(sql, params).fetchall()]


def category_costs(conn: sqlite3.Connection, profile_id: int, settings: Settings,
                   last: int | None = None) -> dict[str, CategoryCost]:
    k = float(settings.get("lenses.cost_k"))
    costs: dict[str, CategoryCost] = {}
    for game_id, result in analysed_games(conn, profile_id, last):
        rows = conn.execute(
            "SELECT mistakes.category, moves.win_before, moves.win_drop FROM mistakes"
            " LEFT JOIN moves ON moves.game_id = mistakes.game_id AND moves.ply = mistakes.ply"
            " WHERE mistakes.game_id = ? ORDER BY mistakes.ply",
            (game_id,),
        ).fetchall()
        for category, _, drop in rows:
            cost = costs.setdefault(category, CategoryCost(category))
            cost.mistakes += 1
            cost.win_pct_lost += drop or 0.0
            cost.game_ids.add(game_id)
        judged = [row for row in rows if row[1] is not None and row[2] is not None]
        if not judged or result not in SCORES:
            continue
        category, win_before, _ = max(judged, key=lambda row: row[2])
        lost = band_score(win_before, settings) - SCORES[result]
        if lost > 0:
            costs[category].rating_points += k * lost
            costs[category].decided_games += 1
    return costs
