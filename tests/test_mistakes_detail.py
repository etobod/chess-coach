import json
import shutil
import subprocess
import sys
from pathlib import Path

import chess
import pytest

from chess_coach import db
from chess_coach.lenses import dictionary
from chess_coach.lenses import mistakes
from chess_coach.settings import Settings

# Assumptions kept in one place (plan 038 M3 fixes the fields, not their shapes):
# - `mistakes.detail(conn, profile_id, settings, game_id, ply)` returns a mapping or an object; its fields are
#   read by name;
# - `last_move` and `arrow` are a (from, to) pair, or a mapping with `from` and `to`;
# - `marker` is a (square, quality) pair, or a mapping with `square` and `quality`;
# - `explanation` and `review` are mappings or objects read by `category`, `status` and `text`;
# - the data come from `tools/seed_ui_data.py` (profile lichess:alice): blund001 and mate0001 with alice as
#   White, blund002 with alice as Black; its one `ok` explanation is on a player move with a mistakes row, and
#   its one note has one `ok` review under its current hash. The review's category is changed in the row,
#   which leaves the hash as it is (as tests/web/test_game_page.py does); the review's hash is assumed not to
#   depend on the mistakes rows, so deleting the row on that ply makes it plan-only with its review still
#   current. No setting that enters a hash (`ai.model`, `ai.explanation_language`, `ui.language`) is changed.

SEED_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"


@pytest.fixture(scope="module")
def _seeded_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed") / "ui-game"
    folder.mkdir()
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(folder)], capture_output=True, text=True,
                         timeout=300)
    assert run.returncode == 0, run.stderr
    return folder


@pytest.fixture
def conn(_seeded_template, tmp_path, monkeypatch):
    folder = tmp_path / "data"
    shutil.copytree(_seeded_template, folder)
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    connection = db.connect()
    yield connection
    connection.close()


# ------------------------------------------------------------ helpers


def _settings(api_key="sk-test"):
    settings = Settings.load()
    settings.set("ai.api_key", api_key)
    settings.set("ai.monthly_budget_usd", 100.0)
    return settings


def _profile_id(conn):
    return conn.execute("SELECT id FROM profiles WHERE source = 'lichess' AND username = 'alice'").fetchone()[0]


def _game_id(conn, source_id):
    row = conn.execute("SELECT id FROM games WHERE source_game_id LIKE ?", (f"%{source_id}%",)).fetchone()
    assert row is not None, f"the seed has no game {source_id}"
    return row[0]


def _detail(conn, game_id, ply, settings=None, profile_id=None):
    return mistakes.detail(conn, _profile_id(conn) if profile_id is None else profile_id,
                           settings or _settings(), game_id, ply)


def _field(obj, name):
    if isinstance(obj, dict):
        return obj[name]
    return getattr(obj, name)


def _pair(value, first, second):
    if value is None:
        return None
    if isinstance(value, dict):
        return (value[first], value[second])
    if isinstance(value, (tuple, list)):
        return tuple(value)
    return (getattr(value, first), getattr(value, second))


def _set_row(conn, game_id, ply, category, details=None):
    """Replaces the mistakes row of a ply."""
    conn.execute("DELETE FROM mistakes WHERE game_id = ? AND ply = ?", (game_id, ply))
    conn.execute(
        "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, ?, ?, ?, ?)",
        (game_id, ply, dictionary.CATEGORIES.get(category), category, "mistake",
         json.dumps(details or {"phase": "opening"})),
    )
    conn.commit()


def _hand_game(conn, profile_id, source_id, analysed):
    """A one-move game (1. e4 by the player, White) with a mistakes row on ply 1."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, opponent_name, pgn,"
        " analyzed_at, analysis_engine_key) VALUES (?, ?, '2026-12-01T12:00:00Z', 'white', 'loss', 'rapid',"
        " 'opp', '', ?, ?)",
        (profile_id, source_id, "2026-12-05T00:00:00Z" if analysed else None, "e" if analysed else None),
    ).lastrowid
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, best_move_uci, win_drop, time_spent, quality)"
        " VALUES (?, 1, 'white', 'e4', 'e2e4', ?, 'd2d4', 30.0, 4.0, 'blunder')",
        (game_id, chess.STARTING_FEN),
    )
    conn.commit()
    _set_row(conn, game_id, 1, "hasty_move")
    return game_id


# ------------------------------------------------------------ K1


def test_detail_board(conn):
    game_id = _game_id(conn, "blund001")  # alice is White: ply 1 is 1. e4, ply 3 is 2. Nf3
    fen_before, uci = conn.execute("SELECT fen_before, uci FROM moves WHERE game_id = ? AND ply = 1",
                                   (game_id,)).fetchone()
    assert uci == "e2e4"
    conn.execute("UPDATE moves SET best_move_uci = 'd2d4', quality = 'blunder' WHERE game_id = ? AND ply = 1",
                 (game_id,))
    conn.commit()
    _set_row(conn, game_id, 1, "hasty_move")

    detail = _detail(conn, game_id, 1)

    after = chess.Board(fen_before)
    after.push_uci("e2e4")
    assert _field(detail, "fen") == after.fen()
    assert _pair(_field(detail, "last_move"), "from", "to") == ("e2", "e4")
    assert _pair(_field(detail, "arrow"), "from", "to") == ("d2", "d4")
    assert _pair(_field(detail, "marker"), "square", "quality") == ("e4", "blunder")
    assert _field(detail, "game_href") == f"/games/{game_id}?ply=1"

    # The best move is the played move: no arrow.
    played = conn.execute("SELECT uci FROM moves WHERE game_id = ? AND ply = 3", (game_id,)).fetchone()[0]
    conn.execute("UPDATE moves SET best_move_uci = ?, quality = 'mistake' WHERE game_id = ? AND ply = 3",
                 (played, game_id))
    conn.commit()
    _set_row(conn, game_id, 3, "hasty_move")

    same = _detail(conn, game_id, 3)
    assert same is not None
    assert _field(same, "arrow") is None


# ------------------------------------------------------------ K2


def test_detail_unknown(conn):
    profile_id = _profile_id(conn)
    game_id = _game_id(conn, "blund002")  # alice is Black: ply 5 (3. Bc4) is the opponent's

    # The opponent's ply.
    assert _detail(conn, game_id, 5) is None
    # A ply beyond the game.
    last = conn.execute("SELECT MAX(ply) FROM moves WHERE game_id = ?", (game_id,)).fetchone()[0]
    assert _detail(conn, game_id, last + 10) is None

    # Another profile's analysed game, asked for as alice.
    other_profile = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'bob')").lastrowid
    conn.commit()
    foreign = _hand_game(conn, other_profile, "foreign1", analysed=True)
    assert _detail(conn, foreign, 1, profile_id=profile_id) is None

    # An unanalysed game of alice, even with a mistakes row.
    raw = _hand_game(conn, profile_id, "raw00001", analysed=False)
    assert _detail(conn, raw, 1, profile_id=profile_id) is None


# ------------------------------------------------------------ K3


def test_detail_explanation(conn):
    # The stored `ok` explanation under the current hash, with its ply's rule category.
    row = conn.execute(
        "SELECT e.game_id, e.ply, e.text, mk.category FROM explanations e"
        " JOIN mistakes mk ON mk.game_id = e.game_id AND mk.ply = e.ply"
        " WHERE e.status = 'ok' ORDER BY e.id LIMIT 1"
    ).fetchone()
    assert row is not None, "the seed holds no ok explanation with a mistakes row"
    game_id, ply, text, category = row
    assert text

    explained = _detail(conn, game_id, ply)
    explanation = _field(explained, "explanation")
    assert (_field(explanation, "category"), _field(explanation, "status"), _field(explanation, "text")) == (
        category, "ok", text)
    # A ply with a mistakes row has no review.
    assert _field(explained, "review") is None

    # None stored, no API key.
    conn.execute("DELETE FROM explanations")
    conn.commit()
    waiting = _field(_detail(conn, game_id, ply, settings=_settings(api_key="")), "explanation")
    assert _field(waiting, "status") == "no_key"
    assert _field(waiting, "text") is None

    # A game-level wasted_win row on a player ply with no quality.
    unbadged_game = _game_id(conn, "mate0001")  # alice is White: ply 3 is 2. Bc4
    conn.execute("UPDATE moves SET quality = NULL WHERE game_id = ? AND ply = 3", (unbadged_game,))
    conn.commit()
    _set_row(conn, unbadged_game, 3, "wasted_win", {"phase": "opening", "move_category": None})
    unbadged = _detail(conn, unbadged_game, 3)
    assert unbadged is not None
    assert _field(unbadged, "explanation") is None

    # A plan-only ply: the seeded note's ok review, made an aimless_plan review, on a ply with no mistakes row.
    review_row = conn.execute(
        "SELECT r.id, r.game_id, r.ply, r.text FROM note_reviews r"
        " JOIN notes n ON n.game_id = r.game_id AND n.ply = r.ply"
        " WHERE r.status = 'ok' ORDER BY r.id LIMIT 1"
    ).fetchone()
    assert review_row is not None, "the seed holds no ok review of a stored note"
    review_id, note_game, note_ply, review_text = review_row
    assert review_text
    conn.execute(
        "UPDATE note_reviews SET category = 'aimless_plan', agrees = 0, created_at = ("
        " SELECT MAX(n.updated_at, note_reviews.created_at) FROM notes n"
        " WHERE n.game_id = note_reviews.game_id AND n.ply = note_reviews.ply) WHERE id = ?",
        (review_id,),
    )
    conn.execute("DELETE FROM mistakes WHERE game_id = ? AND ply = ?", (note_game, note_ply))
    conn.commit()

    plan_only = _detail(conn, note_game, note_ply)
    assert _field(plan_only, "explanation") is None
    review = _field(plan_only, "review")
    assert (_field(review, "status"), _field(review, "category"), _field(review, "text")) == (
        "ok", "aimless_plan", review_text)
