import inspect
import io
import json
import math
import sys

import chess
import chess.pgn
import httpx
import pytest

from chess_coach import analysis
from chess_coach import db as db_module
from chess_coach.engine.evaluate import Evaluator
from chess_coach.settings import Settings
from chess_coach.sources import http, lichess

# API assumptions kept in one place (the milestone does not fix them):
# - games reach the database through the Lichess import of plan 005
#   (`lichess.import_games` with an `httpx.MockTransport`), as in
#   tests/test_lichess.py, so `games` and `moves` rows are filled the way the
#   product fills them; moves are read back ordered by `moves.ply`;
# - the fake engine is started through `engine.path`, as in
#   tests/test_evaluate.py; `Evaluator(settings, conn)` takes a
#   `db.connect()` connection;
# - `analyze_game(game_id, evaluator, settings, db)` takes `games.id` and that
#   connection; an exception raised by the evaluator propagates out of it;
# - `analyze_pending(profile_id, last=None)`: the milestone names only these
#   two parameters. When it also declares `evaluator`, `settings` or `db`,
#   the test passes them by keyword; otherwise it is expected to build them
#   from the saved settings and the data folder (settings are saved first);
# - `win_before`, `win_after` and `win_drop` are percentages (0-100) from the
#   mover's view; `quality` is the text `winpct.quality` returns, NULL for none.

USERNAME = "alice"


# ---------------------------------------------------------------- fake engine


def _install_fake_engine(tmp_path, fixtures_dir, scores):
    """Write the score table and a wrapper; return (wrapper, count file)."""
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
    return wrapper, count_file


def _go_count(count_file):
    if not count_file.exists():
        return 0
    return len([line for line in count_file.read_text(encoding="utf-8").splitlines() if line.strip()])


def _close(evaluator):
    close = getattr(evaluator, "close", None)
    if callable(close):
        close()


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


# ------------------------------------------------------------------- fixtures


def _read_game(fixtures_dir, name):
    text = (fixtures_dir / name).read_text(encoding="utf-8")
    return text, chess.pgn.read_game(io.StringIO(text))


def _scores_for(game, lines_per_position):
    """Map each position before a move to its fake-engine lines, in order.

    `lines_per_position[i]` is the engine answer for the position before ply
    i + 1, scored from the side to move's view, as UCI reports it.
    """
    board = game.board()
    moves = list(game.mainline_moves())
    assert len(lines_per_position) == len(moves)
    table = {}
    for move, lines in zip(moves, lines_per_position):
        table[_fen_key(board)] = lines
        board.push(move)
    return table, board


# blunder_game.pgn: 1. e4 e5 2. Nf3 Nc6 3. Bc4 Qg5?? 4. Nxg5, 7 plies.
# Black's 3...Qg5 puts the queen on a square the f3 knight takes.
# White-view evaluation: +30 up to 3...Qg5, then +900.
BLUNDER_LINES = [
    [{"cp": 30, "pv": ["e2e4"]}],  # start, White to move
    [{"cp": -30, "pv": ["e7e5"]}],  # after 1. e4, Black to move
    [{"cp": 30, "pv": ["g1f3"]}],  # after 1... e5
    [{"cp": -30, "pv": ["b8c6"]}],  # after 2. Nf3
    [{"cp": 30, "pv": ["f1c4"]}],  # after 2... Nc6
    [{"cp": -30, "pv": ["g8f6"]}],  # after 3. Bc4, Black to move: White +30
    [{"cp": 900, "pv": ["f3g5"]}],  # after 3... Qg5, White to move: White +900
]
# The final position (after 4. Nxg5, Black to move): White +900.
BLUNDER_FINAL = [{"cp": -900, "pv": ["c6d4"]}]
BLUNDER_PLIES = 7
BLUNDER_PLY_INDEX = 5  # 0-based index of 3... Qg5 among the plies

# mate_game.pgn: 1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. Qxf7#, 7 plies.
MATE_LINES = [
    [{"cp": 30, "pv": ["e2e4"]}],
    [{"cp": -30, "pv": ["e7e5"]}],
    [{"cp": 30, "pv": ["g1f3"]}],
    [{"cp": -30, "pv": ["g8f6"]}],
    [{"cp": 40, "pv": ["d1h5"]}],
    [{"cp": -100, "pv": ["g7g6"]}],
    [{"mate": 1, "pv": ["h5f7"]}],
]
MATE_PLIES = 7


def _blunder_scores(fixtures_dir):
    _, game = _read_game(fixtures_dir, "blunder_game.pgn")
    table, final = _scores_for(game, BLUNDER_LINES)
    assert not final.is_game_over()
    table[_fen_key(final)] = BLUNDER_FINAL
    return table


def _mate_scores(fixtures_dir):
    _, game = _read_game(fixtures_dir, "mate_game.pgn")
    table, final = _scores_for(game, MATE_LINES)
    assert final.is_checkmate()
    return table


# --------------------------------------------------------- importing the games


def _lichess_game(fixtures_dir, name, game_id, created_at, status, winner):
    pgn, _ = _read_game(fixtures_dir, name)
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
        "pgn": pgn.strip() + "\n\n\n",
    }
    if winner:
        game["winner"] = winner
    return game


def _fake_lichess(games):
    """A stand-in for the Lichess export: filters by perfType, since, until
    (both inclusive, ms on createdAt) and max, newest games first."""

    def handler(request):
        if not request.url.path.startswith(f"/api/games/user/{USERNAME}"):
            return httpx.Response(404)
        params = request.url.params
        selected = list(games)
        perf = params.get("perfType")
        if perf:
            wanted = perf.split(",")
            selected = [g for g in selected if g["perf"] in wanted]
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


BLUNDER_ID = "blund001"
MATE_ID = "mate0001"


def _setup(tmp_path, fixtures_dir, scores, games):
    """Settings with the fake engine, saved; a profile with the given games
    imported. Returns (settings, count file, profile id)."""
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, scores)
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
    return settings, count_file, profile["id"]


def _blunder_setup(tmp_path, fixtures_dir):
    game = _lichess_game(
        fixtures_dir, "blunder_game.pgn", BLUNDER_ID, 1795000000000, "resign", "white"
    )
    return _setup(tmp_path, fixtures_dir, _blunder_scores(fixtures_dir), [game])


def _game_id(conn, source_game_id):
    row = conn.execute(
        "SELECT id FROM games WHERE source_game_id = ?", (source_game_id,)
    ).fetchone()
    assert row is not None, f"game {source_game_id} was not imported"
    return row[0]


def _plies(conn, game_id):
    rows = conn.execute(
        "SELECT win_before, win_after, win_drop, quality FROM moves"
        " WHERE game_id = ? ORDER BY ply",
        (game_id,),
    ).fetchall()
    return [
        {"win_before": r[0], "win_after": r[1], "win_drop": r[2], "quality": r[3]}
        for r in rows
    ]


def _analyzed_at(conn, game_id):
    return conn.execute("SELECT analyzed_at FROM games WHERE id = ?", (game_id,)).fetchone()[0]


def _analyze_game(source_game_id, settings, evaluator=None):
    conn = db_module.connect()
    own = evaluator is None
    if own:
        evaluator = Evaluator(settings, conn)
    try:
        analysis.analyze_game(_game_id(conn, source_game_id), evaluator, settings, conn)
    finally:
        if own:
            _close(evaluator)
        conn.close()


def _analyze_pending(profile_id, settings, last=None):
    settings.save()
    params = inspect.signature(analysis.analyze_pending).parameters
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn) if "evaluator" in params else None
    extra = {}
    if "evaluator" in params:
        extra["evaluator"] = evaluator
    if "settings" in params:
        extra["settings"] = settings
    if "db" in params:
        extra["db"] = conn
    try:
        return analysis.analyze_pending(profile_id, last=last, **extra)
    finally:
        if evaluator is not None:
            _close(evaluator)
        conn.close()


def _lichess_win(cp):
    # D-03, written out by hand: Lichess win% for White at a White-view cp.
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


# ---------------------------------------------------------------------- tests


def test_blunder_marked(data_dir, tmp_path, fixtures_dir):
    settings, _, _ = _blunder_setup(tmp_path, fixtures_dir)

    _analyze_game(BLUNDER_ID, settings)

    conn = db_module.connect()
    try:
        plies = _plies(conn, _game_id(conn, BLUNDER_ID))
    finally:
        conn.close()

    assert len(plies) == BLUNDER_PLIES
    assert [p["quality"] for p in plies] == [None] * 5 + ["blunder", None]

    # 3... Qg5 is Black's move: before it White is +30, after it White is +900.
    # Black's win% goes from 100 - w(30) = 47.24 to 100 - w(900) = 3.51,
    # a drop of w(900) - w(30) = 96.49 - 52.76 = 43.73 points.
    expected_before = 100 - _lichess_win(30)
    expected_after = 100 - _lichess_win(900)
    expected_drop = _lichess_win(900) - _lichess_win(30)
    assert expected_drop == pytest.approx(43.73, abs=0.01)

    blunder = plies[BLUNDER_PLY_INDEX]
    assert blunder["win_before"] == pytest.approx(expected_before, abs=0.01)
    assert blunder["win_after"] == pytest.approx(expected_after, abs=0.01)
    assert blunder["win_drop"] == pytest.approx(expected_drop, abs=0.01)


def test_each_position_once(data_dir, tmp_path, fixtures_dir):
    settings, count_file, _ = _blunder_setup(tmp_path, fixtures_dir)

    _analyze_game(BLUNDER_ID, settings)

    conn = db_module.connect()
    try:
        game_id = _game_id(conn, BLUNDER_ID)
        plies = conn.execute(
            "SELECT COUNT(*) FROM moves WHERE game_id = ?", (game_id,)
        ).fetchone()[0]
    finally:
        conn.close()

    assert plies == BLUNDER_PLIES
    # N plies: the start position, one after each ply, the last one included.
    assert _go_count(count_file) == BLUNDER_PLIES + 1


def test_pending_selection(data_dir, tmp_path, fixtures_dir):
    settings, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)

    _analyze_pending(profile_id, settings)
    assert _go_count(count_file) == BLUNDER_PLIES + 1

    conn = db_module.connect()
    try:
        game_id = _game_id(conn, BLUNDER_ID)
        assert _analyzed_at(conn, game_id) is not None
        # Empty the engine cache, so any re-analysis would reach the engine.
        conn.execute("DELETE FROM positions")
        conn.commit()
    finally:
        conn.close()

    # Same engine key: the analysed game is skipped, nothing reaches the engine.
    _analyze_pending(profile_id, settings)
    assert _go_count(count_file) == BLUNDER_PLIES + 1

    # A new depth is a new engine key: the game is analysed again.
    settings.set("engine.depth", settings.get("engine.depth") + 2)
    _analyze_pending(profile_id, settings)
    assert _go_count(count_file) == 2 * (BLUNDER_PLIES + 1)

    conn = db_module.connect()
    try:
        assert _analyzed_at(conn, game_id) is not None
        qualities = [p["quality"] for p in _plies(conn, game_id)]
    finally:
        conn.close()
    assert qualities == [None] * 5 + ["blunder", None]


class _Interrupted(Exception):
    pass


class _StopAfter:
    """Passes the first `limit` evaluations to the real evaluator, then stops
    the run as a crash or a cancel would."""

    def __init__(self, evaluator, limit):
        self._evaluator = evaluator
        self._limit = limit
        self.calls = 0

    def evaluate(self, board):
        if self.calls >= self._limit:
            raise _Interrupted()
        self.calls += 1
        return self._evaluator.evaluate(board)

    def __getattr__(self, name):
        return getattr(self._evaluator, name)


def test_resume_after_interrupt(data_dir, tmp_path, fixtures_dir):
    settings, count_file, _ = _blunder_setup(tmp_path, fixtures_dir)

    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        stopping = _StopAfter(evaluator, 3)
        with pytest.raises(_Interrupted):
            analysis.analyze_game(_game_id(conn, BLUNDER_ID), stopping, settings, conn)
    finally:
        _close(evaluator)
        conn.close()
    assert _go_count(count_file) == 3

    # Started again, as after a restart: settings from disk, a new connection.
    _analyze_game(BLUNDER_ID, Settings.load())

    # Only the remaining positions reached the engine.
    assert _go_count(count_file) == BLUNDER_PLIES + 1

    conn = db_module.connect()
    try:
        game_id = _game_id(conn, BLUNDER_ID)
        assert _analyzed_at(conn, game_id) is not None
        qualities = [p["quality"] for p in _plies(conn, game_id)]
    finally:
        conn.close()
    assert qualities == [None] * 5 + ["blunder", None]


def test_game_ending_in_mate(data_dir, tmp_path, fixtures_dir):
    game = _lichess_game(fixtures_dir, "mate_game.pgn", MATE_ID, 1795100000000, "mate", "white")
    settings, _, _ = _setup(tmp_path, fixtures_dir, _mate_scores(fixtures_dir), [game])

    _analyze_game(MATE_ID, settings)

    conn = db_module.connect()
    try:
        game_id = _game_id(conn, MATE_ID)
        analyzed_at = _analyzed_at(conn, game_id)
        plies = _plies(conn, game_id)
    finally:
        conn.close()

    assert analyzed_at is not None
    assert len(plies) == MATE_PLIES
    assert all(p["win_before"] is not None and p["win_after"] is not None for p in plies)
    # 4. Qxf7#: White mates, so White's win% after the move is above 99.9.
    assert plies[-1]["win_after"] > 99.9

