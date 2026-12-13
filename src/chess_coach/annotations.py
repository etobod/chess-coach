"""The player's own arrows and circles on the game board (B-35).

Marks belong to one position of a game: position `p` is the one after ply `p` (0 is the
start). A save replaces every mark of that position at once, so a lost or reordered request
never leaves half of a set behind.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from chess_coach.settings import Settings

KINDS = ("arrow", "circle")
COLOURS = ("primary", "alert", "info", "extra")
SQUARES = frozenset(f"{file}{rank}" for file in "abcdefgh" for rank in "12345678")


class MarkError(ValueError):
    """Marks that cannot be stored; `key` is the translation key of the reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason
        self.key = f"game.marks.error.{reason}"


def _sort_key(mark: dict[str, Any]) -> tuple[str, str, str]:
    return mark["kind"], mark["orig"], mark["dest"]


def _row(game_id: int, ply: int, mark: dict[str, Any]) -> tuple[Any, ...]:
    return game_id, ply, mark["kind"], mark["orig"], mark["dest"], mark["colour"]


def marks_of(conn: sqlite3.Connection, game_id: int) -> dict[int, list[dict[str, str]]]:
    """The game's stored marks, `{ply: [{kind, orig, dest, colour}]}`, only plies that have marks."""
    found: dict[int, list[dict[str, str]]] = {}
    for ply, kind, orig, dest, colour in conn.execute(
            "SELECT ply, kind, orig, dest, colour FROM annotations WHERE game_id = ?"
            " ORDER BY ply, kind, orig, dest", (game_id,)).fetchall():
        found.setdefault(ply, []).append({"kind": kind, "orig": orig, "dest": dest, "colour": colour})
    return found


def _clean(marks: Any, limit: int) -> list[dict[str, str]]:
    """The marks as plain dicts, checked; `MarkError` on the first broken rule."""
    if not isinstance(marks, list):
        raise MarkError("bad_mark")
    if len(marks) > limit:
        raise MarkError("too_many")
    cleaned: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for mark in marks:
        if not isinstance(mark, dict):
            raise MarkError("bad_mark")
        kind, orig, dest, colour = (mark.get(name) for name in ("kind", "orig", "dest", "colour"))
        if not isinstance(kind, str) or kind not in KINDS:
            raise MarkError("bad_kind")
        if not isinstance(colour, str) or colour not in COLOURS:
            raise MarkError("bad_colour")
        if not isinstance(orig, str) or not isinstance(dest, str) or orig not in SQUARES or dest not in SQUARES:
            raise MarkError("bad_square")
        if kind == "arrow" and orig == dest:
            raise MarkError("bad_arrow")
        if kind == "circle" and orig != dest:
            raise MarkError("bad_circle")
        if (kind, orig, dest) in seen:
            raise MarkError("duplicate")
        seen.add((kind, orig, dest))
        cleaned.append({"kind": kind, "orig": orig, "dest": dest, "colour": colour})
    return sorted(cleaned, key=_sort_key)


def save_marks(conn: sqlite3.Connection, game_id: int, ply: int, marks: Any,
               settings: Settings) -> list[dict[str, str]]:
    """Replace every mark of position `ply` of the game with `marks` and return the stored list
    (sorted by kind, orig, dest); `MarkError` stores nothing."""
    if conn.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone() is None:
        raise MarkError("no_game")
    plies = conn.execute("SELECT COUNT(*) FROM moves WHERE game_id = ?", (game_id,)).fetchone()[0]
    if isinstance(ply, bool) or not isinstance(ply, int) or ply < 0 or ply > plies:
        raise MarkError("bad_ply")
    cleaned = _clean(marks, int(settings.get("notes.max_marks")))
    with conn:
        conn.execute("DELETE FROM annotations WHERE game_id = ? AND ply = ?", (game_id, ply))
        conn.executemany(
            "INSERT INTO annotations (game_id, ply, kind, orig, dest, colour) VALUES (?, ?, ?, ?, ?, ?)",
            [_row(game_id, ply, mark) for mark in cleaned])
    return cleaned
