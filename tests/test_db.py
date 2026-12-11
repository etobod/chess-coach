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


def _migrations_until(tmp_path, last):
    """A migrations folder holding the project's migrations up to number `last`."""
    folder = tmp_path / f"migrations_{last}"
    folder.mkdir()
    for path in sorted(DEFAULT_MIGRATIONS.glob("*.sql")):
        if int(path.name.split("_", 1)[0]) <= last:
            shutil.copy(path, folder / path.name)
    return folder


def _lenses_jobs(conn):
    return conn.execute("SELECT state, params_json FROM jobs WHERE kind = 'lenses'").fetchall()


def test_lenses_job_migration(tmp_path, data_dir):
    # A database at 0006 with one analysed and one unanalysed game.
    old = db.connect(migrations_dir=_migrations_until(tmp_path, 6))
    try:
        old.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        for number, analyzed in ((1, "2026-12-01T00:00:00Z"), (2, None)):
            old.execute(
                "INSERT INTO games (profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
                " VALUES (1, ?, '2026-11-01T00:00:00Z', 'white', 'win', '', ?)",
                (f"g{number}", analyzed),
            )
        old.commit()
    finally:
        old.close()

    upgraded = db.connect()
    try:
        assert [tuple(row) for row in _lenses_jobs(upgraded)] == [("queued", "{}")]
        upgraded.execute("INSERT INTO jobs (kind) VALUES ('lenses')")
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.execute("INSERT INTO jobs (kind) VALUES ('unknown_kind')")
        # The other kinds still pass the rebuilt CHECK.
        for kind in ("sync", "analyze", "setup_engine"):
            upgraded.execute("INSERT INTO jobs (kind) VALUES (?)", (kind,))
    finally:
        upgraded.close()

    fresh_dir = tmp_path / "fresh"
    fresh_dir.mkdir()
    fresh = db.connect(fresh_dir / "fresh.sqlite3")
    try:
        assert _lenses_jobs(fresh) == []
    finally:
        fresh.close()


def test_repertoire_migration(tmp_path, data_dir):
    """Plan 022 M2 K7: 0008 adds `repertoire_exits`; its rows go with their game."""
    old = db.connect(migrations_dir=_migrations_until(tmp_path, 7))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 7
        old.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        old.execute(
            "INSERT INTO games (id, profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (1, 1, 'g1', '2026-11-01T00:00:00Z', 'white', 'win', '', '2026-12-01T00:00:00Z')")
        old.commit()
    finally:
        old.close()

    upgraded = db.connect()
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
        upgraded.execute(
            "INSERT INTO repertoire_exits (game_id, ply, by_player, san, uci, repertoire_moves_json)"
            " VALUES (1, 3, 1, 'Bf4', 'c1f4', '[\"c4\"]')")
        upgraded.commit()
        assert upgraded.execute("SELECT COUNT(*) FROM repertoire_exits").fetchone()[0] == 1
    finally:
        upgraded.close()

    from chess_coach import profiles

    profiles.remove_profile(1, delete_games=True)
    after = db.connect()
    try:
        assert after.execute("SELECT COUNT(*) FROM repertoire_exits").fetchone()[0] == 0
    finally:
        after.close()


def _accepts_kind(conn, kind):
    """Whether the `jobs` table takes a row of this kind (the row is not kept)."""
    try:
        conn.execute("SAVEPOINT kind_check")
        conn.execute("INSERT INTO jobs (kind) VALUES (?)", (kind,))
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.execute("ROLLBACK TO kind_check")
        conn.execute("RELEASE kind_check")
    return True


def test_explanations_migration(tmp_path, data_dir):
    """Plan 025 M2 K1: 0009 adds `explanations` and `ai_usage` and the `explain` job kind."""
    old = db.connect(migrations_dir=_migrations_until(tmp_path, 8))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 8
        old.execute("INSERT INTO jobs (kind, params_json, state, done, total, message) VALUES"
                    " ('analyze', '{\"profile_id\": 1}', 'done', 3, 3, 'ok')")
        old.execute("INSERT INTO jobs (kind) VALUES ('lenses')")
        assert not _accepts_kind(old, "explain")
        old.commit()
        before = old.execute("SELECT * FROM jobs ORDER BY id").fetchall()
    finally:
        old.close()

    upgraded = db.connect()
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] >= 9
        assert {"explanations", "ai_usage"} <= _tables(upgraded)
        assert upgraded.execute("SELECT * FROM jobs ORDER BY id").fetchall() == before
        accepted = {kind: _accepts_kind(upgraded, kind)
                    for kind in ("explain", "sync", "analyze", "setup_engine", "lenses", "unknown_kind")}
        assert accepted == {"explain": True, "sync": True, "analyze": True, "setup_engine": True, "lenses": True,
                            "unknown_kind": False}
        upgraded.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        upgraded.execute("INSERT INTO games (id, profile_id, source_game_id, pgn) VALUES (1, 1, 'g1', '')")
        insert = ("INSERT INTO explanations (input_hash, game_id, ply, category, language, model, prompt_version,"
                  " status, text) VALUES (?, 1, 3, 'hasty_move', 'en', 'claude-opus-5-5', 1, ?, 'text')")
        upgraded.execute(insert, ("h1", "ok"))
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.execute(insert, ("h1", "ok"))
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.execute(insert, ("h2", "unknown_status"))
        for status in ("failed_check", "refused"):
            upgraded.execute(insert, (f"h-{status}", status))
        assert "jobs_state" in {row[1] for row in upgraded.execute("PRAGMA index_list(jobs)").fetchall()}
    finally:
        upgraded.close()
