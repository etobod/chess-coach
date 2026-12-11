"""Plan 029 M2: storing a plan note on a key moment."""

import chess
import pytest

from chess_coach import db, notes
from chess_coach.settings import Settings

# The player (White) plays 1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5; all in the opening, so the
# key moments are the swings only: 2. Nf3 (ply 3, a blunder) and 3. Bc4 (ply 5, an
# inaccuracy). 1. e4 (ply 1) is no key moment.
MOVES = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "f8c5"]
DROPS = {3: (35.0, "blunder"), 5: (12.0, "inaccuracy")}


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
        drop, quality = DROPS.get(ply, (0.0, None))
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (game_id, ply, "white" if board.turn else "black", board.san(move), uci, board.fen(),
             60.0 if analysed else None, 60.0 - drop if analysed else None, drop if analysed else None,
             quality if analysed else None),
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


def _rows(conn, game_id):
    return conn.execute("SELECT ply, text, updated_at FROM notes WHERE game_id = ? ORDER BY ply",
                        (game_id,)).fetchall()


def _reason(error):
    return error.value.reason


def test_save_replace_delete(conn):
    settings = Settings()
    game_id = _game(conn)

    notes.save_note(conn, game_id, 3, "  Develop and castle short.\n", settings)
    assert notes.notes_of(conn, game_id) == {3: "Develop and castle short."}

    conn.execute("UPDATE notes SET updated_at = '2000-01-01T00:00:00Z'")
    conn.commit()
    notes.save_note(conn, game_id, 3, "Attack f7 with the bishop.", settings)
    rows = _rows(conn, game_id)
    assert [(ply, text) for ply, text, _ in rows] == [(3, "Attack f7 with the bishop.")]
    assert rows[0][2] > "2000-01-01T00:00:00Z"

    notes.save_note(conn, game_id, 5, "x" * settings.get("notes.max_chars"), settings)
    assert notes.notes_of(conn, game_id) == {3: "Attack f7 with the bishop.",
                                             5: "x" * settings.get("notes.max_chars")}

    notes.save_note(conn, game_id, 3, "   ", settings)
    assert notes.notes_of(conn, game_id) == {5: "x" * settings.get("notes.max_chars")}
    notes.save_note(conn, game_id, 5, "", settings)
    assert notes.notes_of(conn, game_id) == {}
    assert _rows(conn, game_id) == []


def test_refused(conn):
    settings = Settings()
    settings.set("notes.max_chars", 50)
    game_id = _game(conn)
    unanalysed = _game(conn, analysed=False)

    with pytest.raises(notes.NoteError) as error:
        notes.save_note(conn, game_id, 3, "y" * 51, settings)
    assert _reason(error) == "too_long"

    with pytest.raises(notes.NoteError) as error:
        notes.save_note(conn, game_id, 1, "I opened with e4.", settings)
    assert _reason(error) == "not_key_moment"

    with pytest.raises(notes.NoteError) as error:
        notes.save_note(conn, unanalysed, 3, "A plan.", settings)
    assert _reason(error) == "not_analysed"

    assert notes.notes_of(conn, game_id) == {}
    assert notes.notes_of(conn, unanalysed) == {}
    assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 0


def test_note_survives_key_moment_change(conn):
    settings = Settings()
    game_id = _game(conn)
    notes.save_note(conn, game_id, 5, "Pin the knight.", settings)

    # Ply 5 dropped 12 pp: with a 20 pp threshold it is no longer a key moment.
    settings.set("notes.min_swing_pct", 20)
    assert [m["ply"] for m in notes.game_key_moments(conn, game_id, settings)] == [3]
    assert notes.notes_of(conn, game_id) == {5: "Pin the knight."}

    notes.save_note(conn, game_id, 5, "Pin the knight on f6.", settings)
    assert notes.notes_of(conn, game_id) == {5: "Pin the knight on f6."}

    # Another ply without a note is still refused.
    with pytest.raises(notes.NoteError) as error:
        notes.save_note(conn, game_id, 1, "e4 first.", settings)
    assert _reason(error) == "not_key_moment"

    notes.save_note(conn, game_id, 5, "", settings)
    assert notes.notes_of(conn, game_id) == {}
