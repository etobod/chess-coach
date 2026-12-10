import pytest

from chess_coach import db, profiles


# API assumptions kept in one place (the milestone fixes only the signatures):
# - `add_profile(source, username)` and `remove_profile(id, delete_games)` open
#   the database of the data folder themselves;
# - a refusal is an exception (its class is not fixed by the milestone);
# - sources are named `chesscom` and `lichess`, as in `--profile chesscom:<nick>`.
# Results are read straight from the `profiles`, `games` and `moves` tables.


def _profile_rows():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT id, source, username FROM profiles").fetchall()
        return [tuple(row) for row in rows]
    finally:
        conn.close()


def _profile_id(source, username):
    matches = [
        row[0]
        for row in _profile_rows()
        if row[1] == source and row[2].lower() == username.lower()
    ]
    assert len(matches) == 1, _profile_rows()
    return matches[0]


def _insert_move(conn, game_id):
    """Insert one move row, filling every required column of `moves`."""
    fk_column = next(
        row[3]
        for row in conn.execute("PRAGMA foreign_key_list(moves)").fetchall()
        if row[2] == "games"
    )
    columns = {fk_column: game_id}
    for cid, name, col_type, notnull, default, pk in conn.execute(
        "PRAGMA table_info(moves)"
    ).fetchall():
        if name in columns or not notnull or default is not None:
            continue
        kind = (col_type or "").upper()
        if name == "color":
            columns[name] = "white"
        elif "INT" in kind:
            columns[name] = 1
        elif "REAL" in kind or "FLOA" in kind or "DOUB" in kind:
            columns[name] = 0.0
        else:
            columns[name] = "x"
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    conn.execute(f"INSERT INTO moves ({names}) VALUES ({marks})", list(columns.values()))


def _add_game_with_move(profile_id, source_game_id):
    conn = db.connect()
    try:
        cursor = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, pgn) VALUES (?, ?, ?)",
            (profile_id, source_game_id, "1. e4 *"),
        )
        _insert_move(conn, cursor.lastrowid)
        conn.commit()
    finally:
        conn.close()


def _count(sql, *params):
    conn = db.connect()
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def test_profile_per_source(data_dir):
    profiles.add_profile("chesscom", "Hikaru")

    # The same nick on the same source, in another case, is refused.
    with pytest.raises(Exception):
        profiles.add_profile("chesscom", "hikaru")

    # The same nick on Lichess is a separate profile.
    profiles.add_profile("lichess", "Hikaru")

    rows = _profile_rows()
    assert len(rows) == 2
    assert sorted((source, username.lower()) for _, source, username in rows) == [
        ("chesscom", "hikaru"),
        ("lichess", "hikaru"),
    ]


def test_remove_profile(data_dir):
    profiles.add_profile("chesscom", "alice")
    profiles.add_profile("lichess", "bob")
    alice = _profile_id("chesscom", "alice")
    bob = _profile_id("lichess", "bob")
    _add_game_with_move(alice, "alice-game-1")
    _add_game_with_move(alice, "alice-game-2")
    _add_game_with_move(bob, "bob-game-1")

    # Without delete_games the profile is refused while it has games.
    with pytest.raises(Exception):
        profiles.remove_profile(alice, False)

    assert _profile_id("chesscom", "alice") == alice
    assert _count("SELECT COUNT(*) FROM games WHERE profile_id = ?", alice) == 2
    assert _count("SELECT COUNT(*) FROM moves") == 3

    # With delete_games the profile, its games and their moves are gone.
    profiles.remove_profile(alice, True)

    assert [row for row in _profile_rows() if row[0] == alice] == []
    assert _count("SELECT COUNT(*) FROM games WHERE profile_id = ?", alice) == 0
    # Only bob's game and its one move are left.
    assert _count("SELECT COUNT(*) FROM games") == 1
    assert _count("SELECT COUNT(*) FROM games WHERE profile_id = ?", bob) == 1
    assert _count("SELECT COUNT(*) FROM moves") == 1
