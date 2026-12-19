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

from chess_coach.ai.review import reviews_text
from chess_coach.lenses import dictionary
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


def analysed_games(conn: sqlite3.Connection, profile_id: int, last: int | None = None,
                   since: str | None = None, time_class: str | None = None,
                   until: str | None = None) -> list[tuple[int, str]]:
    """(id, result) of the profile's analysed games, newest first: those played on or after `since` and before
    `until` (ISO dates) and of `time_class` when given (None: every date, every class); the newest `last` of
    them when given."""
    sql = "SELECT id, result FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL"
    params: list = [profile_id]
    if since is not None:
        sql += " AND played_at >= ?"
        params.append(since)
    if until is not None:
        sql += " AND played_at < ?"
        params.append(until)
    if time_class is not None:
        sql += " AND time_class = ?"
        params.append(time_class)
    sql += " ORDER BY played_at DESC, id DESC"
    if last is not None:
        sql += " LIMIT ?"
        params.append(last)
    return [(row[0], row[1]) for row in conn.execute(sql, params).fetchall()]


def plan_reviews(conn: sqlite3.Connection, profile_id: int, last: int | None = None,
                 since: str | None = None, time_class: str | None = None,
                 until: str | None = None) -> list[dict]:
    """The review that counts for each existing note of the profile's analysed games (the `last` window):
    the latest `ok` review of the note's current text, ties to the higher id. Each entry is
    `{game_id, ply, category, agrees}`; notes without such a review are left out. Category `none` and
    NULL stay in; callers filter them."""
    reviews = []
    for game_id, _ in analysed_games(conn, profile_id, last, since, time_class, until):
        reviews += current_reviews(conn, game_id)
    return reviews


def current_reviews(conn: sqlite3.Connection, game_id: int) -> list[dict]:
    """The review that counts for each existing note of one game, by ply: the latest `ok` review of the note's
    current text (`ai.review.reviews_text`), ties to the higher id (see `plan_reviews`)."""
    notes = conn.execute("SELECT ply, text, updated_at FROM notes WHERE game_id = ? ORDER BY ply",
                         (game_id,)).fetchall()
    reviews: dict[int, list[tuple]] = {}
    for row in conn.execute(
        "SELECT id, ply, category, agrees, note_hash, created_at FROM note_reviews"
        " WHERE game_id = ? AND status = 'ok' ORDER BY created_at DESC, id DESC",
        (game_id,),
    ).fetchall():
        reviews.setdefault(row[1], []).append(row)
    found = []
    for ply, text, updated_at in notes:
        for _id, _ply, category, agrees, review_hash, created_at in reviews.get(ply, []):
            if reviews_text(review_hash, created_at, text, updated_at):
                found.append({"game_id": game_id, "ply": ply, "category": category, "agrees": agrees})
                break
    return found


@dataclass
class PlanAgreement:
    """The current plan reviews with a known category (sound plans included), counted."""
    reviews: list[dict] = field(default_factory=list)
    by_category: dict[str, int] = field(default_factory=dict)
    judged: int = 0
    agreeing: int = 0
    game_ids: set[int] = field(default_factory=set)

    @property
    def games(self) -> int:
        return len(self.game_ids)


def plan_agreement(conn: sqlite3.Connection, profile_id: int, last: int | None = None,
                   since: str | None = None, time_class: str | None = None,
                   until: str | None = None) -> PlanAgreement:
    """How often each plan category came up and how often the player's plan agrees with the engine."""
    known = dictionary.PLAN_CATEGORIES + ("none",)
    reviews = [entry for entry in plan_reviews(conn, profile_id, last, since, time_class, until) if entry["category"] in known]
    judged = [entry for entry in reviews if entry["agrees"] is not None]
    return PlanAgreement(
        reviews=reviews,
        by_category={key: sum(entry["category"] == key for entry in reviews) for key in known},
        judged=len(judged),
        agreeing=sum(entry["agrees"] == 1 for entry in judged),
        game_ids={entry["game_id"] for entry in reviews},
    )


def _game_mistakes(conn: sqlite3.Connection, profile_id: int, last: int | None, since: str | None,
                   time_class: str | None, until: str | None):
    """Yield `(game_id, result, rows)` for each analysed game of the window. `rows` are the game's mistake
    occurrences `(ply, category, win_before, win_drop)`: the mistakes rows in ply order, then each current
    plan review with a plan category. A review on a ply with a mistakes row, or on a ply without a
    move, carries `None` for both numbers, so it counts as an occurrence but neither adds a drop nor competes
    for the decisive mistake (question 033, A)."""
    plans: dict[int, list[dict]] = {}
    for entry in plan_reviews(conn, profile_id, last, since, time_class, until):
        if entry["category"] in dictionary.PLAN_CATEGORIES:
            plans.setdefault(entry["game_id"], []).append(entry)
    for game_id, result in analysed_games(conn, profile_id, last, since, time_class, until):
        rows = conn.execute(
            "SELECT mistakes.ply, mistakes.category, moves.win_before, moves.win_drop FROM mistakes"
            " LEFT JOIN moves ON moves.game_id = mistakes.game_id AND moves.ply = mistakes.ply"
            " WHERE mistakes.game_id = ? ORDER BY mistakes.ply",
            (game_id,),
        ).fetchall()
        rule_plies = {row[0] for row in rows}
        for entry in plans.get(game_id, []):
            move = None
            if entry["ply"] not in rule_plies:
                move = conn.execute("SELECT win_before, win_drop FROM moves WHERE game_id = ? AND ply = ?",
                                    (game_id, entry["ply"])).fetchone()
            win_before, drop = move if move is not None else (None, None)
            rows.append((entry["ply"], entry["category"], win_before, drop))
        yield game_id, result, rows


def _decisive(rows: list, result: str, settings: Settings) -> tuple[str, float] | None:
    """The category of the game's decisive mistake and the score it lost, or None when no judged mistake
    lost the game a band."""
    judged = [row for row in sorted(rows, key=lambda row: row[0]) if row[2] is not None and row[3] is not None]
    if not judged or result not in SCORES:
        return None
    _, category, win_before, _ = max(judged, key=lambda row: row[3])
    lost = band_score(win_before, settings) - SCORES[result]
    return (category, lost) if lost > 0 else None


def decisive_categories(conn: sqlite3.Connection, profile_id: int, settings: Settings,
                        since: str | None = None, time_class: str | None = None,
                        until: str | None = None) -> dict[int, str]:
    """`{game_id: category}` for the window's games a category decided (those `category_costs` counts in
    `decided_games`)."""
    decided = {}
    for game_id, result, rows in _game_mistakes(conn, profile_id, None, since, time_class, until):
        decisive = _decisive(rows, result, settings)
        if decisive is not None:
            decided[game_id] = decisive[0]
    return decided


def category_costs(conn: sqlite3.Connection, profile_id: int, settings: Settings,
                   last: int | None = None, since: str | None = None,
                   time_class: str | None = None, until: str | None = None) -> dict[str, CategoryCost]:
    """The cost of each category over the window. A current plan review with a plan category counts as an
    occurrence of it; on a ply with no mistakes row its move's drop is the category's and competes for the
    game's decisive mistake, while on a ply with a mistakes row that row keeps the drop (question 033, A)."""
    k = float(settings.get("lenses.cost_k"))
    costs: dict[str, CategoryCost] = {}
    for game_id, result, rows in _game_mistakes(conn, profile_id, last, since, time_class, until):
        for _, category, _, drop in rows:
            cost = costs.setdefault(category, CategoryCost(category))
            cost.mistakes += 1
            cost.win_pct_lost += drop or 0.0
            cost.game_ids.add(game_id)
        decisive = _decisive(rows, result, settings)
        if decisive is not None:
            category, lost = decisive
            costs[category].rating_points += k * lost
            costs[category].decided_games += 1
    return costs
