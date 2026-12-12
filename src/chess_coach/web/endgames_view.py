"""The Endgames page's context: the numbers of `endgame_stats` in the words of the page."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any

from chess_coach.lenses import dashboard, endgame_stats
from chess_coach.settings import Settings
from chess_coach.web import dashboard_view
from chess_coach.web.settings_view import Translate

MINUS = "−"
# The results a thrown win can end in; anything else shows as a draw.
THROWN_RESULTS = ("loss", "draw")


def _pct(value: float | None) -> int:
    return round(value or 0)


def _decimal(value: float | None) -> str:
    return f"{value:.1f}" if value is not None else "—"


def _peak(value: float | str, t: Translate) -> str:
    if isinstance(value, str):
        return t(f"endgames.peak.{value}")
    text = f"{abs(value):.1f}"
    return f"+{text}" if value >= 0 else f"{MINUS}{text}"


def _day(played_at: str | None, t: Translate) -> str:
    if not played_at or len(played_at) < 10:
        return ""
    month = int(played_at[5:7])
    return f"{int(played_at[8:10])} {t(f'games.month.{month}')}"


def _opponents(conn: sqlite3.Connection, game_ids: list[int]) -> dict[int, str]:
    if not game_ids:
        return {}
    marks = ",".join("?" * len(game_ids))
    rows = conn.execute(f"SELECT id, opponent_name FROM games WHERE id IN ({marks})", game_ids).fetchall()
    return {game_id: name or "?" for game_id, name in rows}


def _thrown_rows(conn: sqlite3.Connection, thrown: list[endgame_stats.Thrown], t: Translate) -> list[dict[str, Any]]:
    names = _opponents(conn, [entry.game_id for entry in thrown])
    rows = []
    for entry in thrown:
        result = entry.result if entry.result in THROWN_RESULTS else "draw"
        rows.append({
            "result": result,
            "opponent": names.get(entry.game_id, "?"),
            "type": entry.type,
            "peak_move": entry.peak_move,
            "move": entry.move,
            "forcing": entry.forcing,
            "peak": _peak(entry.peak, t),
            "date": _day(entry.played_at, t),
            "played_at": entry.played_at or "",
            "href": f"/games/{entry.game_id}?ply={entry.ply}",
        })
    return rows


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings,
         t: Translate, today: date | None = None) -> dict[str, Any]:
    """The page's context over the dashboard's window and time class. `today` is the UTC date by default."""
    today = today or datetime.now(timezone.utc).date()
    chosen = dashboard_view.read_class(query, settings)
    time_class = None if chosen == dashboard_view.ALL else chosen
    days = int(settings.get("dashboard.window_days"))
    since, _ = dashboard.window(today, days)
    games = endgame_stats.page_games(conn, profile_id, settings, since, time_class)
    label = dashboard_view.class_label(chosen, t)
    context: dict[str, Any] = {
        "classes": [{"value": value, "label": dashboard_view.class_label(value, t), "href": f"?time_class={value}",
                     "current": value == chosen} for value in dashboard_view.toggle_classes(settings)],
        "max_material": int(settings.get("thresholds.endgame_max_non_pawn_material")),
        "no_queens": bool(settings.get("thresholds.endgame_no_queens")),
        "winning_eval": _decimal(float(settings.get("thresholds.wasted_win_eval"))),
        "days": days,
        "games": len(games),
    }
    if not games:
        context.update({"empty": "no_games", "empty_text": t("endgames.empty", time_class=label, days=days)})
        return context

    stats = endgame_stats.summary(games, settings)
    conversion = stats["conversion"]
    weak = float(settings.get("endgames.weak_conversion_pct"))
    endgame_drop, middlegame_drop = stats["endgame_drop"], stats["middlegame_drop"]
    context.update({
        "empty": "no_winning" if not conversion.base else None,
        "conversion": {"pct": _pct(conversion.value), "won": round((conversion.value or 0) * conversion.base / 100),
                       "total": conversion.base},
        "thrown_count": len(stats["thrown"]),
        "thrown_losses": stats["thrown_losses"],
        "thrown_draws": stats["thrown_draws"],
        "thrown_points": round(stats["thrown_points"]),
        "drop": {
            "value": _decimal(endgame_drop.value),
            "has_value": endgame_drop.value is not None,
            "middlegame": _decimal(middlegame_drop.value) if middlegame_drop.value is not None else None,
            "ratio": _decimal(stats["ratio"]) if stats["ratio"] is not None else None,
            # "N× more" only when endgame moves really cost more than middlegame ones.
            "more": stats["ratio"] is not None and stats["ratio"] > 1,
            "reached": stats["reached"],
        },
        "types": [{"type": row.type, "pct": _pct(row.share.value), "n": row.share.base,
                   "weak": (row.share.value or 0) < weak} for row in stats["by_type"]],
        "insight": None,
        "thrown": _thrown_rows(conn, stats["thrown"], t),
    })
    if stats["insight"]:
        kind, count, total = stats["insight"]
        context["insight"] = t("endgames.insight", type=t(f"endgames.type.{kind}"), count=count, total=total)
    return context
