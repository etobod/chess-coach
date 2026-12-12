"""The dashboard's figures over a window of days and a time class, read straight from the database.

Nothing here builds a game's facts (`facts.build_facts`): a long window of a heavy player
would cost two boards per ply.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta

from chess_coach.lenses import cost, dictionary, report
from chess_coach.settings import Settings

# The qualities the key numbers and the trend count as the player's errors.
ERRORS = ("mistake", "blunder")
# The lenses the trend draws a series for; `other` counts only in the total.
TREND_LENSES = ("tactics", "opening", "plans", "endgames")


@dataclass
class Weak:
    """One mistake category of the weakness profile."""
    category: str
    lens: str
    rating_points: float
    win_pct_lost_per_game: float
    games: int
    mistakes: int
    decided_games: int


@dataclass
class Weakness:
    entries: list[Weak] = field(default_factory=list)
    agreement: cost.PlanAgreement = field(default_factory=cost.PlanAgreement)


def weakness(conn: sqlite3.Connection, profile_id: int, settings: Settings,
             since: str | None, time_class: str | None) -> Weakness:
    """The `dashboard.top_categories` costliest categories of the window, sorted as the report sorts them
    (rating points, then win% lost), with the plan agreement of the same games. A category that cost
    nothing (no rating points, no win% lost) is left out."""
    costs = cost.category_costs(conn, profile_id, settings, since=since, time_class=time_class)
    costly = [found for found in costs.values() if found.rating_points > 0 or found.win_pct_lost > 0]
    ranked = sorted(costly, key=lambda found: (-found.rating_points, -found.win_pct_lost))
    entries = [
        Weak(category=found.category, lens=dictionary.CATEGORIES.get(found.category, "other"),
             rating_points=found.rating_points,
             win_pct_lost_per_game=found.win_pct_lost / found.games if found.games else 0.0,
             games=found.games, mistakes=found.mistakes, decided_games=found.decided_games)
        for found in ranked[:int(settings.get("dashboard.top_categories"))]
    ]
    return Weakness(entries, cost.plan_agreement(conn, profile_id, since=since, time_class=time_class))


@dataclass
class KeyNumber:
    """One key number of the window: its value, the count it is based on, and value minus the previous window's."""
    value: float | None
    base: int
    delta: float | None


@dataclass
class KeyNumbers:
    errors_per_game: KeyNumber
    seconds_per_move: KeyNumber
    luck: KeyNumber
    awareness: KeyNumber


def window(today: date, days: int) -> tuple[str, str]:
    """The ISO dates (first day, day after the last) of the `days` days ending with `today`."""
    return (today - timedelta(days=days - 1)).isoformat(), (today + timedelta(days=1)).isoformat()


@dataclass
class _Move:
    ply: int
    mine: bool
    quality: str | None
    seconds: float | None
    drop: float | None
    answer_drop: float | None
    category: str | None


def _games(conn: sqlite3.Connection, profile_id: int, start: str, end: str,
           time_class: str | None) -> dict[int, tuple[str, list[_Move]]]:
    """The analysed games played in [start, end) of the time class (None: every class): id → (played_at,
    its moves with the win% drop of the next move), from one query over `moves`."""
    sql = ("SELECT g.id, g.played_at, m.ply, m.color = g.color, m.quality, m.time_spent, m.win_drop, n.win_drop,"
           " (SELECT k.category FROM mistakes k WHERE k.game_id = m.game_id AND k.ply = m.ply ORDER BY k.id LIMIT 1)"
           " FROM games g LEFT JOIN moves m ON m.game_id = g.id"
           " LEFT JOIN moves n ON n.game_id = m.game_id AND n.ply = m.ply + 1"
           " WHERE g.profile_id = ? AND g.analyzed_at IS NOT NULL AND g.played_at >= ? AND g.played_at < ?")
    params: list = [profile_id, start, end]
    if time_class is not None:
        sql += " AND g.time_class = ?"
        params.append(time_class)
    games: dict[int, tuple[str, list[_Move]]] = {}
    for game_id, played_at, ply, mine, quality, seconds, drop, answer_drop, category in conn.execute(sql, params):
        moves = games.setdefault(game_id, (played_at, []))[1]
        if mine is not None:
            moves.append(_Move(ply, bool(mine), quality, seconds, drop, answer_drop, category))
    return games


def _error(move: _Move) -> bool:
    """A move of the player's of quality mistake or blunder."""
    return move.mine and move.quality in ERRORS


def _share(part: int, whole: int) -> float | None:
    return 100.0 * part / whole if whole else None


def _figures(games: list[list[_Move]], settings: Settings) -> dict[str, tuple[float | None, int]]:
    """(value, base) of the four key numbers over these games' moves."""
    errors = sum(1 for moves in games for move in moves if _error(move))
    times = [move.seconds for moves in games for move in moves if move.mine and move.seconds is not None]
    clocked = sum(1 for moves in games if any(move.mine and move.seconds is not None for move in moves))

    def judged(mine: bool) -> list[bool]:
        verdicts = [report.punished_drop(move.drop, move.answer_drop, settings)
                    for moves in games for move in moves if move.mine == mine and move.quality == "blunder"]
        return [verdict for verdict in verdicts if verdict is not None]

    luck, awareness = judged(True), judged(False)
    return {
        "errors_per_game": (errors / len(games) if games else None, len(games)),
        "seconds_per_move": (sum(times) / len(times) if times else None, clocked),
        "luck": (_share(sum(1 for verdict in luck if not verdict), len(luck)), len(luck)),
        "awareness": (_share(sum(1 for verdict in awareness if verdict), len(awareness)), len(awareness)),
    }


def key_numbers(conn: sqlite3.Connection, profile_id: int, settings: Settings,
                today: date, time_class: str | None) -> KeyNumbers:
    """The four key numbers over the `dashboard.window_days` days ending with `today`, each with its
    delta against the window of the same length before it."""
    days = int(settings.get("dashboard.window_days"))
    start, end = window(today, days)
    previous_start = (date.fromisoformat(start) - timedelta(days=days)).isoformat()
    now = _figures([moves for _, moves in _games(conn, profile_id, start, end, time_class).values()], settings)
    before = _figures([moves for _, moves in _games(conn, profile_id, previous_start, start, time_class).values()],
                      settings)
    numbers = {}
    for name, (value, base) in now.items():
        old = before[name][0]
        numbers[name] = KeyNumber(value, base, None if value is None or old is None else value - old)
    return KeyNumbers(**numbers)


@dataclass
class Bucket:
    """One week of the trend: its Monday, its analysed games, per lens the player's errors per game
    (None with no game), the errors of every lens per game, and the four key numbers of the week."""
    start: date
    games: int
    lenses: dict[str, float | None]
    total: float | None
    errors_per_game: float | None = None
    seconds_per_move: float | None = None
    luck: float | None = None
    awareness: float | None = None


def trend(conn: sqlite3.Connection, profile_id: int, settings: Settings,
          today: date, time_class: str | None) -> list[Bucket]:
    """`dashboard.trend_weeks` Monday-started weeks, oldest first, the week of `today` last."""
    monday = today - timedelta(days=today.weekday())
    weeks = int(settings.get("dashboard.trend_weeks"))
    starts = [monday - timedelta(weeks=weeks - 1 - k) for k in range(weeks)]
    first, end = starts[0].isoformat(), (monday + timedelta(weeks=1)).isoformat()
    plans = {(entry["game_id"], entry["ply"])
             for entry in cost.plan_reviews(conn, profile_id, since=first, time_class=time_class)
             if entry["category"] in dictionary.PLAN_CATEGORIES}
    by_week: dict[date, list[tuple[int, list[_Move]]]] = {start: [] for start in starts}
    for game_id, (played_at, moves) in _games(conn, profile_id, first, end, time_class).items():
        day = date.fromisoformat(played_at[:10])
        by_week[day - timedelta(days=day.weekday())].append((game_id, moves))
    buckets = []
    for start in starts:
        games = by_week[start]
        figures = _figures([moves for _, moves in games], settings)
        counts = dict.fromkeys(TREND_LENSES, 0)
        total = 0
        for game_id, moves in games:
            for move in filter(_error, moves):
                total += 1
                lens = dictionary.CATEGORIES.get(move.category or "", "other")
                if lens == "other" and (game_id, move.ply) in plans:
                    lens = "plans"
                if lens in counts:
                    counts[lens] += 1
        played = len(games)
        buckets.append(Bucket(
            start, played,
            {lens: count / played if played else None for lens, count in counts.items()},
            total / played if played else None,
            **{name: value for name, (value, _) in figures.items()}))
    return buckets
