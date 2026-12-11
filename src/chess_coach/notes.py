"""The player's plan notes at the key moments of a game (B-31).

A note can be written only on a current key moment of an analysed game; once stored, it
stays readable and editable on its ply even when a settings change moves the key moments,
so no text the player wrote is ever hidden.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from chess_coach.lenses.facts import build_facts
from chess_coach.lenses.key_moments import key_moments
from chess_coach.settings import Settings


class NoteError(ValueError):
    """A note that cannot be stored; `reason` is `too_long`, `not_key_moment` or `not_analysed`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def engine_key(conn: sqlite3.Connection, game_id: int) -> str | None:
    """The analysis's engine key of an analysed game; None for an unanalysed or unknown one."""
    row = conn.execute("SELECT analyzed_at, analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()
    if row is None or row[0] is None or row[1] is None:
        return None
    return row[1]


def game_key_moments(conn: sqlite3.Connection, game_id: int, settings: Settings) -> list[dict[str, Any]]:
    """The game's key moments (`key_moments`); none for a game that is not analysed."""
    key = engine_key(conn, game_id)
    if key is None:
        return []
    return key_moments(build_facts(conn, game_id, settings, key), settings)


def notes_of(conn: sqlite3.Connection, game_id: int) -> dict[int, str]:
    """The game's stored notes, `{ply: text}`."""
    return {ply: text for ply, text in conn.execute(
        "SELECT ply, text FROM notes WHERE game_id = ? ORDER BY ply", (game_id,)).fetchall()}


def save_note(conn: sqlite3.Connection, game_id: int, ply: int, text: str, settings: Settings) -> None:
    """Store the trimmed note of ply `ply`, or delete it when the text is empty; `NoteError` when refused."""
    text = text.strip()
    if len(text) > int(settings.get("notes.max_chars")):
        raise NoteError("too_long")
    if engine_key(conn, game_id) is None:
        raise NoteError("not_analysed")
    stored = conn.execute("SELECT 1 FROM notes WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone()
    if stored is None and ply not in {moment["ply"] for moment in game_key_moments(conn, game_id, settings)}:
        raise NoteError("not_key_moment")
    if text:
        conn.execute(
            "INSERT INTO notes (game_id, ply, text) VALUES (?, ?, ?) ON CONFLICT (game_id, ply)"
            " DO UPDATE SET text = excluded.text, updated_at = CASE WHEN notes.text = excluded.text"
            " THEN notes.updated_at ELSE strftime('%Y-%m-%dT%H:%M:%SZ', 'now') END",
            (game_id, ply, text),
        )
    else:
        conn.execute("DELETE FROM notes WHERE game_id = ? AND ply = ?", (game_id, ply))
    conn.commit()
