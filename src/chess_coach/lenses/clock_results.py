"""The dashboard's clock and results figures over a window and a time class, read straight from the database.

As in `dashboard`, nothing here builds a game's facts (`facts.build_facts`). The clock figures use the
report's rules (`report.pressure_figures`, `report.move_time_figures`), so the two cannot drift.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from chess_coach.lenses import cost, dictionary, report
from chess_coach.settings import Settings

# The qualities counted as the player's errors, as on the dashboard's key numbers.
ERRORS = ("mistake", "blunder")
RESULT_SCORES = {"win": 1.0, "draw": 0.5}
# How a lost game ended, in display order; any other stored `termination` counts as `other`.
ENDINGS = ("checkmated", "resigned", "timeout", "abandoned", "other")


@dataclass
class _Game:
    game_id: int
    played_at: str | None
    result: str | None
    time_control: str | None
    termination: str | None
    # The player's moves in ply order: (clock_after, time_spent, quality).
    moves: list[tuple[float | None, float | None, str | None]] = field(default_factory=list)


def _window_games(conn: sqlite3.Connection, profile_id: int, since: str | None, until: str | None,
                  time_class: str | None) -> list[_Game]:
    """The profile's analysed games played in [since, until) of the time class (None: no bound, every class),
    newest first, each with the player's moves, from one query."""
    sql = ("SELECT g.id, g.played_at, g.result, g.time_control, g.termination, m.ply, m.clock_after, m.time_spent,"
           " m.quality FROM games g"
           " LEFT JOIN moves m ON m.game_id = g.id AND m.color = COALESCE(g.color, 'white')"
           " WHERE g.profile_id = ? AND g.analyzed_at IS NOT NULL")
    params: list = [profile_id]
    if since is not None:
        sql += " AND g.played_at >= ?"
        params.append(since)
    if until is not None:
        sql += " AND g.played_at < ?"
        params.append(until)
    if time_class is not None:
        sql += " AND g.time_class = ?"
        params.append(time_class)
    sql += " ORDER BY g.played_at DESC, g.id DESC, m.ply"
    games: dict[int, _Game] = {}
    for game_id, played_at, result, time_control, termination, ply, clock_after, seconds, quality in conn.execute(
            sql, params):
        game = games.get(game_id)
        if game is None:
            game = games[game_id] = _Game(game_id, played_at, result, time_control, termination)
        if ply is not None:
            game.moves.append((clock_after, seconds, quality))
    return list(games.values())


def clock(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str | None, until: str | None,
          time_class: str | None) -> dict:
    """The blunder rates under time pressure and when calm, the blunder rates of fast and slower moves, the
    spread of time per move (each a `report.Stat`) and `no_clock_games`, the games without a clock for the
    time-pressure split (no parsable time control or no clock)."""
    games = _window_games(conn, profile_id, since, until, time_class)
    pressure = report.pressure_figures(
        [(game.time_control, [(clock_after, quality) for clock_after, _, quality in game.moves]) for game in games],
        settings)
    moves = report.move_time_figures(
        [(seconds, quality) for game in games for _, seconds, quality in game.moves if seconds is not None], settings)
    return {
        "pressure_rate": pressure["pressure_rate"],
        "calm_rate": pressure["calm_rate"],
        "fast_blunder_rate": moves["fast_blunder_rate"],
        "slow_blunder_rate": moves["slow_blunder_rate"],
        "time_deviation": moves["time_deviation"],
        "no_clock_games": pressure["no_clock_games"],
    }


def _moment(played_at: str | None) -> datetime | None:
    """`played_at` (ISO UTC text) as an aware datetime; None when missing or unreadable."""
    if not played_at:
        return None
    text = played_at[:-1] + "+00:00" if played_at.endswith("Z") else played_at
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _after_loss_ids(conn: sqlite3.Connection, profile_id: int, until: str | None, time_class: str | None,
                    gap: timedelta) -> set[int]:
    """The ids of the profile's games (of the time class; None: any) whose previous game by `played_at`
    then id, analysed or not, was lost at most `gap` before them. A game without a readable `played_at`
    neither follows a loss nor marks one."""
    sql = "SELECT id, played_at, result FROM games WHERE profile_id = ? AND played_at IS NOT NULL"
    params: list = [profile_id]
    if until is not None:
        sql += " AND played_at < ?"
        params.append(until)
    if time_class is not None:
        sql += " AND time_class = ?"
        params.append(time_class)
    sql += " ORDER BY played_at, id"
    found: set[int] = set()
    previous: tuple[datetime, str | None] | None = None
    for game_id, played_at, result in conn.execute(sql, params):
        moment = _moment(played_at)
        if moment is None:
            continue
        if previous is not None and previous[1] == "loss" and moment - previous[0] <= gap:
            found.add(game_id)
        previous = (moment, result)
    return found


def _group(games: list[_Game]) -> dict:
    count = len(games)
    points = sum(RESULT_SCORES.get(game.result or "", 0.0) for game in games)
    errors = sum(1 for game in games for _, _, quality in game.moves if quality in ERRORS)
    return {
        "games": count,
        "score": report.Stat(100 * points / count if count else None, count),
        "errors_per_game": report.Stat(errors / count if count else None, count),
    }


def tilt(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str | None, until: str | None,
         time_class: str | None) -> dict:
    """The score and the errors per game of the window's analysed games that follow a loss within
    `dashboard.tilt_gap_minutes` minutes (`after_loss`) and of the others (`other`)."""
    gap = timedelta(minutes=int(settings.get("dashboard.tilt_gap_minutes")))
    games = _window_games(conn, profile_id, since, until, time_class)
    marked = _after_loss_ids(conn, profile_id, until, time_class, gap)
    return {
        "after_loss": _group([game for game in games if game.game_id in marked]),
        "other": _group([game for game in games if game.game_id not in marked]),
    }


def losses(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str | None, until: str | None,
           time_class: str | None) -> dict:
    """The window's lost analysed games (`games`) grouped by cause (`causes`: the lens of the decisive
    mistake's category, else `timeout` when lost on time, else `outplayed`; highest first) and by how they
    ended (`endings`, in `ENDINGS` order). Rows with no game are left out."""
    lost = [game for game in _window_games(conn, profile_id, since, until, time_class) if game.result == "loss"]
    decisive = cost.decisive_categories(conn, profile_id, settings, since=since, time_class=time_class, until=until)
    causes: dict[str, int] = {}
    endings = dict.fromkeys(ENDINGS, 0)
    for game in lost:
        lens = dictionary.CATEGORIES.get(decisive.get(game.game_id) or "")
        if lens is None:
            lens = "timeout" if game.termination == "timeout" else "outplayed"
        causes[lens] = causes.get(lens, 0) + 1
        endings[game.termination if game.termination in ENDINGS else "other"] += 1
    count = len(lost)
    return {
        "games": count,
        "causes": [{"key": key, "games": number, "share": 100 * number / count}
                   for key, number in sorted(causes.items(), key=lambda item: (-item[1], item[0]))],
        "endings": [{"key": key, "games": number} for key, number in endings.items() if number],
    }
