"""The /train page's context: the tiles, today's queue, the current drill and an answer's result."""

from __future__ import annotations

import math
import sqlite3
from datetime import date, timedelta
from typing import Any, Callable, Mapping

import chess

from chess_coach import drills, winpct
from chess_coach.lenses.mistakes import move_label
from chess_coach.settings import Settings

Translate = Callable[..., str]


def read_drill(query: Mapping[str, str]) -> int | None:
    """The `?drill=<id>` of the query; None when it is missing or not a number."""
    try:
        return int(query.get("drill", ""))
    except ValueError:
        return None


def _mover_win_before(cp: int | None, mate: int | None, color: str) -> int | None:
    """The mover's win% before the move, from the stored White-view score; None when not analysed."""
    if cp is None and mate is None:
        return None
    white = winpct.win_pct(mate=mate) if mate is not None else winpct.win_pct(cp=cp)
    return round(white if color == "white" else 100 - white)


def _drill_view(conn: sqlite3.Connection, drill: dict[str, Any], t: Translate) -> dict[str, Any]:
    row = conn.execute(
        "SELECT g.played_at, g.opponent_name, g.color, m.san, m.eval_before_cp, m.eval_before_mate"
        " FROM games g JOIN moves m ON m.game_id = g.id WHERE g.id = ? AND m.ply = ?",
        (drill["game_id"], drill["ply"]),
    ).fetchone()
    played_at, opponent, color, san, cp, mate = row if row is not None else (None, None, None, None, None, None)
    board = chess.Board(drill["fen"])
    side = "white" if board.turn == chess.WHITE else "black"
    best = drill["best_move_uci"]
    return {
        "id": drill["id"],
        "fen": drill["fen"],
        "orientation": color or side,
        "side": side,
        "played": move_label(drill["ply"], san),
        "date": (played_at or "")[:10] or None,
        "opponent": opponent,
        "win_before": _mover_win_before(cp, mate, color or side),
        "hints": drills.hints(conn, drill, t),
        "hint_square": best[:2],
        "hint_arrow": best[:4],
        "answer_url": f"/train/{drill['id']}/answer",
        # Where the page script asks for the idea of the best move (B-12).
        "idea_url": f"/train/{drill['id']}/idea",
        "box": drill["box"],
    }


def _next_due_on(conn: sqlite3.Connection, profile_id: int, today: date) -> str | None:
    row = conn.execute(
        "SELECT MIN(d.due_on) FROM drills d JOIN games g ON g.id = d.game_id WHERE g.profile_id = ? AND d.due_on > ?",
        (profile_id, today.isoformat()),
    ).fetchone()
    return row[0] if row else None


def _answer_view(answer: Mapping[str, Any], today: date) -> dict[str, Any]:
    days = answer.get("interval_days")
    return {
        **answer,
        "state": "right" if answer.get("correct") else "wrong",
        "next_review_on": None if days is None else (today + timedelta(days=days)).isoformat(),
    }


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings, t: Translate,
         today: date | None = None, answer: Mapping[str, Any] | None = None,
         drill_id: int | None = None) -> dict[str, Any]:
    """The page's context. `drill_id` (an answered drill) wins over `?drill=`; a drill of another profile
    falls back to the first due drill. `today` is the local date, as `due_on` is."""
    today = today or date.today()
    boxes = list(settings.get("training.boxes"))
    found = drills.counts(conn, profile_id, today, len(boxes))
    queue_rows = drills.due(conn, profile_id, today, int(settings.get("training.queue_size")))
    wanted = drill_id if drill_id is not None else read_drill(query)
    current = drills.get_drill(conn, wanted, profile_id) if wanted is not None else None
    if current is None and queue_rows:
        current = drills.get_drill(conn, queue_rows[0][0], profile_id)
    total = conn.execute(
        "SELECT COUNT(*) FROM drills d JOIN games g ON g.id = d.game_id WHERE g.profile_id = ?", (profile_id,)
    ).fetchone()[0]
    queue = []
    for row in queue_rows:
        drill_row_id, game_id, ply = row[0], row[1], row[2]
        info = conn.execute(
            "SELECT m.san, g.opponent_name FROM moves m JOIN games g ON g.id = m.game_id"
            " WHERE m.game_id = ? AND m.ply = ?", (game_id, ply)).fetchone()
        queue.append({
            "id": drill_row_id,
            "move": move_label(ply, info[0] if info else None),
            "opponent": info[1] if info else None,
            "box": row[5],
            "reviews": row[7],
            "interval_days": drills.interval_days(row[5], boxes),
            "href": f"/train?drill={drill_row_id}",
            "current": current is not None and drill_row_id == current["id"],
        })
    empty = None
    if total == 0:
        empty = "no_drills"
    elif current is None:
        empty = "none_due"
    next_id = next((row[0] for row in queue_rows if current is None or row[0] != current["id"]), None)
    return {
        "tiles": found,
        "queue": queue,
        "boxes": boxes,
        "reset_days": boxes[0],
        "empty": empty,
        "next_due_on": _next_due_on(conn, profile_id, today) if empty == "none_due" else None,
        "drill": None if current is None else _drill_view(conn, current, t),
        "answer": None if answer is None else _answer_view(answer, today),
        "next_href": f"/train?drill={next_id}" if next_id is not None else "/train",
        "max_hints": 3,
    }


def training_block(conn: sqlite3.Connection, profile_id: int, settings: Settings,
                   today: date | None = None) -> dict[str, Any] | None:
    """The dashboard's training block: positions due today and the minutes they take; None without drills."""
    today = today or date.today()
    total = conn.execute(
        "SELECT COUNT(*) FROM drills d JOIN games g ON g.id = d.game_id WHERE g.profile_id = ?", (profile_id,)
    ).fetchone()[0]
    if total == 0:
        return None
    boxes = settings.get("training.boxes")
    due = drills.counts(conn, profile_id, today, len(boxes))["due"]
    seconds = int(settings.get("training.seconds_per_position"))
    return {"due": due, "minutes": math.ceil(due * seconds / 60), "href": "/train"}
