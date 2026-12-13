import io
import json
import sys

import chess
import chess.pgn
import httpx
import pytest

from chess_coach import analysis
from chess_coach import db as db_module
from chess_coach import games
from chess_coach.engine.evaluate import Evaluator
from chess_coach.settings import Settings
from chess_coach.sources import http, lichess

# API assumptions kept in one place (the milestone names the fields, not their keys):
# - `games.game_view(conn, game_id, settings)` returns a dict with the game
#   header and `plies`, a list with one dict per ply in game order;
# - each ply dict has the keys `san`, `uci`, `fen_before`, `fen_after`,
#   `quality`, `win_drop`, `win_after`, `eval` (the eval text: `+1.2`, `#3`,
#   `#-2`, from White's view, of the position after the move), `best_san`
#   and `lines` (the engine lines, a list);
# - "empty analysis fields" on an unanalysed game: `quality`, `win_drop` and
#   `win_after` are None, `eval` and `best_san` are None or "", `lines` is [];
# - games reach the database through the Lichess import with an
#   `httpx.MockTransport`, and analysis runs through `analysis.analyze_game`
#   with the fake engine, as in tests/test_analysis.py.

USERNAME = "alice"


# ---------------------------------------------------------------- fake engine


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


def _install_fake_engine(tmp_path, fixtures_dir, scores):
    """Write the score table and a wrapper; return the wrapper path."""
    folder = tmp_path / "fake_engine"
    folder.mkdir(parents=True, exist_ok=True)
    scores_file = folder / "scores.json"
    scores_file.write_text(json.dumps(scores), encoding="utf-8")
    count_file = folder / "go_count.txt"
    script = fixtures_dir / "fake_engine.py"

    if sys.platform == "win32":
        wrapper = folder / "fake_engine.bat"
        wrapper.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "{script}" --count "{count_file}" --scores "{scores_file}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = folder / "fake_engine.sh"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'exec "{sys.executable}" "{script}" --count "{count_file}" --scores "{scores_file}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrapper


# ------------------------------------------------------------------- game data


# mate_game.pgn: 1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. Qxf7#, 7 plies; White mates.
MATE_LINES = [
    [{"cp": 30, "pv": ["e2e4"]}],
    [{"cp": -30, "pv": ["e7e5"]}],
    [{"cp": 30, "pv": ["g1f3"]}],
    [{"cp": -30, "pv": ["g8f6"]}],
    [{"cp": 40, "pv": ["d1h5"]}],
    [{"cp": -100, "pv": ["g7g6"]}],
    [{"mate": 1, "pv": ["h5f7"]}],
]

# Fool's mate, written here by hand: 1. f3 e5 2. g4 Qh4#, 4 plies; Black mates.
BLACK_MATE_PGN = """[Event "Rated rapid game"]
[Site "https://lichess.org/fool0001"]
[Date "2026.11.22"]
[White "alice"]
[Black "zed"]
[Result "0-1"]
[Variant "Standard"]
[TimeControl "600+5"]
[Termination "Normal"]

1. f3 e5 2. g4 Qh4# 0-1
"""
BLACK_MATE_LINES = [
    [{"cp": 30, "pv": ["e2e4"]}],  # start position, same entry as MATE_LINES
    [{"cp": 60, "pv": ["e7e5"]}],
    [{"cp": -80, "pv": ["d2d4"]}],
    [{"mate": 1, "pv": ["d8h4"]}],
]

MATE_ID = "mate0001"
BLACK_MATE_ID = "fool0001"
BLUNDER_ID = "blund001"
BLUNDER_PLIES = 7


def _parse(pgn_text):
    return chess.pgn.read_game(io.StringIO(pgn_text))


def _scores_for(pgn_text, lines_per_position):
    game = _parse(pgn_text)
    board = game.board()
    moves = list(game.mainline_moves())
    assert len(lines_per_position) == len(moves)
    table = {}
    for move, lines in zip(moves, lines_per_position):
        table[_fen_key(board)] = lines
        board.push(move)
    assert board.is_checkmate()
    return table


def _lichess_game(pgn_text, game_id, created_at, status, winner):
    game = {
        "id": game_id,
        "rated": True,
        "variant": "standard",
        "speed": "rapid",
        "perf": "rapid",
        "createdAt": created_at,
        "lastMoveAt": created_at + 600000,
        "status": status,
        "players": {
            "white": {"user": {"name": USERNAME, "id": USERNAME}, "rating": 1500},
            "black": {"user": {"name": "zed", "id": "zed"}, "rating": 1500},
        },
        "clock": {"initial": 600, "increment": 5, "totalTime": 800},
        "pgn": pgn_text.strip() + "\n\n\n",
    }
    if winner:
        game["winner"] = winner
    return game


def _fake_lichess(game_list):
    def handler(request):
        if not request.url.path.startswith(f"/api/games/user/{USERNAME}"):
            return httpx.Response(404)
        selected = sorted(game_list, key=lambda g: g["createdAt"], reverse=True)
        body = "".join(json.dumps(g) + "\n" for g in selected)
        return httpx.Response(200, text=body, headers={"Content-Type": "application/x-ndjson"})

    return handler


def _setup(tmp_path, fixtures_dir, scores, game_list):
    """Settings with the fake engine, saved; a profile with the given games
    imported. Returns the settings."""
    wrapper = _install_fake_engine(tmp_path, fixtures_dir, scores)
    settings = Settings.load()
    settings.set("engine.path", str(wrapper))
    settings.set("import.time_classes", ["rapid"])
    settings.set("import.max_games", 0)
    settings.save()

    conn = db_module.connect()
    try:
        cursor = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', ?)", (USERNAME,)
        )
        conn.commit()
        profile = {"id": cursor.lastrowid, "source": "lichess", "username": USERNAME}
        client = http.PoliteClient(
            settings,
            conn,
            transport=httpx.MockTransport(_fake_lichess(game_list)),
            sleep=lambda seconds: None,
        )
        lichess.import_games(profile, conn, client, settings)
    finally:
        conn.close()
    return settings


def _game_id(conn, source_game_id):
    row = conn.execute(
        "SELECT id FROM games WHERE source_game_id = ?", (source_game_id,)
    ).fetchone()
    assert row is not None, f"game {source_game_id} was not imported"
    return row[0]


def _analyze(conn, game_id, settings):
    evaluator = Evaluator(settings, conn)
    try:
        analysis.analyze_game(game_id, evaluator, settings, conn)
    finally:
        close = getattr(evaluator, "close", None)
        if callable(close):
            close()


# ---------------------------------------------------------------------- tests


def test_final_mate_shown_for_winner(data_dir, tmp_path, fixtures_dir):
    white_pgn = (fixtures_dir / "mate_game.pgn").read_text(encoding="utf-8")
    scores = _scores_for(white_pgn, MATE_LINES)
    scores.update(_scores_for(BLACK_MATE_PGN, BLACK_MATE_LINES))
    settings = _setup(
        tmp_path,
        fixtures_dir,
        scores,
        [
            _lichess_game(white_pgn, MATE_ID, 1795100000000, "mate", "white"),
            _lichess_game(BLACK_MATE_PGN, BLACK_MATE_ID, 1795200000000, "mate", "black"),
        ],
    )

    conn = db_module.connect()
    try:
        white_id = _game_id(conn, MATE_ID)
        black_id = _game_id(conn, BLACK_MATE_ID)
        _analyze(conn, white_id, settings)
        _analyze(conn, black_id, settings)
        white_view = games.game_view(conn, white_id, settings)
        black_view = games.game_view(conn, black_id, settings)
    finally:
        conn.close()

    # 4. Qxf7#: White delivered mate, so the final eval is a White mate
    # (positive, from White's view), never the stored mate 0.
    white_final = white_view["plies"][-1]["eval"]
    assert len(white_view["plies"]) == 7
    assert white_final.startswith("#")
    assert not white_final.startswith("#-")
    assert white_final not in ("#0", "#+0")

    # 2... Qh4#: Black delivered mate, so the final eval is a Black mate.
    black_final = black_view["plies"][-1]["eval"]
    assert len(black_view["plies"]) == 4
    assert black_final.startswith("#-")
    assert black_final != "#-0"


def test_unanalysed_and_unknown(data_dir, tmp_path, fixtures_dir):
    blunder_pgn = (fixtures_dir / "blunder_game.pgn").read_text(encoding="utf-8")
    settings = _setup(
        tmp_path,
        fixtures_dir,
        {},
        [_lichess_game(blunder_pgn, BLUNDER_ID, 1795000000000, "resign", "white")],
    )

    conn = db_module.connect()
    try:
        game_id = _game_id(conn, BLUNDER_ID)
        view = games.game_view(conn, game_id, settings)
        unknown = games.game_view(conn, game_id + 1000, settings)
    finally:
        conn.close()

    # Every ply is there, with its move and positions from the stored game.
    game = _parse(blunder_pgn)
    board = game.board()
    plies = view["plies"]
    assert len(plies) == BLUNDER_PLIES
    for entry, move in zip(plies, game.mainline_moves()):
        assert entry["san"] == board.san(move)
        assert entry["uci"] == move.uci()
        assert entry["fen_before"].split()[0] == board.board_fen()
        board.push(move)
        assert entry["fen_after"].split()[0] == board.board_fen()

        # No analysis has run: every analysis field is empty.
        assert entry["quality"] is None
        assert entry["win_drop"] is None
        assert entry["win_after"] is None
        assert entry["eval"] in (None, "")
        assert entry["best_san"] in (None, "")
        assert entry["lines"] == []

    assert unknown is None


# ------------------------------------------------- K1-K4, K7 (orchestrator)

import chess as _chess

from chess_coach import db as _db
from chess_coach import games as _games
from chess_coach.settings import Settings as _Settings, SettingsError as _SettingsError


def _insert_game(conn, profile_id, source_id, *, played_at, time_class, result, color="white",
                 opening="Italian Game", player_rating=1500, opponent_rating=1500,
                 analyzed=True, qualities=()):
    """One game row with a ply per entry of `qualities` (alternating colours from White)."""
    cursor = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
        " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
        " analyzed_at, analysis_engine_key) VALUES (?, ?, ?, ?, ?, ?, '600+5', ?, ?, ?, ?, '', ?, ?)",
        (profile_id, source_id, played_at, color, result, time_class, player_rating,
         f"opp-{source_id}", opponent_rating, opening,
         "2026-12-01T00:00:00Z" if analyzed else None, "k" if analyzed else None),
    )
    game_id = cursor.lastrowid
    board = _chess.Board()
    for ply, quality in enumerate(qualities, start=1):
        move = sorted(board.legal_moves, key=lambda m: m.uci())[0]
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, quality)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (game_id, ply, "white" if board.turn == _chess.WHITE else "black", board.san(move),
             move.uci(), board.fen(), quality),
        )
        board.push(move)
    return game_id


def _three_games(conn):
    profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
    other = conn.execute("INSERT INTO profiles (source, username) VALUES ('chesscom', 'bob')").lastrowid
    old = _insert_game(conn, profile_id, "g1", played_at="2026-09-01T10:00:00Z", time_class="rapid",
                       result="win", opening="Italian Game", opponent_rating=1300)
    mid = _insert_game(conn, profile_id, "g2", played_at="2026-11-01T10:00:00Z", time_class="blitz",
                       result="loss", opening="Sicilian Defense", opponent_rating=1700)
    new = _insert_game(conn, profile_id, "g3", played_at="2026-12-01T10:00:00Z", time_class="blitz",
                       result="draw", opening="Italian Game", opponent_rating=1550)
    _insert_game(conn, other, "x1", played_at="2026-12-05T10:00:00Z", time_class="blitz", result="win")
    conn.commit()
    return profile_id, {"old": old, "mid": mid, "new": new}


def _ids(rows):
    return [row["id"] for row in rows]


def test_list_filters(data_dir):
    conn = _db.connect()
    try:
        profile_id, ids = _three_games(conn)

        def listed(**filters):
            rows, total = _games.list_games(conn, profile_id, filters, 1, 50, band=100)
            assert total == len(rows)
            return _ids(rows)

        assert listed() == [ids["new"], ids["mid"], ids["old"]]
        assert listed(time_class="blitz") == [ids["new"], ids["mid"]]
        assert listed(result="loss") == [ids["mid"]]
        assert listed(opening="Italian Game") == [ids["new"], ids["old"]]
        assert listed(since="2026-10-15") == [ids["new"], ids["mid"]]
        assert listed(strength="weaker") == [ids["old"]]
        assert listed(strength="stronger") == [ids["mid"]]
        assert listed(strength="similar") == [ids["new"]]
        assert listed(time_class="blitz", result="draw") == [ids["new"]]
        assert _games.opening_names(conn, profile_id) == ["Italian Game", "Sicilian Defense"]
    finally:
        conn.close()


def test_list_pages(data_dir):
    conn = _db.connect()
    try:
        profile_id, ids = _three_games(conn)
        rows, total = _games.list_games(conn, profile_id, {}, 1, 2, band=100)
        assert total == 3
        assert _ids(rows) == [ids["new"], ids["mid"]]
        rows, total = _games.list_games(conn, profile_id, {}, 2, 2, band=100)
        assert total == 3
        assert _ids(rows) == [ids["old"]]
    finally:
        conn.close()


def test_error_counts_and_status(data_dir):
    conn = _db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        # The player is Black: plies 2, 4, 6 are theirs.
        black = _insert_game(conn, profile_id, "b1", played_at="2026-12-01T10:00:00Z", time_class="rapid",
                             result="loss", color="black",
                             qualities=("blunder", "inaccuracy", "mistake", "inaccuracy", None, "blunder"))
        plain = _insert_game(conn, profile_id, "u1", played_at="2026-11-01T10:00:00Z", time_class="rapid",
                             result="win", analyzed=False, qualities=(None, None))
        conn.commit()
        rows, _ = _games.list_games(conn, profile_id, {}, 1, 50, band=100)
        by_id = {row["id"]: row for row in rows}
        assert (by_id[black]["inaccuracies"], by_id[black]["mistakes"], by_id[black]["blunders"]) == (2, 0, 1)
        assert by_id[black]["analysed"] is True
        assert by_id[black]["moves"] == 3
        assert by_id[plain]["analysed"] is False
        assert (by_id[plain]["inaccuracies"], by_id[plain]["mistakes"], by_id[plain]["blunders"]) == (0, 0, 0)
    finally:
        conn.close()


def test_game_view_plies_and_lines(data_dir, tmp_path, fixtures_dir):
    from test_analysis import BLUNDER_ID, BLUNDER_LINES, BLUNDER_PLIES, BLUNDER_PLY_INDEX, _analyze_game, \
        _blunder_setup, _game_id

    settings, _, _ = _blunder_setup(tmp_path, fixtures_dir)
    _analyze_game(BLUNDER_ID, settings)
    conn = _db.connect()
    try:
        view = _games.game_view(conn, _game_id(conn, BLUNDER_ID), settings)
    finally:
        conn.close()
    plies = view["plies"]
    assert len(plies) == BLUNDER_PLIES
    for current, following in zip(plies, plies[1:]):
        assert current["fen_after"] == following["fen_before"]
    blunder = plies[BLUNDER_PLY_INDEX]
    assert blunder["san"] == "Qg5"
    assert blunder["quality"] == "blunder"
    # The engine's best move before 3... Qg5 is BLUNDER_LINES[5]: g8f6, i.e. Nf6.
    assert BLUNDER_LINES[BLUNDER_PLY_INDEX][0]["pv"] == ["g8f6"]
    assert blunder["best_san"] == "Nf6"
    assert len(blunder["lines"]) == 1
    line = blunder["lines"][0]
    assert line["san"] == ["Nf6"]
    board = _chess.Board(blunder["fen_before"])
    board.push_uci("g8f6")
    assert line["fens"] == [board.fen()]
    # White's view after the blunder: White +900 -> 96.49%.
    assert blunder["win_after"] == pytest.approx(96.49, abs=0.01)
    assert blunder["eval"] == "+9.0"


def test_new_settings(data_dir):
    settings = _Settings.load()
    assert settings.get("games.page_size") == 50
    assert settings.get("games.opponent_band") == 100
    for key in ("games.page_size", "games.opponent_band"):
        with pytest.raises(_SettingsError):
            settings.set(key, 0)


def test_tablebase_win_shows_result_not_mate_distance(data_dir, tmp_path, fixtures_dir):
    from test_analysis import BLUNDER_ID, BLUNDER_PLY_INDEX, _analyze_game, _blunder_setup, _game_id
    from chess_coach.engine import tablebase

    settings, _, _ = _blunder_setup(tmp_path, fixtures_dir)
    _analyze_game(BLUNDER_ID, settings)
    conn = _db.connect()
    try:
        game_id = _game_id(conn, BLUNDER_ID)
        ply = _games.game_view(conn, game_id, settings)["plies"][BLUNDER_PLY_INDEX]
        board = _chess.Board(ply["fen_after"])
        # As the evaluator stores a tablebase win for White: mate 1 marks the winner, not a distance.
        conn.execute(
            "INSERT OR REPLACE INTO positions (fen_key, engine_key, depth, score_mate) VALUES (?, ?, 0, 1)",
            (f"{_fen_key(board)} {board.halfmove_clock}", tablebase.ENGINE_KEY),
        )
        conn.execute("UPDATE moves SET eval_after_cp = NULL, eval_after_mate = 1 WHERE game_id = ? AND ply = ?",
                     (game_id, ply["ply"]))
        conn.commit()
        view = _games.game_view(conn, game_id, settings)
    finally:
        conn.close()
    assert view["plies"][BLUNDER_PLY_INDEX]["eval"] == "1-0"




def _graph_ply(n, win_after, eval_text, quality=None):
    return {"ply": n, "color": "white" if n % 2 else "black", "san": "x", "win_after": win_after,
            "eval": eval_text, "quality": quality}


def test_graph_points():
    from chess_coach import winpct

    # Win% values come from the Lichess formula, never typed in by hand.
    even = winpct.win_pct(cp=20)
    worse = winpct.win_pct(cp=-250)
    white_mates = winpct.win_pct(mate=2)
    plies = [
        _graph_ply(1, even, "+0.2"),
        _graph_ply(2, worse, "-2.5", "blunder"),
        _graph_ply(3, worse, "-2.5", "inaccuracy"),
        _graph_ply(4, white_mates, "#2", "mistake"),
        _graph_ply(5, winpct.win_pct(mate=-1), "#-1"),
        _graph_ply(6, winpct.win_pct(mate=1), "1-0"),
        _graph_ply(7, winpct.win_pct(mate=-1), "0-1"),
        _graph_ply(8, winpct.win_pct(mate=0, mated="black"), "#"),
    ]

    points = _games.graph_points(plies)

    # One point per ply, in ply order, each on 0..100.
    assert [p["ply"] for p in points] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert all(0 <= p["win"] <= 100 for p in points)
    # A plain score keeps its win% exactly.
    assert points[0]["win"] == pytest.approx(even)
    assert points[1]["win"] == pytest.approx(worse)
    # Flagged plies carry their quality; others none.
    assert [p["quality"] for p in points] == [None, "blunder", "inaccuracy", "mistake", None, None, None, None]
    # A mate (or a decided result) is drawn at the edge: 100 when White wins, 0 when Black does.
    assert [p["win"] for p in points[3:]] == [100, 0, 100, 0, 100]
    # The formula alone would not reach the edge, so the edge is the graph's own rule.
    assert white_mates < 100

    # A ply without analysis gives no point value.
    assert _games.graph_points([_graph_ply(1, None, None)]) == [{"ply": 1, "win": None, "quality": None}]
    assert _games.graph_points([]) == []


@pytest.mark.parametrize("analyzed", [True, False])
def test_game_view_annotations(data_dir, analyzed):
    """Plan 065 M2 (AC-03): the view carries the game's stored board marks, only the plies that have marks."""
    from chess_coach import annotations

    data_dir.mkdir(parents=True, exist_ok=True)
    settings = _Settings()
    conn = _db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        game_id = _insert_game(conn, profile_id, "g1", played_at="2026-12-01T10:00:00Z", time_class="blitz",
                               result="win", analyzed=analyzed, qualities=(None,) * 4)
        conn.commit()
        assert _games.game_view(conn, game_id, settings)["annotations"] == {}

        arrow = {"kind": "arrow", "orig": "e2", "dest": "e4", "colour": "info"}
        circle = {"kind": "circle", "orig": "d5", "dest": "d5", "colour": "alert"}
        annotations.save_marks(conn, game_id, 0, [arrow], settings)
        annotations.save_marks(conn, game_id, 3, [circle], settings)

        assert _games.game_view(conn, game_id, settings)["annotations"] == {0: [arrow], 3: [circle]}
    finally:
        conn.close()
