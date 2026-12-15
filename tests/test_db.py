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


def _job_rows(conn, columns=None):
    """The jobs rows in id order, as tuples of `columns` (every column when None); a later migration that
    adds a column (0020 `recheck`) keeps the old columns comparable."""
    columns = columns or [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    names = ", ".join(columns)
    return columns, [tuple(row) for row in conn.execute(f"SELECT {names} FROM jobs ORDER BY id").fetchall()]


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
        columns, before = _job_rows(old)
    finally:
        old.close()

    upgraded = db.connect()
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] >= 9
        assert {"explanations", "ai_usage"} <= _tables(upgraded)
        assert _job_rows(upgraded, columns)[1] == before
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


def test_0011_adds_line_scores(tmp_path, data_dir):
    """Plan 043 M1 K1: 0011 adds `line_scores_json` and `line_multipv` to `positions`;
    a row stored before the migration has NULL in both."""
    old = db.connect(migrations_dir=_migrations_until(tmp_path, 10))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 10
        old_columns = {row[1] for row in old.execute("PRAGMA table_info(positions)").fetchall()}
        assert "line_scores_json" not in old_columns
        assert "line_multipv" not in old_columns
        old.execute(
            "INSERT INTO positions (fen_key, engine_key, depth, score_mate) VALUES (?, ?, 0, 1)",
            ("8/8/8/8/8/8/8/K6k w - -", "old-engine-key"),
        )
        old.commit()
    finally:
        old.close()

    upgraded = db.connect()
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] >= 11
        columns = {row[1] for row in upgraded.execute("PRAGMA table_info(positions)").fetchall()}
        assert {"line_scores_json", "line_multipv"} <= columns
        rows = upgraded.execute(
            "SELECT fen_key, line_scores_json, line_multipv FROM positions"
        ).fetchall()
        assert [tuple(row) for row in rows] == [("8/8/8/8/8/8/8/K6k w - -", None, None)]
    finally:
        upgraded.close()


def _unique_column_sets(conn, table):
    """The column lists of every UNIQUE index (constraint or index) on `table`."""
    sets = []
    for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
        name, unique = row[1], row[2]
        if not unique:
            continue
        columns = [info[2] for info in conn.execute(f"PRAGMA index_info('{name}')").fetchall()]
        sets.append(columns)
    return sets


def test_0012_adds_drills(tmp_path, data_dir):
    """Plan 043 M2 K6: 0012 creates `drills` with its UNIQUE (game_id, ply)."""
    old = db.connect(migrations_dir=_migrations_until(tmp_path, 11))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 11
        assert "drills" not in _tables(old)
    finally:
        old.close()

    upgraded = db.connect()
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] >= 12
        assert "drills" in _tables(upgraded)
        columns = {row[1] for row in upgraded.execute("PRAGMA table_info(drills)").fetchall()}
        assert {"id", "game_id", "ply", "fen", "best_move_uci", "box", "due_on", "reviews",
                "last_reviewed_on", "source", "created_at"} <= columns
        assert ["game_id", "ply"] in _unique_column_sets(upgraded, "drills")

        upgraded.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        upgraded.execute("INSERT INTO games (id, profile_id, source_game_id, pgn) VALUES (1, 1, 'g1', '')")
        insert = ("INSERT INTO drills (game_id, ply, fen, best_move_uci, box, due_on, reviews, source, created_at)"
                  " VALUES (1, ?, 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1', 'e2e4', 1,"
                  " '2026-12-12', 0, 'auto', '2026-12-12T00:00:00Z')")
        upgraded.execute(insert, (5,))
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.execute(insert, (5,))
        # Another ply of the same game is a different drill.
        upgraded.execute(insert, (7,))
        assert upgraded.execute("SELECT COUNT(*) FROM drills").fetchone()[0] == 2
    finally:
        upgraded.close()


# Kinds a `jobs` row may have had before 0013; only those the database at 0012 takes are checked after.
_KNOWN_KINDS = ("sync", "analyze", "setup_engine", "lenses", "explain", "review", "note_review")


def test_0013_drills_job_kind(tmp_path, data_dir):
    """Plan 043 M3 K1: after 0013 a `drills` job can be queued; the jobs rows from before are kept."""
    old = db.connect(migrations_dir=_migrations_until(tmp_path, 12))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 12
        old.execute("INSERT INTO jobs (kind, params_json, state, done, total, message) VALUES"
                    " ('analyze', '{\"profile_id\": 1}', 'done', 3, 3, 'ok')")
        old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('lenses', '{}', 'queued')")
        old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('explain', '{}', 'failed')")
        assert not _accepts_kind(old, "drills")
        kinds_before = {kind for kind in _KNOWN_KINDS if _accepts_kind(old, kind)}
        old.commit()
        columns, before = _job_rows(old)
    finally:
        old.close()
    assert len(before) == 3

    upgraded = db.connect()
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] >= 13
        # The rows from before the migration are kept, every column as it was.
        assert _job_rows(upgraded, columns)[1] == before
        # `drills` is now accepted, every kind accepted before still is, an unknown kind is not.
        kinds_after = {kind for kind in _KNOWN_KINDS if _accepts_kind(upgraded, kind)}
        assert kinds_after == kinds_before
        assert _accepts_kind(upgraded, "drills") is True
        assert _accepts_kind(upgraded, "unknown_kind") is False
        cursor = upgraded.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('drills', '{}', 'queued')")
        upgraded.commit()
        state = upgraded.execute("SELECT kind, state FROM jobs WHERE id = ?", (cursor.lastrowid,)).fetchone()
        assert tuple(state) == ("drills", "queued")
    finally:
        upgraded.close()


def _database_at_0014(tmp_path, name, analysed, queued_lenses):
    """A database at 0014 with one game (analysed or not) and, if asked, a queued `lenses` job."""
    path = tmp_path / f"{name}.sqlite3"
    old = db.connect(path, migrations_dir=_migrations_until(tmp_path, 14))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 14
        old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
        old.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (1, 'g1', '2026-11-01T00:00:00Z', 'white', 'win', '', ?)",
            ("2026-12-01T00:00:00Z" if analysed else None,))
        old.execute("DELETE FROM jobs")
        if queued_lenses:
            old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('lenses', '{}', 'queued')")
        old.commit()
    finally:
        old.close()
    return path


@pytest.mark.parametrize("name, analysed, queued_lenses, expected", [
    ("analysed", True, False, [("queued", "{}")]),
    ("unanalysed", False, False, []),
    ("already_queued", True, True, [("queued", "{}")]),
])
def test_0015_motifs_job(tmp_path, data_dir, name, analysed, queued_lenses, expected):
    path = _database_at_0014(tmp_path, name, analysed, queued_lenses)

    upgraded = db.connect(path, migrations_dir=_migrations_until(tmp_path, 15))
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 15
        assert [tuple(row) for row in _lenses_jobs(upgraded)] == expected
    finally:
        upgraded.close()


def _insert_mark(conn, game_id, ply, kind, orig, dest, colour):
    conn.execute("INSERT INTO annotations (game_id, ply, kind, orig, dest, colour) VALUES (?, ?, ?, ?, ?, ?)",
                 (game_id, ply, kind, orig, dest, colour))


def test_0016_annotations(tmp_path, data_dir):
    """Plan 065 M1 AC-01: a database at 0015 gets the `annotations` table; deleting a game deletes its marks."""
    path = tmp_path / "at_0015.sqlite3"
    old = db.connect(path, migrations_dir=_migrations_until(tmp_path, 15))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 15
        assert old.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'annotations'").fetchone()[0] == 0
        old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
        for game in (1, 2):
            old.execute("INSERT INTO games (id, profile_id, source_game_id, color, result, pgn)"
                        " VALUES (?, 1, ?, 'white', 'win', '')", (game, f"g{game}"))
        old.commit()
    finally:
        old.close()

    upgraded = db.connect(path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
        columns = [row[1] for row in upgraded.execute("PRAGMA table_info(annotations)").fetchall()]
        assert columns == ["game_id", "ply", "kind", "orig", "dest", "colour"]
        key = sorted((row[5], row[1]) for row in upgraded.execute("PRAGMA table_info(annotations)") if row[5])
        assert [name for _, name in key] == ["game_id", "ply", "kind", "orig", "dest"]

        # Every allowed value is taken: both kinds, the four colours, the corner squares, ply 0.
        _insert_mark(upgraded, 1, 0, "circle", "a1", "a1", "primary")
        _insert_mark(upgraded, 1, 0, "arrow", "a1", "h8", "alert")
        _insert_mark(upgraded, 1, 3, "circle", "h8", "h8", "info")
        _insert_mark(upgraded, 1, 3, "arrow", "h1", "a8", "extra")
        _insert_mark(upgraded, 2, 1, "circle", "e4", "e4", "primary")
        upgraded.commit()

        # Each broken rule is refused by the table itself.
        for broken in [
            (1, -1, "circle", "e4", "e4", "primary"),   # ply below 0
            (1, 1, "square", "e4", "e4", "primary"),    # unknown kind
            (1, 1, "circle", "e4", "e4", "green"),      # unknown colour
            (1, 1, "arrow", "e4", "e9", "primary"),     # square off the board
            (1, 1, "circle", "i4", "i4", "primary"),    # square off the board
            (1, 1, "arrow", "e4", "e4", "primary"),     # an arrow on one square
            (1, 1, "circle", "e4", "e5", "primary"),    # a circle on two squares
            (1, 0, "circle", "a1", "a1", "alert"),      # the primary key twice
            (99, 1, "circle", "e4", "e4", "primary"),   # an unknown game
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                _insert_mark(upgraded, *broken)
            upgraded.rollback()

        upgraded.execute("DELETE FROM games WHERE id = 1")
        upgraded.commit()
        assert [tuple(row) for row in upgraded.execute(
            "SELECT game_id, ply, kind, orig, dest, colour FROM annotations").fetchall()] == [
            (2, 1, "circle", "e4", "e4", "primary")]
    finally:
        upgraded.close()


def _database_at_0017(tmp_path, name, analysed, queued_lenses):
    """A database at 0017 with one game (analysed or not) and, if asked, a queued `lenses` job."""
    path = tmp_path / f"{name}.sqlite3"
    old = db.connect(path, migrations_dir=_migrations_until(tmp_path, 17))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 17
        old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
        old.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (1, 'g1', '2026-11-01T00:00:00Z', 'white', 'win', '', ?)",
            ("2026-12-01T00:00:00Z" if analysed else None,))
        old.execute("DELETE FROM jobs")
        if queued_lenses:
            old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('lenses', '{}', 'queued')")
        old.commit()
    finally:
        old.close()
    return path


@pytest.mark.parametrize("name, analysed, queued_lenses, expected", [
    ("analysed", True, False, [("queued", "{}")]),
    ("unanalysed", False, False, []),
    ("already_queued", True, True, [("queued", "{}")]),
])
def test_0018_see_tension_job(tmp_path, data_dir, name, analysed, queued_lenses, expected):
    """Plan 083 AC-06: the migration to 0018 queues one `lenses` job for analysed games, never a second."""
    path = _database_at_0017(tmp_path, name, analysed, queued_lenses)

    upgraded = db.connect(path, migrations_dir=_migrations_until(tmp_path, 18))
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 18
        assert [tuple(row) for row in _lenses_jobs(upgraded)] == expected
    finally:
        upgraded.close()


def test_0019_drill_ideas(tmp_path, data_dir):
    """Plan 087 M8: a database at 0018 gets `drill_ideas`, one row per input hash, kept with its drill."""
    path = tmp_path / "at_0018.sqlite3"
    old = db.connect(path, migrations_dir=_migrations_until(tmp_path, 18))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 18
        assert old.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'drill_ideas'").fetchone()[0] == 0
        old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
        old.execute("INSERT INTO games (id, profile_id, source_game_id, color, result, pgn)"
                    " VALUES (1, 1, 'g1', 'white', 'win', '')")
        for drill, ply in ((1, 5), (2, 7)):
            old.execute("INSERT INTO drills (id, game_id, ply, fen, best_move_uci, box, due_on, source)"
                        " VALUES (?, 1, ?, '8/8/8/8/8/8/8/8 w - - 0 1', 'e2e4', 1, '2026-12-01', 'auto')",
                        (drill, ply))
        old.commit()
    finally:
        old.close()

    upgraded = db.connect(path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]

        def insert(drill_id, input_hash, status, text):
            upgraded.execute(
                "INSERT INTO drill_ideas (drill_id, input_hash, language, model, prompt_version, status, text,"
                " created_at) VALUES (?, ?, 'en', 'claude-haiku-5-5', 1, ?, ?, '2026-12-14 10:00:00')",
                (drill_id, input_hash, status, text))

        insert(1, "h1", "ok", "The knight takes the centre.")
        insert(1, "h2", "failed_check", None)
        insert(2, "h3", "refused", None)
        upgraded.commit()
        with pytest.raises(sqlite3.IntegrityError):
            insert(2, "h1", "ok", "Same input twice.")
        with pytest.raises(sqlite3.IntegrityError):
            insert(2, "h4", "pending", None)
        upgraded.rollback()

        upgraded.execute("DELETE FROM drills WHERE id = 1")
        upgraded.commit()
        assert upgraded.execute("SELECT drill_id, input_hash FROM drill_ideas").fetchall() == [(2, "h3")]
    finally:
        upgraded.close()


def test_0020_job_recheck(tmp_path, data_dir):
    """Plan 093 M1: a database at 0019 gets the jobs' `recheck` flag, 0 on every job from before; the old
    columns of each row are kept."""
    path = tmp_path / "at_0019.sqlite3"
    old = db.connect(path, migrations_dir=_migrations_until(tmp_path, 19))
    try:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 19
        assert "recheck" not in {row[1] for row in old.execute("PRAGMA table_info(jobs)").fetchall()}
        old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('explain', '{}', 'running')")
        old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('drills', '{}', 'queued')")
        old.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('sync', '{\"profile_id\": 1}', 'done')")
        old.commit()
        columns, before = _job_rows(old)
    finally:
        old.close()

    upgraded = db.connect(path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
        assert _job_rows(upgraded, columns)[1] == before
        assert [row[0] for row in upgraded.execute("SELECT recheck FROM jobs ORDER BY id")] == [0, 0, 0]
        cursor = upgraded.execute("INSERT INTO jobs (kind, params_json) VALUES ('explain', '{}')")
        assert upgraded.execute("SELECT recheck FROM jobs WHERE id = ?", (cursor.lastrowid,)).fetchone()[0] == 0
        upgraded.execute("UPDATE jobs SET recheck = 1 WHERE id = ?", (cursor.lastrowid,))
        assert upgraded.execute("SELECT recheck FROM jobs WHERE id = ?", (cursor.lastrowid,)).fetchone()[0] == 1
    finally:
        upgraded.close()


def test_0021_note_review_hash(tmp_path, data_dir):
    """Plan 093 M3 deviation: a database at 0020 gets `note_reviews.note_hash`, NULL on every review from before;
    the old columns of each review are kept, and a database with no review upgrades too."""
    columns = ("id", "input_hash", "game_id", "ply", "category", "agrees", "language", "model", "prompt_version",
               "status", "text", "created_at")
    for with_rows in (True, False):
        folder = tmp_path / f"case_{with_rows}"
        folder.mkdir()
        path = tmp_path / f"at_0020_{with_rows}.sqlite3"
        old = db.connect(path, migrations_dir=_migrations_until(folder, 20))
        try:
            assert old.execute("PRAGMA user_version").fetchone()[0] == 20
            assert "note_hash" not in {row[1] for row in old.execute("PRAGMA table_info(note_reviews)").fetchall()}
            if with_rows:
                old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
                old.execute("INSERT INTO games (id, profile_id, source_game_id, color, result, pgn)"
                            " VALUES (1, 1, 'g1', 'white', 'win', '')")
                old.execute("INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
                            " prompt_version, status, text, created_at) VALUES ('h1', 1, 41, 'none', 1, 'en',"
                            " 'claude-haiku-5-5', 1, 'ok', 'A sound plan.', '2026-12-14T10:00:00Z')")
                old.commit()
            before = old.execute(f"SELECT {', '.join(columns)} FROM note_reviews ORDER BY id").fetchall()
        finally:
            old.close()

        upgraded = db.connect(path)
        try:
            assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
            assert upgraded.execute(f"SELECT {', '.join(columns)} FROM note_reviews ORDER BY id").fetchall() == before
            assert [row[0] for row in upgraded.execute("SELECT note_hash FROM note_reviews")] == (
                [None] if with_rows else [])
        finally:
            upgraded.close()


def test_0022_drill_idea_failures(tmp_path, data_dir):
    """Plan 093 M6 deviation: a database at 0021 gets `drill_idea_failures`, one row per drill, gone with its
    drill; a database with no drill upgrades too."""
    for with_rows in (True, False):
        folder = tmp_path / f"case_{with_rows}"
        folder.mkdir()
        path = tmp_path / f"at_0021_{with_rows}.sqlite3"
        old = db.connect(path, migrations_dir=_migrations_until(folder, 21))
        try:
            assert old.execute("PRAGMA user_version").fetchone()[0] == 21
            assert old.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'drill_idea_failures'").fetchone()[0] == 0
            if with_rows:
                old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
                old.execute("INSERT INTO games (id, profile_id, source_game_id, color, result, pgn)"
                            " VALUES (1, 1, 'g1', 'white', 'win', '')")
                for drill, ply in ((1, 5), (2, 7)):
                    old.execute("INSERT INTO drills (id, game_id, ply, fen, best_move_uci, box, due_on, source)"
                                " VALUES (?, 1, ?, '8/8/8/8/8/8/8/8 w - - 0 1', 'e2e4', 1, '2026-12-01', 'auto')",
                                (drill, ply))
                old.commit()
        finally:
            old.close()

        upgraded = db.connect(path)
        try:
            assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
            assert upgraded.execute("SELECT COUNT(*) FROM drill_idea_failures").fetchone()[0] == 0
            if not with_rows:
                continue
            for drill in (1, 2):
                upgraded.execute("INSERT INTO drill_idea_failures (drill_id, prompt_version, model)"
                                 " VALUES (?, 1, 'claude-haiku-5-5')", (drill,))
            upgraded.commit()
            assert all(row[0] for row in upgraded.execute("SELECT failed_at FROM drill_idea_failures"))
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute("INSERT INTO drill_idea_failures (drill_id, prompt_version, model)"
                                 " VALUES (1, 1, 'claude-haiku-5-5')")
            upgraded.rollback()

            upgraded.execute("DELETE FROM drills WHERE id = 1")
            upgraded.commit()
            assert [row[0] for row in upgraded.execute("SELECT drill_id FROM drill_idea_failures")] == [2]
        finally:
            upgraded.close()


def test_0023_mistake_shared_texts(tmp_path, data_dir):
    """Plan 093 M2 deviation (AC-19): a database at 0022 gets `mistake_shared_texts`, one row per mistake, gone
    with its mistake and with the explanation it points at; a database with no mistakes upgrades too."""
    for with_rows in (True, False):
        folder = tmp_path / f"case_{with_rows}"
        folder.mkdir()
        path = tmp_path / f"at_0022_{with_rows}.sqlite3"
        old = db.connect(path, migrations_dir=_migrations_until(folder, 22))
        try:
            assert old.execute("PRAGMA user_version").fetchone()[0] == 22
            assert old.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'mistake_shared_texts'").fetchone()[0] == 0
            if with_rows:
                old.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
                for game in (1, 2):
                    old.execute("INSERT INTO games (id, profile_id, source_game_id, color, result, pgn)"
                                " VALUES (?, 1, ?, 'white', 'win', '')", (game, f"g{game}"))
                for mistake, game, ply in ((1, 1, 5), (2, 2, 5), (3, 2, 7)):
                    old.execute("INSERT INTO mistakes (id, game_id, ply, lens, category, severity)"
                                " VALUES (?, ?, ?, 'tactics', 'hasty_move', 'blunder')", (mistake, game, ply))
                for explanation, ply in ((1, 5), (2, 7)):
                    old.execute("INSERT INTO explanations (id, input_hash, game_id, ply, category, language, model,"
                                " prompt_version, status, text) VALUES (?, ?, 1, ?, 'hasty_move', 'en',"
                                " 'claude-haiku-5-5', 1, 'ok', 'text')", (explanation, f"h{explanation}", ply))
                old.commit()
        finally:
            old.close()

        upgraded = db.connect(path)
        try:
            assert upgraded.execute("PRAGMA user_version").fetchone()[0] == db.migrations()[-1][0]
            assert upgraded.execute("SELECT COUNT(*) FROM mistake_shared_texts").fetchone()[0] == 0
            if not with_rows:
                continue
            upgraded.executemany("INSERT INTO mistake_shared_texts (mistake_id, explanation_id) VALUES (?, ?)",
                                 ((1, 1), (2, 1), (3, 2)))
            upgraded.commit()
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute("INSERT INTO mistake_shared_texts (mistake_id, explanation_id) VALUES (1, 2)")
            upgraded.rollback()

            upgraded.execute("DELETE FROM mistakes WHERE id = 1")
            upgraded.commit()
            assert sorted(tuple(row) for row in upgraded.execute(
                "SELECT mistake_id, explanation_id FROM mistake_shared_texts")) == [(2, 1), (3, 2)]

            upgraded.execute("DELETE FROM explanations WHERE id = 2")
            upgraded.commit()
            assert [tuple(row) for row in upgraded.execute(
                "SELECT mistake_id, explanation_id FROM mistake_shared_texts")] == [(2, 1)]
        finally:
            upgraded.close()
