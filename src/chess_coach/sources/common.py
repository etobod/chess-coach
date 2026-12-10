"""What both game sources share: the import result, storing a game, the import state."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from chess_coach import pgn


class ContactMissing(RuntimeError):
    """`import.contact` is empty, and the source needs a contact in the User-Agent."""

    setting = "import.contact"

    def __init__(self, source: str = "chesscom"):
        super().__init__(f"{source} import needs a contact: set import.contact")
        self.source = source


@dataclass
class ImportResult:
    new: int = 0
    skipped: int = 0
    failed: int = 0
    missing_fields: Counter = field(default_factory=Counter)


@dataclass(frozen=True)
class GameRow:
    """One game mapped to a `games` row, its PGN not read yet."""

    source_game_id: str
    url: str | None
    played_at: str | None
    color: str
    result: str
    termination: str | None
    time_class: str
    time_control: str | None
    rated: bool | None
    player_rating: int | None
    opponent_name: str | None
    opponent_rating: int | None
    eco: str | None
    opening_name: str | None
    pgn: str


def json_field(response: Any, key: str, kind: type) -> Any:
    """`response.json()[key]` checked to be a `kind`; `ValueError` for any other shape.

    The sources sometimes answer 200 with a maintenance page or another JSON value.
    """
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"{response.url} answered {type(data).__name__}, not a JSON object")
    value = data.get(key)
    if value is None:
        return kind()
    if not isinstance(value, kind):
        raise ValueError(f"{response.url}: {key!r} is {type(value).__name__}, not {kind.__name__}")
    return value


def profile_id(profile: Any) -> int:
    """The id of a profile given as an object, a mapping, a `profiles` row tuple or a bare id."""
    if isinstance(profile, int):
        return profile
    if isinstance(profile, (dict, sqlite3.Row)):
        return int(profile["id"])
    if isinstance(profile, tuple):
        return int(profile[0])  # SELECT * FROM profiles: id, source, username, created_at
    return int(profile.id)


def profile_username(profile: Any) -> str:
    if isinstance(profile, (dict, sqlite3.Row)):
        return str(profile["username"])
    if isinstance(profile, tuple):
        return str(profile[2])
    return str(profile.username)


def class_counts(conn: sqlite3.Connection, pid: int) -> Counter:
    rows = conn.execute(
        "SELECT time_class, COUNT(*) FROM games WHERE profile_id = ? GROUP BY time_class", (pid,)
    ).fetchall()
    return Counter({row[0]: row[1] for row in rows})


def newest_played(conn: sqlite3.Connection, pid: int) -> dict[str, str]:
    rows = conn.execute(
        "SELECT time_class, MAX(played_at) FROM games WHERE profile_id = ? GROUP BY time_class", (pid,)
    ).fetchall()
    return {row[0]: row[1] for row in rows if row[1] is not None}


def has_game(conn: sqlite3.Connection, pid: int, source_game_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM games WHERE profile_id = ? AND source_game_id = ?", (pid, source_game_id)
    ).fetchone()
    return row is not None


def store_game(conn: sqlite3.Connection, pid: int, game: GameRow, result: ImportResult) -> bool:
    """Read the PGN and insert the game with its moves; False when it was not stored.

    Runs inside the caller's transaction; the caller commits.
    """
    if has_game(conn, pid, game.source_game_id):
        result.skipped += 1
        return False
    try:
        parsed = pgn.read_game(game.pgn)
    except pgn.PgnError:
        result.failed += 1
        return False
    # Correspondence games have no clock by nature, so a missing clock is no gap.
    # Counted from the parsed plies: clocks are dropped when TimeControl is unreadable.
    if game.time_class != "daily" and all(ply.clock_after is None for ply in parsed.plies):
        result.missing_fields["clk"] += 1
    cursor = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, url, played_at, color, result, termination, "
        "time_class, time_control, rated, player_rating, opponent_name, opponent_rating, eco, "
        "opening_name, pgn) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            pid,
            game.source_game_id,
            game.url,
            game.played_at,
            game.color,
            game.result,
            game.termination,
            game.time_class,
            game.time_control,
            None if game.rated is None else int(game.rated),
            game.player_rating,
            game.opponent_name,
            game.opponent_rating,
            game.eco,
            game.opening_name,
            game.pgn,
        ),
    )
    game_id = cursor.lastrowid
    conn.executemany(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, clock_after, time_spent, tension) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                game_id,
                ply.ply,
                ply.color,
                ply.san,
                ply.uci,
                ply.fen_before,
                ply.clock_after,
                ply.time_spent,
                int(ply.tension),
            )
            for ply in parsed.plies
        ],
    )
    result.new += 1
    return True


@dataclass
class StateRow:
    time_classes: set[str]
    complete: bool
    cursor: dict


def read_state(conn: sqlite3.Connection, pid: int, key: str) -> StateRow | None:
    row = conn.execute(
        "SELECT time_classes_json, complete, cursor_json FROM import_state WHERE profile_id = ? AND key = ?",
        (pid, key),
    ).fetchone()
    if row is None:
        return None
    return StateRow(set(json.loads(row[0] or "[]")), bool(row[1]), json.loads(row[2] or "{}"))


def write_state(conn: sqlite3.Connection, pid: int, key: str, state: StateRow) -> None:
    conn.execute(
        "INSERT INTO import_state (profile_id, key, time_classes_json, complete, cursor_json) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (profile_id, key) DO UPDATE SET "
        "time_classes_json = excluded.time_classes_json, complete = excluded.complete, "
        "cursor_json = excluded.cursor_json, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
        (pid, key, json.dumps(sorted(state.time_classes)), int(state.complete), json.dumps(state.cursor)),
    )
