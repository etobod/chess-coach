import io
import json
import sys
from pathlib import Path

import chess
import chess.pgn
import httpx

from chess_coach import analysis
from chess_coach import db as db_module
from chess_coach.engine.evaluate import Evaluator
from chess_coach.settings import Settings
from chess_coach.sources import http, lichess

# API assumptions kept in one place (the criterion does not fix them):
# - games reach the database through the Lichess import (`lichess.import_games`
#   with an `httpx.MockTransport`), as in tests/test_analysis.py;
# - the fake engine is started through `engine.path`; `Evaluator(settings, conn)`
#   takes a `db.connect()` connection; `analysis.analyze_game(game_id, evaluator,
#   settings, db)` analyses one game, as in tests/test_analysis.py;
# - a `mistakes` row names its game through `game_id` and its move either
#   through a `ply` column (`moves.ply`, 1-based, so 3...Qg5 is ply 6) or
#   through a `move_id` column pointing at `moves.id`;
# - `details_json` is JSON text; the reply line is a list of UCI moves (or a
#   space-separated UCI string) whose first move is `f3g5`.

USERNAME = "alice"
OPPONENT = "zed"
QG5_PLY = 6  # 3... Qg5, moves.ply is 1-based
REPLY = "f3g5"

_SEED_SCORES = json.loads(
    (Path(__file__).parent / "fixtures" / "seed_scores.json").read_text(encoding="utf-8")
)


# ---------------------------------------------------------------- fake engine


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


def _install_fake_engine(tmp_path, fixtures_dir, scores):
    """Write the score table and a wrapper script; return the wrapper path."""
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


def _read_game(fixtures_dir, name):
    text = (fixtures_dir / name).read_text(encoding="utf-8")
    return text, chess.pgn.read_game(io.StringIO(text))


def _scores(fixtures_dir, name):
    """The fake-engine table for a fixture game, from seed_scores.json."""
    _, game = _read_game(fixtures_dir, name)
    entry = _SEED_SCORES[name]
    board = game.board()
    moves = list(game.mainline_moves())
    assert len(entry["lines"]) == len(moves)
    table = {}
    for move, lines in zip(moves, entry["lines"]):
        table[_fen_key(board)] = lines
        board.push(move)
    table[_fen_key(board)] = entry["final"]
    return table


def _close(evaluator):
    close = getattr(evaluator, "close", None)
    if callable(close):
        close()


# --------------------------------------------------------- importing the games


def _lichess_game(fixtures_dir, name, game_id, created_at, player_color):
    pgn, _ = _read_game(fixtures_dir, name)
    player = {"user": {"name": USERNAME, "id": USERNAME}, "rating": 1500}
    opponent = {"user": {"name": OPPONENT, "id": OPPONENT}, "rating": 1500}
    players = (
        {"white": player, "black": opponent}
        if player_color == "white"
        else {"white": opponent, "black": player}
    )
    return {
        "id": game_id,
        "rated": True,
        "variant": "standard",
        "speed": "rapid",
        "perf": "rapid",
        "createdAt": created_at,
        "lastMoveAt": created_at + 600000,
        "status": "resign",
        "winner": "white",
        "players": players,
        "clock": {"initial": 600, "increment": 5, "totalTime": 800},
        "pgn": pgn.strip() + "\n\n\n",
    }


def _fake_lichess(games):
    def handler(request):
        if not request.url.path.startswith(f"/api/games/user/{USERNAME}"):
            return httpx.Response(404)
        params = request.url.params
        selected = list(games)
        perf = params.get("perfType")
        if perf:
            selected = [g for g in selected if g["perf"] in perf.split(",")]
        if params.get("since") is not None:
            selected = [g for g in selected if g["createdAt"] >= int(params["since"])]
        if params.get("until") is not None:
            selected = [g for g in selected if g["createdAt"] <= int(params["until"])]
        selected.sort(key=lambda g: g["createdAt"], reverse=True)
        if params.get("max") is not None:
            selected = selected[: int(params["max"])]
        body = "".join(json.dumps(g) + "\n" for g in selected)
        return httpx.Response(200, text=body, headers={"Content-Type": "application/x-ndjson"})

    return handler


def _setup(tmp_path, fixtures_dir, scores, games):
    """Settings with the fake engine, saved; a profile with the games imported."""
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
            transport=httpx.MockTransport(_fake_lichess(games)),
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


def _analyze_game(source_game_id, settings):
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        analysis.analyze_game(_game_id(conn, source_game_id), evaluator, settings, conn)
    finally:
        _close(evaluator)
        conn.close()


# ------------------------------------------------------------- reading mistakes


def _mistakes_at_ply(conn, game_id, ply):
    """The details_json of every mistakes row of the game at the given ply."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(mistakes)").fetchall()}
    assert "details_json" in columns, sorted(columns)
    if "ply" in columns:
        rows = conn.execute(
            "SELECT details_json FROM mistakes WHERE game_id = ? AND ply = ?", (game_id, ply)
        ).fetchall()
    elif "move_id" in columns:
        rows = conn.execute(
            "SELECT mk.details_json FROM mistakes mk JOIN moves m ON m.id = mk.move_id"
            " WHERE m.game_id = ? AND m.ply = ?",
            (game_id, ply),
        ).fetchall()
    else:
        raise AssertionError(f"mistakes names its move by neither ply nor move_id: {sorted(columns)}")
    return [row[0] for row in rows]


def _holds_reply_line(value, first_move):
    """True when the JSON value holds a UCI line starting with `first_move`."""
    if isinstance(value, str):
        tokens = value.split()
        return bool(tokens) and tokens[0] == first_move
    if isinstance(value, list):
        if value and value[0] == first_move:
            return True
        return any(_holds_reply_line(item, first_move) for item in value)
    if isinstance(value, dict):
        return any(_holds_reply_line(item, first_move) for item in value.values())
    return False


# ---------------------------------------------------------------------- tests


BLACK_ID = "blund002"  # black_blunder_game.pgn: alice is Black, 3...Qg5 is hers
WHITE_ID = "blund001"  # blunder_game.pgn: alice is White, 3...Qg5 is the opponent's


def test_analysis_writes_mistakes(data_dir, tmp_path, fixtures_dir):
    games = [
        _lichess_game(fixtures_dir, "black_blunder_game.pgn", BLACK_ID, 1795200000000, "black"),
        _lichess_game(fixtures_dir, "blunder_game.pgn", WHITE_ID, 1795000000000, "white"),
    ]
    # Both games have the same moves, so one score table serves both.
    scores = _scores(fixtures_dir, "black_blunder_game.pgn")
    assert scores == _scores(fixtures_dir, "blunder_game.pgn")
    settings = _setup(tmp_path, fixtures_dir, scores, games)

    _analyze_game(BLACK_ID, settings)
    _analyze_game(WHITE_ID, settings)

    conn = db_module.connect()
    try:
        black_id = _game_id(conn, BLACK_ID)
        white_id = _game_id(conn, WHITE_ID)
        black_analyzed_at = conn.execute(
            "SELECT analyzed_at FROM games WHERE id = ?", (black_id,)
        ).fetchone()[0]
        black_details = _mistakes_at_ply(conn, black_id, QG5_PLY)
        white_details = _mistakes_at_ply(conn, white_id, QG5_PLY)
    finally:
        conn.close()

    # The player's own blunder: one row, and the game is marked analysed.
    assert black_analyzed_at is not None
    assert len(black_details) == 1, black_details
    assert black_details[0] is not None
    # The engine's reply to 3...Qg5 is 4. Nxg5 (f3g5): read through the
    # evaluator's engine key, that line is in the row's details.
    assert _holds_reply_line(json.loads(black_details[0]), REPLY), black_details[0]

    # The opponent's blunder: no row for it.
    assert white_details == []


# ------------------------------------------------- hand-made games (K1-K4)

import json as _json

import chess as _chess
import pytest as _pytest

from chess_coach import db as _db
from chess_coach.lenses import facts as _facts
from chess_coach.lenses import run as _run
from chess_coach.lenses.base import Candidate
from chess_coach.settings import Settings as _Settings

START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
# Full material with queens, past the opening by move number.
MIDDLE_W21 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 21"
MIDDLE_B21 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 21"
MIDDLE_W22 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 22"
# Rook and pawn against a king: 5 points of non-pawn material.
ROOK_END_W41 = "8/5k2/8/8/8/8/R4PK1/8 w - - 0 41"


def _move(ply, color, fen, uci, win_before=None, win_drop=None, quality=None, time_spent=None, tension=0):
    board = _chess.Board(fen)
    return {
        "ply": ply, "color": color, "san": board.san(_chess.Move.from_uci(uci)), "uci": uci, "fen_before": fen,
        "time_spent": time_spent, "tension": tension, "win_before": win_before,
        "win_after": None if win_before is None else win_before - (win_drop or 0),
        "win_drop": win_drop, "quality": quality,
    }


# Alice is White. Ply 41 a middlegame blunder, 42 an opponent blunder, 43 a middlegame
# inaccuracy, 81 an endgame mistake; ply 1 an opening move without a quality.
GAME_MOVES = [
    _move(1, "white", START, "e2e4", 50.0, 0.0, None),
    _move(41, "white", MIDDLE_W21, "g1f3", 60.0, 35.0, "blunder"),
    _move(42, "black", MIDDLE_B21, "g8f6", 70.0, 40.0, "blunder"),
    _move(43, "white", MIDDLE_W22, "b1c3", 55.0, 12.0, "inaccuracy"),
    _move(81, "white", ROOK_END_W41, "a2a7", 60.0, 25.0, "mistake"),
]


def _insert_game(conn, moves, color="white", result="loss", source_game_id="hand001"):
    profile = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()
    if profile is None:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
    else:
        profile_id = profile[0]
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, color, result, player_rating, opponent_rating, pgn)"
        " VALUES (?, ?, ?, ?, 1500, 1480, '')",
        (profile_id, source_game_id, color, result),
    ).lastrowid
    for move in moves:
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, time_spent, tension, win_before,"
            " win_after, win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (game_id, move["ply"], move["color"], move["san"], move["uci"], move["fen_before"],
             move["time_spent"], move["tension"], move["win_before"], move["win_after"], move["win_drop"],
             move["quality"]),
        )
    conn.commit()
    return game_id


def _rows(conn, game_id):
    return [
        (ply, lens, category, severity, _json.loads(details))
        for ply, lens, category, severity, details in conn.execute(
            "SELECT ply, lens, category, severity, details_json FROM mistakes WHERE game_id = ? ORDER BY ply",
            (game_id,),
        ).fetchall()
    ]


@_pytest.fixture
def conn(data_dir):
    connection = _db.connect()
    yield connection
    connection.close()


def test_phase():
    settings = _Settings()
    opening_end = _chess.Board("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 12")
    assert _facts.phase(opening_end, 24, settings) == "opening"  # 12... is still move 12
    after_opening = _chess.Board("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 13")
    assert _facts.phase(after_opening, 25, settings) == "middlegame"

    settings.set("thresholds.opening_move_number", 10)
    assert _facts.phase(_chess.Board(MIDDLE_W21), 19, settings) == "opening"  # move 10
    assert _facts.phase(_chess.Board(MIDDLE_W21), 21, settings) == "middlegame"  # move 11

    settings = _Settings()
    # Rook and bishop against a rook: 13 points, at the limit.
    assert _facts.phase(_chess.Board("3rk3/8/8/8/8/8/8/2B1K2R w - - 0 30"), 59, settings) == "endgame"
    # Rook and bishop against rook and knight: 16 points.
    assert _facts.phase(_chess.Board("3rkn2/8/8/8/8/8/8/2B1K2R w - - 0 30"), 59, settings) == "middlegame"
    settings.set("thresholds.endgame_max_non_pawn_material", 16)
    assert _facts.phase(_chess.Board("3rkn2/8/8/8/8/8/8/2B1K2R w - - 0 30"), 59, settings) == "endgame"

    queen_ending = _chess.Board("4k3/8/8/8/8/8/8/Q3K3 w - - 0 40")
    settings = _Settings()
    assert _facts.phase(queen_ending, 79, settings) == "middlegame"
    settings.set("thresholds.endgame_no_queens", False)
    assert _facts.phase(queen_ending, 79, settings) == "endgame"
    # The opening comes first: an early ending by material is still the opening.
    assert _facts.phase(_chess.Board("4k3/8/8/8/8/8/8/R3K3 w - - 0 5"), 9, settings) == "opening"


def test_other_categories(conn):
    game_id = _insert_game(conn, GAME_MOVES)
    settings = _Settings()

    _run.run_lenses(conn, game_id, settings, "test-engine")
    rows = _rows(conn, game_id)
    assert [(ply, lens, category, severity) for ply, lens, category, severity, _ in rows] == [
        (41, "other", "other_middlegame", "blunder"),
        (81, "other", "other_endgame", "mistake"),
    ]
    details = rows[0][4]
    assert details["win_drop"] == _pytest.approx(35.0)
    assert details["phase"] == "middlegame"
    assert details["player_rating"] == 1500
    assert details["opponent_rating"] == 1480
    assert details["best_line"] == [] and details["reply_line"] == []
    assert rows[1][4]["phase"] == "endgame"

    settings.set("lenses.min_quality", "inaccuracy")
    _run.run_lenses(conn, game_id, settings, "test-engine")
    assert [(ply, category, severity) for ply, _, category, severity, _ in _rows(conn, game_id)] == [
        (41, "other_middlegame", "blunder"),
        (43, "other_middlegame", "inaccuracy"),
        (81, "other_endgame", "mistake"),
    ]


def test_one_category_per_ply(conn):
    game_id = _insert_game(conn, GAME_MOVES)
    settings = _Settings()

    def fake_lens(facts, settings):
        return [
            Candidate(ply=41, lens="tactics", category="missed_own_chance", details={"why": "own"}),
            Candidate(ply=41, lens="tactics", category="hasty_move", details={"why": "fast"}),
            Candidate(ply=81, lens="endgames", category="passive_king", details={}),
            Candidate(ply=81, lens="endgames", category="wasted_win", details={"peak": 2.5}),
            Candidate(ply=1, lens="opening", category="bad_opening", details={}),
        ]

    _run.run_lenses(conn, game_id, settings, "test-engine", lenses=[fake_lens])
    rows = {ply: (lens, category, severity, details) for ply, lens, category, severity, details in _rows(conn, game_id)}
    assert sorted(rows) == [1, 41, 81]
    assert rows[41][:3] == ("tactics", "hasty_move", "blunder")
    assert rows[41][3]["why"] == "fast"
    assert rows[81][:3] == ("endgames", "wasted_win", "mistake")
    assert rows[81][3]["move_category"] == "passive_king"
    assert rows[81][3]["peak"] == 2.5
    assert rows[1][:3] == ("opening", "bad_opening", "game")


def test_rerun_and_quality(conn):
    game_id = _insert_game(conn, GAME_MOVES)
    settings = _Settings()
    settings.set("lenses.min_quality", "inaccuracy")

    _run.run_lenses(conn, game_id, settings, "test-engine")
    first = _rows(conn, game_id)
    _run.run_lenses(conn, game_id, settings, "test-engine")
    assert _rows(conn, game_id) == first
    # Ply 42 is the opponent's blunder: never a row.
    assert 42 not in [row[0] for row in first]
    assert len(first) == 3

    settings.set("lenses.min_quality", "mistake")
    settings.set("thresholds.mistake_pp", 26)
    _run.run_lenses(conn, game_id, settings, "test-engine")
    quality = conn.execute("SELECT quality FROM moves WHERE game_id = ? AND ply = 81", (game_id,)).fetchone()[0]
    assert quality == "inaccuracy"
    assert [row[0] for row in _rows(conn, game_id)] == [41]


# ------------------------------------------------- plan 060: motif tags on every row (AC-04, AC-05)

from chess_coach.engine.evaluate import fen_key as _fen_key_of
from chess_coach.lenses import motifs as _motifs

FORK = "q3k3/8/8/1N6/8/8/8/4K3 w - - 0 30"
BACK_RANK = "6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 31"
SKEWER = "4q3/8/8/4k3/8/8/8/R5K1 w - - 0 32"
PIN = "6k1/8/4n3/8/8/1B6/8/4K3 w - - 0 33"
MIDDLE_W34 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 34"

# (move, best line, reply line); the lines are stored under the engine key, an empty one is not stored.
MOTIF_PLIES = [
    # A move row (the fake lens names it): the best move forks, the reply is any legal move.
    (_move(59, "white", FORK, "e1d2", 60.0, 35.0, "blunder"), ["b5c7", "e8d8"], ["a8a2"]),
    # An "other" row: the best move mates; no reply line.
    (_move(61, "white", BACK_RANK, "g1f1", 60.0, 25.0, "mistake"), ["a1a8"], []),
    # A game-level row: the best move skewers; the reply's first move is not legal after the move.
    (_move(63, "white", SKEWER, "g1g2", 60.0, 25.0, "mistake"), ["a1e1"], ["a1a2"]),
    # An "other" row whose best move is the move played.
    (_move(65, "white", PIN, "b3c4", 60.0, 25.0, "mistake"), ["b3c4"], ["g8f7"]),
    # An "other" row with an illegal best move and a reply that does not parse.
    (_move(67, "white", MIDDLE_W34, "g1f3", 60.0, 25.0, "mistake"), ["e2e4"], ["e9e9"]),
]


def _motif_game(conn):
    game_id = _insert_game(conn, [move for move, _, _ in MOTIF_PLIES], source_game_id="motif001")
    for move, best, reply in MOTIF_PLIES:
        board = _chess.Board(move["fen_before"])
        for position, line in ((board, best), (_after(board, move["uci"]), reply)):
            if line:
                conn.execute(
                    "INSERT OR REPLACE INTO positions (fen_key, engine_key, depth, pv_uci) VALUES (?, ?, 20, ?)",
                    (_fen_key_of(position), "test-engine", _json.dumps([line])))
    conn.commit()
    return game_id


def _after(board, uci):
    after = board.copy()
    after.push_uci(uci)
    return after


def _motif_lens(facts, settings):
    return [
        Candidate(ply=59, lens="tactics", category="hasty_move", details={}),
        Candidate(ply=63, lens="endgames", category="wasted_win", details={}),
    ]


def _first_legal(board, line):
    """The first move of `line` when it parses and is legal on `board`."""
    if not line:
        return None
    try:
        move = _chess.Move.from_uci(line[0])
    except ValueError:
        return None
    return move if board.is_legal(move) else None


def _expected_motifs(move, best, reply):
    """AC-04: `missed` is `detect` of the best line's first move before the move, unless it is the move played;
    `allowed` is `detect` of the reply line's first move after it; `[]` for an empty or illegal line."""
    board = _chess.Board(move["fen_before"])
    after = _after(board, move["uci"])
    first = _first_legal(board, best)
    missed = [] if first is None or first.uci() == move["uci"] else _motifs.detect(board, first)
    answer = _first_legal(after, reply)
    allowed = [] if answer is None else _motifs.detect(after, answer)
    return {"missed": missed, "allowed": allowed}


def test_rows_carry_motifs(conn):
    game_id = _motif_game(conn)

    _run.run_lenses(conn, game_id, _Settings(), "test-engine", lenses=[_motif_lens])
    rows = {ply: (lens, category, details) for ply, lens, category, _, details in _rows(conn, game_id)}

    # Every row kind: a move row, a game-level row and "other" rows.
    assert {ply: (lens, category) for ply, (lens, category, _) in rows.items()} == {
        59: ("tactics", "hasty_move"),
        61: ("other", "other_endgame"),
        63: ("endgames", "wasted_win"),
        65: ("other", "other_endgame"),
        67: ("other", "other_middlegame"),
    }
    for move, best, reply in MOTIF_PLIES:
        assert rows[move["ply"]][2]["motifs"] == _expected_motifs(move, best, reply), move["ply"]
    assert "fork" in rows[59][2]["motifs"]["missed"]
    assert rows[61][2]["motifs"] == {"missed": ["mate"], "allowed": []}
    assert "skewer" in rows[63][2]["motifs"]["missed"] and rows[63][2]["motifs"]["allowed"] == []
    assert rows[65][2]["motifs"]["missed"] == []
    assert rows[67][2]["motifs"] == {"missed": [], "allowed": []}


def test_rows_carry_motifs_when_a_detector_raises(conn, monkeypatch):
    from chess_detect import detectors

    def broken(self, context):
        raise RuntimeError("detector fault")

    monkeypatch.setattr(detectors.ForkDetector, "detect", broken)
    game_id = _motif_game(conn)

    _run.run_lenses(conn, game_id, _Settings(), "test-engine", lenses=[_motif_lens])
    rows = _rows(conn, game_id)

    assert [ply for ply, *_ in rows] == [59, 61, 63, 65, 67]
    for _, _, _, _, details in rows:
        found = details["motifs"]
        assert sorted(found) == ["allowed", "missed"], found
        assert all(isinstance(found[name], list) for name in found), found
    assert rows[1][4]["motifs"]["missed"] == ["mate"]
    assert "skewer" in rows[2][4]["motifs"]["missed"]


def test_rerun_adds_motifs_only(conn):
    game_id = _motif_game(conn)
    settings = _Settings()
    _run.run_lenses(conn, game_id, settings, "test-engine", lenses=[_motif_lens])
    # The rows as an earlier version wrote them: without `motifs`.
    for row_id, details in conn.execute("SELECT id, details_json FROM mistakes WHERE game_id = ?",
                                        (game_id,)).fetchall():
        data = _json.loads(details)
        data.pop("motifs")
        conn.execute("UPDATE mistakes SET details_json = ? WHERE id = ?", (_json.dumps(data), row_id))
    conn.commit()
    before = _rows(conn, game_id)
    assert all("motifs" not in details for *_, details in before)

    _run.run_lenses(conn, game_id, settings, "test-engine", lenses=[_motif_lens])
    after = _rows(conn, game_id)

    assert [row[:4] for row in after] == [row[:4] for row in before]
    for (*_, old), (*_, new) in zip(before, after):
        assert {key: value for key, value in new.items() if key != "motifs"} == old
        assert sorted(new["motifs"]) == ["allowed", "missed"]


# ------------------------------------------- plan 083 AC-04, AC-05: tension by the SEE rule

from chess_coach.lenses import tactics as _tactics

# White's only capture, Qxd5, loses the queen to exd5; neither side has a check or another capture.
LOSING_CAPTURE_ONLY = "7k/6pp/4p3/3p4/8/8/8/K2Q4 w - - 0 30"
# White's pawn can take the undefended d5 knight.
WINNING_CAPTURE = "4k3/8/8/3n4/4P3/8/8/4K3 w - - 0 30"
# Nothing to capture or check for either side.
NO_TENSION = "4k3/8/8/8/8/8/8/1K3N2 w - - 0 30"

# (ply, FEN, move, quality, stored tension): plies 59 and 61 are fast blunders.
TENSION_MOVES = [
    (59, LOSING_CAPTURE_ONLY, "a1b1", "blunder", 1),
    (61, WINNING_CAPTURE, "e1d1", "blunder", 1),
    (63, LOSING_CAPTURE_ONLY, "a1b1", "mistake", 1),
    (65, NO_TENSION, "b1c1", "blunder", 0),
]


def _tension_game(conn):
    moves = [_move(ply, "white", fen, uci, 60.0, 35.0 if quality == "blunder" else 25.0, quality, 4.0, tension)
             for ply, fen, uci, quality, tension in TENSION_MOVES]
    return _insert_game(conn, moves, source_game_id="tension083")


def _tension_settings(see_on):
    settings = _Settings()
    settings.set("thresholds.tension_see", see_on)
    return settings


def _tension_by_ply(conn, game_id, settings):
    return {ply.ply: ply.tension for ply in _facts.build_facts(conn, game_id, settings, "test-engine").plies}


def _stored_tension(conn, game_id):
    return conn.execute("SELECT ply, tension FROM moves WHERE game_id = ? ORDER BY ply", (game_id,)).fetchall()


def test_build_facts_tension_see(conn):
    game_id = _tension_game(conn)
    stored = [(ply, tension) for ply, _, _, _, tension in TENSION_MOVES]

    assert _tension_by_ply(conn, game_id, _tension_settings(True))[59] is False
    assert _tension_by_ply(conn, game_id, _tension_settings(True))[61] is True
    assert _tension_by_ply(conn, game_id, _tension_settings(True))[65] is False
    assert _tension_by_ply(conn, game_id, _tension_settings(False)) == {59: True, 61: True, 63: True, 65: False}
    # The database keeps the stored values.
    assert [tuple(row) for row in _stored_tension(conn, game_id)] == stored


def test_hasty_move_tension_see(conn):
    game_id = _tension_game(conn)

    def hasty_plies(see_on):
        settings = _tension_settings(see_on)
        facts = _facts.build_facts(conn, game_id, settings, "test-engine")
        return sorted(c.ply for c in _tactics.analyze(facts, settings) if c.category == "hasty_move")

    assert hasty_plies(True) == [61]
    assert hasty_plies(False) == [59, 61]
