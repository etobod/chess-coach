import shutil
import sqlite3
from pathlib import Path

import pytest

from chess_coach import db

DEFAULT_MIGRATIONS = Path(db.__file__).parent / "migrations"


def test_migrations_idempotent(data_dir):
    # K2: connecting twice applies migrations once; data written before
    # the second connect is still there.
    data_dir.mkdir(parents=True, exist_ok=True)

    first = db.connect()
    try:
        assert first.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
        first.execute(
            "INSERT INTO profiles (source, username, created_at) VALUES (?, ?, ?)",
            ("chesscom", "first_player", "2026-01-01T00:00:00Z"),
        )
        first.commit()
    finally:
        first.close()

    second = db.connect()
    try:
        # Migrations were not applied a second time: the version is unchanged
        # and the row written before the reconnect survived.
        assert second.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
        rows = second.execute(
            "SELECT source, username, created_at FROM profiles"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("chesscom", "first_player", "2026-01-01T00:00:00Z")
        ]
    finally:
        second.close()


TABLES = {"profiles", "games", "moves", "positions", "mistakes", "notes", "reports"}


def _tables(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def test_fresh_database(data_dir):
    conn = db.connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert TABLES <= _tables(conn)
        assert (data_dir / "coach.sqlite3").is_file()
    finally:
        conn.close()


def test_next_migration_applied(tmp_path, data_dir):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    shutil.copy(DEFAULT_MIGRATIONS / "0001_init.sql", migrations / "0001_init.sql")
    (migrations / "0002_x.sql").write_text(
        "CREATE TABLE x_after_profiles (id INTEGER PRIMARY KEY, profile_id INTEGER REFERENCES profiles (id));\n",
        encoding="utf-8",
    )

    conn = db.connect(migrations_dir=migrations)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert "x_after_profiles" in _tables(conn)
        assert TABLES <= _tables(conn)
    finally:
        conn.close()


def test_game_unique(data_dir):
    conn = db.connect()
    try:
        conn.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'chesscom', 'someone')")
        insert = "INSERT INTO games (profile_id, source_game_id, pgn) VALUES (1, 'g-1', '1. e4 *')"
        conn.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert)
        count = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
        assert count == 1
    finally:
        conn.close()
