"""The spend of Claude calls (`ai_usage`) and what is left of the monthly budget.

Moments are stored in UTC (`YYYY-MM-DDTHH:MM:SSZ`); a month is the local calendar month.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from chess_coach.ai.client import Usage
from chess_coach.settings import Settings

STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _utc_text(moment: datetime) -> str:
    # A naive moment is local time, as `datetime.astimezone` reads it.
    return moment.astimezone(timezone.utc).strftime(STAMP)


def record(conn: sqlite3.Connection, usage: Usage, cost: float, model: str, game_id: int | None, ply: int | None,
           at: datetime | None = None) -> None:
    """Store one call's tokens and cost; `at` defaults to now. The caller commits."""
    conn.execute(
        "INSERT INTO ai_usage (at, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
        " cost_usd, game_id, ply) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_utc_text(at or datetime.now(timezone.utc)), model, usage.input_tokens, usage.output_tokens,
         usage.cache_read_tokens, usage.cache_write_tokens, cost, game_id, ply),
    )


def _month_bounds(now: datetime) -> tuple[str, str]:
    """The start of the local calendar month of `now` and of the next one, in UTC text."""
    local = now.astimezone()
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    # `replace` keeps the offset of `now`; reading the wall times again gives each moment its own offset (DST).
    return _utc_text(start.replace(tzinfo=None)), _utc_text(following.replace(tzinfo=None))


def month_spend(conn: sqlite3.Connection, now: datetime) -> float:
    """The cost of every call in the local calendar month of `now`, in USD."""
    start, end = _month_bounds(now)
    row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM ai_usage WHERE at >= ? AND at < ?",
                       (start, end)).fetchone()
    return float(row[0])


def budget_left(conn: sqlite3.Connection, settings: Settings, now: datetime) -> float:
    """`ai.monthly_budget_usd` minus this month's spend, never below 0."""
    return max(0.0, float(settings.get("ai.monthly_budget_usd")) - month_spend(conn, now))
