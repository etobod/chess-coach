"""The weekly report's figures: one Monday-to-Sunday week of the profile's analysed games.

Read straight from the database, as the dashboard does: nothing here builds a game's facts or
opens the engine. Weeks start on Monday by the UTC date of `played_at`.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta

from chess_coach import drills
from chess_coach.lenses import cost, dictionary
from chess_coach.lenses.dashboard import ERRORS
from chess_coach.settings import TIME_CLASSES, Settings

# The lenses of "where the win% went", in the order the page lists them.
LENSES = ("tactics", "opening", "plans", "endgames", "other")
RESULTS = ("win", "draw", "loss")
# The page a priority's exercise opens, by its lens; plans and other open the explorer on their lens.
EXERCISE_PAGES = {"tactics": "/train", "endgames": "/endgames", "opening": "/openings"}
EXPLORER = "/mistakes"
# The before/after rows in page order, each with the way that is better: -1 lower, +1 higher.
DIRECTIONS = {"tactics_errors": -1, "thrown_per_10": -1, "eval_after_opening": 1, "seconds_per_move": 1}
# Float noise allowed at a verdict's limit, so a change of exactly the limit (0.3 − 0.4) counts as the same.
EPSILON = 1e-9


def monday(day: date) -> date:
    """The Monday of the week holding `day`."""
    return day - timedelta(days=day.weekday())


def last_completed(today: date) -> date:
    """The Monday of the last week that has ended by `today`."""
    return monday(today) - timedelta(days=7)


def _day(played_at: str | None) -> date | None:
    try:
        return date.fromisoformat((played_at or "")[:10])
    except ValueError:
        return None


def earliest(conn: sqlite3.Connection, profile_id: int) -> date | None:
    """The Monday of the profile's earliest analysed game; None without one."""
    row = conn.execute(
        "SELECT MIN(played_at) FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL AND played_at IS NOT NULL",
        (profile_id,),
    ).fetchone()
    day = _day(row[0]) if row else None
    return monday(day) if day else None


def read_week(value: str | None, today: date, first: date | None) -> date:
    """The Monday to show for `?week=`: the week holding the date, kept between the profile's earliest week
    (`first`) and the last completed week; the last completed week when the value is missing or malformed."""
    last = last_completed(today)
    try:
        chosen = monday(date.fromisoformat(value)) if isinstance(value, str) and value.isascii() else None
    except ValueError:
        chosen = None
    if chosen is None:
        return last
    if first is not None and chosen < first:
        chosen = first
    return min(chosen, last)


@dataclass
class Rating:
    """The rating change of the week's busiest time class: first and last `player_rating` by `played_at`."""
    time_class: str
    first: int
    last: int

    @property
    def change(self) -> int:
        return self.last - self.first


@dataclass
class LensPart:
    lens: str
    value: float
    share: float


@dataclass
class Lost:
    """The player's win% lost in the week's `mistakes` rows, per lens (lenses with 0 left out)."""
    parts: list[LensPart] = field(default_factory=list)
    total: float = 0.0


@dataclass
class Week:
    monday: date
    games: int
    by_class: dict[str, int]
    wins: int
    draws: int
    losses: int
    rating: Rating | None
    errors_per_game: float | None
    errors_average: float | None
    answers: int
    days: int
    lost: Lost


@dataclass
class _Game:
    id: int
    played_at: str
    result: str | None
    time_class: str | None
    rating: int | None


def _games(conn: sqlite3.Connection, profile_id: int, start: date, end: date) -> list[_Game]:
    """The profile's analysed games played in `[start, end)`, oldest first."""
    rows = conn.execute(
        "SELECT id, played_at, result, time_class, player_rating FROM games"
        " WHERE profile_id = ? AND analyzed_at IS NOT NULL AND played_at >= ? AND played_at < ?"
        " ORDER BY played_at, id",
        (profile_id, start.isoformat(), end.isoformat()),
    ).fetchall()
    return [_Game(*row) for row in rows]


def busiest_class(games: list[_Game]) -> str | None:
    """The time class with the most games; a tie goes to the class of the newest game."""
    counts: dict[str, int] = {}
    newest: dict[str, tuple[str, int]] = {}
    for game in games:
        if game.time_class is None:
            continue
        counts[game.time_class] = counts.get(game.time_class, 0) + 1
        newest[game.time_class] = max(newest.get(game.time_class, ("", 0)), (game.played_at or "", game.id))
    if not counts:
        return None
    return max(counts, key=lambda key: (counts[key], newest[key]))


def _rating(games: list[_Game]) -> Rating | None:
    chosen = busiest_class(games)
    rated = [game for game in games if game.time_class == chosen and game.rating is not None]
    if chosen is None or not rated:
        return None
    return Rating(chosen, rated[0].rating, rated[-1].rating)


def _errors(conn: sqlite3.Connection, ids: list[int]) -> int:
    """The player's moves of quality mistake or blunder in these games."""
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    qualities = ",".join("?" * len(ERRORS))
    return conn.execute(
        f"SELECT COUNT(*) FROM moves m JOIN games g ON g.id = m.game_id WHERE m.game_id IN ({marks})"
        f" AND m.color = g.color AND m.quality IN ({qualities})",
        (*ids, *ERRORS),
    ).fetchone()[0]


def errors_per_game(conn: sqlite3.Connection, profile_id: int, start: date, end: date) -> float | None:
    """The player's errors per analysed game played in `[start, end)`; None without games."""
    ids = [game.id for game in _games(conn, profile_id, start, end)]
    return _errors(conn, ids) / len(ids) if ids else None


def lost(conn: sqlite3.Connection, ids: list[int]) -> Lost:
    """Per lens, the sum of the player's `win_drop` on these games' `mistakes` rows, with its share of the total."""
    sums = dict.fromkeys(LENSES, 0.0)
    if ids:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(
            "SELECT k.lens, k.category, m.win_drop FROM mistakes k"
            " JOIN moves m ON m.game_id = k.game_id AND m.ply = k.ply"
            f" WHERE k.game_id IN ({marks})",
            ids,
        ).fetchall()
        for lens, category, drop in rows:
            key = dictionary.CATEGORIES.get(category or "", lens)
            sums[key if key in sums else "other"] += drop or 0.0
    total = sum(sums.values())
    parts = [LensPart(lens, value, 100.0 * value / total) for lens, value in sums.items() if value > 0]
    return Lost(parts, total)


def week(conn: sqlite3.Connection, profile_id: int, settings: Settings, start: date) -> Week:
    """The figures of the week starting on Monday `start`."""
    end = start + timedelta(days=7)
    games = _games(conn, profile_id, start, end)
    ids = [game.id for game in games]
    counts: dict[str, int] = {}
    for game in games:
        key = game.time_class or ""
        counts[key] = counts.get(key, 0) + 1
    by_class = {key: counts[key] for key in TIME_CLASSES if key in counts}
    by_class.update({key: value for key, value in counts.items() if key not in by_class and key})
    weeks = int(settings.get("report.average_weeks"))
    answers, days = drills.answers(conn, profile_id, start, end)
    return Week(
        monday=start,
        games=len(games),
        by_class=by_class,
        wins=sum(game.result == "win" for game in games),
        draws=sum(game.result == "draw" for game in games),
        losses=sum(game.result == "loss" for game in games),
        rating=_rating(games),
        errors_per_game=_errors(conn, ids) / len(ids) if ids else None,
        errors_average=errors_per_game(conn, profile_id, start - timedelta(days=7 * weeks), start),
        answers=answers,
        days=days,
        lost=lost(conn, ids),
    )


@dataclass
class Priority:
    """One of next week's priorities: a costly category of the week and its exercise."""
    category: str
    lens: str
    mistakes: int
    games: int
    rating_points: float
    win_pct_lost: float
    week_games: int
    exercise: str
    href: str
    due: int | None = None
    minutes: int | None = None


def exercise_href(lens: str) -> str:
    return EXERCISE_PAGES.get(lens, f"{EXPLORER}?lens={lens}")


def priorities(conn: sqlite3.Connection, profile_id: int, settings: Settings, start: date,
               today: date) -> list[Priority]:
    """The week's `report.priorities` costliest categories, by rating points then win% lost; a category that
    cost neither is left out. A tactics priority carries the drills due on `today` and the minutes they take."""
    since, until = start.isoformat(), (start + timedelta(days=7)).isoformat()
    costs = cost.category_costs(conn, profile_id, settings, since=since, until=until)
    costly = [found for found in costs.values() if found.rating_points > 0 or found.win_pct_lost > 0]
    ranked = sorted(costly, key=lambda found: (-found.rating_points, -found.win_pct_lost))
    week_games = len(cost.analysed_games(conn, profile_id, since=since, until=until))
    found = []
    for entry in ranked[:int(settings.get("report.priorities"))]:
        lens = dictionary.CATEGORIES.get(entry.category, "other")
        priority = Priority(entry.category, lens, entry.mistakes, entry.games, entry.rating_points,
                            entry.win_pct_lost, week_games, lens, exercise_href(lens))
        if lens == "tactics":
            boxes = settings.get("training.boxes")
            priority.due = drills.counts(conn, profile_id, today, len(boxes))["due"]
            priority.minutes = math.ceil(priority.due * int(settings.get("training.seconds_per_position")) / 60)
        found.append(priority)
    return found


@dataclass
class Row:
    """One before/after metric. Values are None when either window has no data for it (no verdict then)."""
    key: str
    direction: int
    before: float | None
    after: float | None
    before_games: int
    after_games: int
    verdict: str | None = None
    change: float | None = None
    change_pct: float | None = None
    time_class: str | None = None


@dataclass
class BeforeAfter:
    start: date
    weeks: int
    before_start: date
    before_end: date
    after_start: date
    after_end: date
    before_games: int
    after_games: int
    rows: list[Row]


def _tactics_errors(conn: sqlite3.Connection, ids: list[int]) -> tuple[float | None, int]:
    """The player's errors whose first category is of the tactics lens, per game."""
    if not ids:
        return None, 0
    marks = ",".join("?" * len(ids))
    qualities = ",".join("?" * len(ERRORS))
    rows = conn.execute(
        "SELECT (SELECT k.category FROM mistakes k WHERE k.game_id = m.game_id AND k.ply = m.ply"
        " ORDER BY k.id LIMIT 1) FROM moves m JOIN games g ON g.id = m.game_id"
        f" WHERE m.game_id IN ({marks}) AND m.color = g.color AND m.quality IN ({qualities})",
        (*ids, *ERRORS),
    ).fetchall()
    errors = sum(1 for (category,) in rows if dictionary.CATEGORIES.get(category or "") == "tactics")
    return errors / len(ids), len(ids)


def _thrown_per_10(conn: sqlite3.Connection, ids: list[int]) -> tuple[float | None, int]:
    """Games with a `wasted_win` row per 10 games."""
    if not ids:
        return None, 0
    marks = ",".join("?" * len(ids))
    thrown = conn.execute(
        f"SELECT COUNT(DISTINCT game_id) FROM mistakes WHERE category = 'wasted_win' AND game_id IN ({marks})",
        ids,
    ).fetchone()[0]
    return 10.0 * thrown / len(ids), len(ids)


def _eval_after_opening(conn: sqlite3.Connection, ids: list[int], settings: Settings) -> tuple[float | None, int]:
    """The mean of the player's eval in pawns after ply `2·thresholds.opening_move_number`; mates and
    missing evals left out, as the report's openings table takes it."""
    if not ids:
        return None, 0
    ply = 2 * int(settings.get("thresholds.opening_move_number"))
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT g.color, m.eval_after_cp FROM moves m JOIN games g ON g.id = m.game_id"
        f" WHERE m.game_id IN ({marks}) AND m.ply = ? AND m.eval_after_mate IS NULL AND m.eval_after_cp IS NOT NULL",
        (*ids, ply),
    ).fetchall()
    values = [(1 if color == "white" else -1) * cp / 100 for color, cp in rows]
    return (sum(values) / len(values) if values else None), len(values)


def _seconds_per_move(conn: sqlite3.Connection, games: list[_Game], time_class: str | None) -> tuple[float | None, int]:
    """The player's mean seconds per move in the games of `time_class`, and the games with clock times."""
    ids = [game.id for game in games if game.time_class == time_class]
    if not ids or time_class is None:
        return None, 0
    marks = ",".join("?" * len(ids))
    row = conn.execute(
        "SELECT AVG(m.time_spent), COUNT(DISTINCT m.game_id) FROM moves m JOIN games g ON g.id = m.game_id"
        f" WHERE m.game_id IN ({marks}) AND m.color = g.color AND m.time_spent IS NOT NULL",
        ids,
    ).fetchone()
    return row[0], row[1]


def _verdict(row: Row, settings: Settings) -> None:
    """Fill the row's change and verdict; a row missing a value in either window gets none."""
    if row.before is None or row.after is None:
        row.before = row.after = None
        return
    change = row.after - row.before
    row.change = change
    if row.key == "eval_after_opening":
        same = abs(change) <= float(settings.get("report.same_eval_pawns")) + EPSILON
    elif row.before == 0:
        same = change == 0
    else:
        row.change_pct = 100.0 * change / abs(row.before)
        same = abs(row.change_pct) <= float(settings.get("report.same_pct")) + EPSILON
    if same:
        row.verdict = "same"
    else:
        row.verdict = "better" if change * row.direction > 0 else "worse"


def before_after(conn: sqlite3.Connection, profile_id: int, settings: Settings, start: date) -> BeforeAfter | None:
    """The four metrics of the `report.compare_weeks` weeks before the training start against the same number
    of weeks ending with the week of Monday `start` (cut at the training start). None without a training
    start, when the week ends on or before it, or when a window has no analysed game."""
    begun = drills.training_start(conn, profile_id)
    end = start + timedelta(days=7)
    if begun is None or end <= begun:
        return None
    weeks = int(settings.get("report.compare_weeks"))
    before_start, after_start = begun - timedelta(days=7 * weeks), max(begun, end - timedelta(days=7 * weeks))
    before = _games(conn, profile_id, before_start, begun)
    after = _games(conn, profile_id, after_start, end)
    if not before or not after:
        return None
    before_ids, after_ids = [game.id for game in before], [game.id for game in after]
    time_class = busiest_class(before + after)
    measured = {
        "tactics_errors": (_tactics_errors(conn, before_ids), _tactics_errors(conn, after_ids)),
        "thrown_per_10": (_thrown_per_10(conn, before_ids), _thrown_per_10(conn, after_ids)),
        "eval_after_opening": (_eval_after_opening(conn, before_ids, settings),
                               _eval_after_opening(conn, after_ids, settings)),
        "seconds_per_move": (_seconds_per_move(conn, before, time_class), _seconds_per_move(conn, after, time_class)),
    }
    rows = []
    for key, direction in DIRECTIONS.items():
        (old, old_games), (new, new_games) = measured[key]
        row = Row(key, direction, old, new, old_games, new_games,
                  time_class=time_class if key == "seconds_per_move" else None)
        _verdict(row, settings)
        rows.append(row)
    return BeforeAfter(begun, weeks, before_start, begun, after_start, end, len(before), len(after), rows)
