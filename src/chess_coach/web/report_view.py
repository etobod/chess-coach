"""The Weekly report page's context: one Monday-to-Sunday week of `lenses.weekly` in the words of the page."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

from chess_coach.lenses import weekly
from chess_coach.settings import Settings
from chess_coach.web import dashboard_view
from chess_coach.web.settings_view import Translate

MINUS = dashboard_view.MINUS
DASH = dashboard_view.DASH
# The colour token of a lens; `other` has none and stays neutral.
LENS_TOKENS = dashboard_view.LENS_TOKENS
# The colour meaning of a verdict.
VERDICT_MEANINGS = {"better": "good", "worse": "bad", "same": "muted"}


def _day(day: date, t: Translate, year: bool = False) -> str:
    key = "weekly.date.year" if year else "weekly.date"
    return t(key, day=day.day, month=t(f"weekly.month.{day.month}"), year=day.year)


def _range(start: date, t: Translate) -> str:
    end = start + timedelta(days=6)
    return t("weekly.range", start=_day(start, t, year=start.year != end.year), end=_day(end, t, year=True))


def _pawns(value: float) -> str:
    """Two decimals, signed, with a real minus."""
    text = f"{abs(value):.2f}"
    if value < 0 and text.strip("0."):
        return f"{MINUS}{text}"
    return f"+{text}" if text.strip("0.") else text


def _class_label(value: str, t: Translate) -> str:
    return t(f"choice.import.time_classes.{value}")


def _your_week(found: weekly.Week, t: Translate) -> dict[str, Any]:
    rating = None
    if found.rating is not None:
        change = found.rating.change
        rating = {
            "change": (f"+{change}" if change > 0 else f"{MINUS}{-change}") if change else "0",
            "meaning": "good" if change > 0 else ("bad" if change < 0 else "muted"),
            "time_class": _class_label(found.rating.time_class, t),
            "first": found.rating.first,
            "last": found.rating.last,
        }
    return {
        "games": found.games,
        "classes": [{"label": _class_label(key, t), "count": count} for key, count in found.by_class.items()],
        "wins": found.wins,
        "draws": found.draws,
        "losses": found.losses,
        "rating": rating,
        "errors": dashboard_view._number(found.errors_per_game) if found.errors_per_game is not None else DASH,
        "errors_average": (dashboard_view._number(found.errors_average)
                           if found.errors_average is not None else None),
        "answers": found.answers,
        "days": found.days,
    }


def _lost(found: weekly.Lost, games: int, t: Translate) -> dict[str, Any]:
    return {
        "parts": [{"lens": part.lens, "token": LENS_TOKENS.get(part.lens), "label": t(f"lens.{part.lens}"),
                   "share": round(part.share)} for part in found.parts],
        "total": dashboard_view._number(-found.total) if found.total else "0",
        "games": games,
    }


def _priorities(found: list[weekly.Priority], t: Translate) -> list[dict[str, Any]]:
    return [{
        "n": rank,
        "category": entry.category,
        "lens": entry.lens,
        "token": LENS_TOKENS.get(entry.lens),
        "mistakes": entry.mistakes,
        "games": entry.games,
        "rating_points": dashboard_view._number(entry.rating_points),
        # A cost that rounds to 0 rating points is left out of the "why".
        "has_points": bool(dashboard_view._number(entry.rating_points).strip("0.")),
        "win_pct": dashboard_view._number(entry.win_pct_lost),
        "week_games": entry.week_games,
        "exercise": entry.exercise,
        "href": entry.href,
        "due": entry.due,
        "minutes": entry.minutes,
    } for rank, entry in enumerate(found, start=1)]


def _value(key: str, value: float, t: Translate) -> str:
    if key == "eval_after_opening":
        return _pawns(value)
    if key == "seconds_per_move":
        return t("dashboard.unit.seconds", value=dashboard_view._number(value))
    return dashboard_view._number(value)


def _change(row: weekly.Row, t: Translate) -> str:
    """The signed change: pawns for the eval, else % of the before value (the plain change when it was 0)."""
    if row.key == "eval_after_opening":
        return _pawns(row.change)
    if row.change_pct is None:
        return dashboard_view._signed(row.change)
    return t("dashboard.unit.percent", value=dashboard_view._signed(row.change_pct))


def _rows(found: weekly.BeforeAfter, settings: Settings, t: Translate) -> list[dict[str, Any]]:
    rows = []
    for row in found.rows:
        entry: dict[str, Any] = {"key": row.key, "has_data": row.verdict is not None,
                                 "time_class": _class_label(row.time_class, t) if row.time_class else None,
                                 "move": int(settings.get("thresholds.opening_move_number"))}
        if row.verdict is not None:
            top = max(abs(row.before), abs(row.after))
            entry.update({
                "before": _value(row.key, row.before, t),
                "after": _value(row.key, row.after, t),
                "before_width": round(100 * abs(row.before) / top) if top else 0,
                "after_width": round(100 * abs(row.after) / top) if top else 0,
                "verdict": row.verdict,
                "meaning": VERDICT_MEANINGS[row.verdict],
                "change": _change(row, t),
            })
        rows.append(entry)
    return rows


def _before_after(found: weekly.BeforeAfter | None, settings: Settings, t: Translate) -> dict[str, Any] | None:
    if found is None:
        return None
    return {
        "weeks": found.weeks,
        "start": _day(found.start, t, year=True),
        "cut": found.after_start == found.start,
        "before_games": found.before_games,
        "after_games": found.after_games,
        "rows": _rows(found, settings, t),
    }


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings,
         t: Translate, today: date | None = None) -> dict[str, Any]:
    """The page's context for `?week=`. `today` is the UTC date by default, as on the dashboard."""
    today = today or datetime.now(timezone.utc).date()
    first = weekly.earliest(conn, profile_id)
    if first is None:
        return {"empty": "no_games"}
    start = weekly.read_week(query.get("week"), today, first)
    last = weekly.last_completed(today)
    previous = start - timedelta(days=7)
    context: dict[str, Any] = {
        "empty": None,
        "week_number": start.isocalendar()[1],
        "range": _range(start, t),
        "previous": f"?week={previous.isoformat()}" if start > first else None,
        "next": f"?week={(start + timedelta(days=7)).isoformat()}" if start < last else None,
    }
    found = weekly.week(conn, profile_id, settings, start)
    if not found.games:
        context["empty"] = "no_week_games"
        return context
    context.update({
        "week": _your_week(found, t),
        "average_weeks": int(settings.get("report.average_weeks")),
        "lost": _lost(found.lost, found.games, t),
        "priorities": _priorities(weekly.priorities(conn, profile_id, settings, start, date.today()), t),
        "before_after": _before_after(weekly.before_after(conn, profile_id, settings, start), settings, t),
    })
    return context
