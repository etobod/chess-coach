"""Plan 065 M1 (AC-02, AC-03, AC-13): the player's own arrows and circles of a game position."""

import chess
import pytest

from chess_coach import annotations, db
from chess_coach.settings import Settings

# Assumptions kept in one place (the plan fixes the names):
# - `annotations.save_marks(conn, game_id, ply, marks, settings)`, `annotations.marks_of(conn, game_id)` and
#   `annotations.MarkError`;
# - a mark is `{kind, orig, dest, colour}`; position `p` is the one after ply `p` (0 the start);
# - the game is inserted by hand, as tests/test_notes.py does: 1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5, six plies.

MOVES = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "f8c5"]


def _game(conn, analysed=True):
    conn.execute("INSERT OR IGNORE INTO profiles (source, username) VALUES ('lichess', 'alice')")
    profile_id = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
    count = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, color, result, pgn, analyzed_at, analysis_engine_key)"
        " VALUES (?, ?, 'white', 'loss', '', ?, ?)",
        (profile_id, f"g{count}", "2026-12-01T10:00:00Z" if analysed else None,
         "Stockfish 17|d18" if analysed else None),
    ).lastrowid
    board = chess.Board()
    for ply, uci in enumerate(MOVES, start=1):
        move = chess.Move.from_uci(uci)
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before) VALUES (?, ?, ?, ?, ?, ?)",
            (game_id, ply, "white" if board.turn else "black", board.san(move), uci, board.fen()),
        )
        board.push(move)
    conn.commit()
    return game_id


@pytest.fixture
def conn(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    connection = db.connect()
    yield connection
    connection.close()


def _arrow(orig, dest, colour="primary"):
    return {"kind": "arrow", "orig": orig, "dest": dest, "colour": colour}


def _circle(square, colour="primary"):
    return {"kind": "circle", "orig": square, "dest": square, "colour": colour}


def _rows(conn, game_id):
    return [tuple(row) for row in conn.execute(
        "SELECT ply, kind, orig, dest, colour FROM annotations WHERE game_id = ? ORDER BY ply, kind, orig, dest",
        (game_id,)).fetchall()]


@pytest.mark.parametrize("analysed", [True, False])
def test_save_replace_and_remove(conn, analysed):
    settings = Settings()
    game_id = _game(conn, analysed=analysed)

    stored = annotations.save_marks(conn, game_id, 3, [_circle("e5", "alert"), _arrow("g1", "f3"),
                                                       _arrow("d2", "d4", "info")], settings)

    # The stored list comes back sorted by kind, orig, dest.
    assert stored == [_arrow("d2", "d4", "info"), _arrow("g1", "f3"), _circle("e5", "alert")]
    assert _rows(conn, game_id) == [(3, "arrow", "d2", "d4", "info"), (3, "arrow", "g1", "f3", "primary"),
                                    (3, "circle", "e5", "e5", "alert")]

    # Positions 0 (the start) and the final position (after the last ply) take marks too.
    annotations.save_marks(conn, game_id, 0, [_circle("e4", "extra")], settings)
    annotations.save_marks(conn, game_id, len(MOVES), [_arrow("c5", "f2", "alert")], settings)

    # A save replaces every mark of that position and touches no other position.
    replaced = annotations.save_marks(conn, game_id, 3, [_circle("f7", "info")], settings)
    assert replaced == [_circle("f7", "info")]
    assert _rows(conn, game_id) == [(0, "circle", "e4", "e4", "extra"), (3, "circle", "f7", "f7", "info"),
                                    (6, "arrow", "c5", "f2", "alert")]

    # An empty list removes them all.
    assert annotations.save_marks(conn, game_id, 3, [], settings) == []
    assert _rows(conn, game_id) == [(0, "circle", "e4", "e4", "extra"), (6, "arrow", "c5", "f2", "alert")]


@pytest.mark.parametrize("case, ply, marks", [
    ("negative ply", -1, [_circle("e4")]),
    ("ply past the last", len(MOVES) + 1, [_circle("e4")]),
    ("unknown kind", 2, [{"kind": "square", "orig": "e4", "dest": "e4", "colour": "primary"}]),
    ("unknown colour", 2, [_circle("e4", "purple")]),
    ("square off the board", 2, [_arrow("e4", "e9")]),
    ("square not a square", 2, [_circle("i1")]),
    ("arrow on one square", 2, [_arrow("e4", "e4")]),
    ("circle on two squares", 2, [{"kind": "circle", "orig": "e4", "dest": "e5", "colour": "primary"}]),
    ("same mark twice", 2, [_arrow("e2", "e4"), _arrow("e2", "e4", "alert")]),
])
def test_refused_marks_store_nothing(conn, case, ply, marks):
    settings = Settings()
    game_id = _game(conn)
    annotations.save_marks(conn, game_id, 2, [_circle("d5", "info")], settings)
    before = _rows(conn, game_id)

    with pytest.raises(annotations.MarkError):
        annotations.save_marks(conn, game_id, ply, marks, settings)

    assert _rows(conn, game_id) == before, case


def test_unknown_game_refused(conn):
    settings = Settings()
    game_id = _game(conn)
    unknown_id = game_id + 1000

    with pytest.raises(annotations.MarkError):
        annotations.save_marks(conn, unknown_id, 1, [_circle("e4")], settings)

    assert conn.execute("SELECT COUNT(*) FROM annotations").fetchone()[0] == 0


def test_limit_from_setting(conn):
    settings = Settings()
    settings.set("notes.max_marks", 2)
    game_id = _game(conn)
    two = [_arrow("e2", "e4"), _circle("e5", "alert")]
    assert annotations.save_marks(conn, game_id, 1, two, settings) == two

    with pytest.raises(annotations.MarkError):
        annotations.save_marks(conn, game_id, 1, two + [_circle("d5", "info")], settings)

    assert _rows(conn, game_id) == [(1, "arrow", "e2", "e4", "primary"), (1, "circle", "e5", "e5", "alert")]


def test_marks_of_only_marked_plies(conn):
    settings = Settings()
    game_id = _game(conn)
    other_id = _game(conn)
    assert annotations.marks_of(conn, game_id) == {}

    annotations.save_marks(conn, game_id, 4, [_circle("c6", "extra"), _arrow("f1", "b5")], settings)
    annotations.save_marks(conn, game_id, 0, [_arrow("e2", "e4", "info")], settings)
    annotations.save_marks(conn, game_id, 2, [_circle("e5")], settings)
    annotations.save_marks(conn, game_id, 2, [], settings)
    annotations.save_marks(conn, other_id, 1, [_circle("a1")], settings)

    assert annotations.marks_of(conn, game_id) == {
        0: [_arrow("e2", "e4", "info")],
        4: [_arrow("f1", "b5"), _circle("c6", "extra")],
    }
