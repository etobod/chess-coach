import json
import sys

import chess
import httpx
import pytest

from chess_coach import db as db_module
from chess_coach import winpct
from chess_coach.engine.evaluate import Evaluator
from chess_coach.settings import Settings
from chess_coach.sources import http

# API assumptions kept in one place (the milestone does not fix them):
# - as in tests/test_evaluate.py, the fake engine is found through the
#   `engine.path` setting and started by a small wrapper that runs
#   `tests/fixtures/fake_engine.py` with the current Python;
# - `Evaluator(settings, conn, client=...)` takes a `db.connect()` connection
#   and a `PoliteClient`; `close()` is called when the evaluator has one;
# - `PoliteClient(settings, conn, transport=..., sleep=...)` as in
#   tests/test_http.py;
# - `evaluate(board)` returns an object with `cp` and `mate` (int or None,
#   White's view) and `mated` (a chess colour or None);
# - `winpct.win_pct(cp=..., mate=..., mated=...)` is White's win%.

TABLEBASE_HOST = "tablebase.lichess.ovh"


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


def _settings(wrapper):
    settings = Settings.load()
    settings.set("engine.path", str(wrapper))
    return settings


def _client(settings, conn, handler):
    return http.PoliteClient(
        settings,
        conn,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: None,
    )


def _close(evaluator):
    close = getattr(evaluator, "close", None)
    if callable(close):
        close()


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


def _is_tablebase_request(request):
    return request.url.host == TABLEBASE_HOST


def _requested_fen_key(request):
    fen = request.url.params.get("fen", "").replace("_", " ")
    return " ".join(fen.split()[:4])


def _side_to_move_win_pct(result, board):
    """The side to move's win% of a White-view result."""
    white = winpct.win_pct(cp=result.cp, mate=result.mate, mated=result.mated)
    return white if board.turn == chess.WHITE else 100 - white


# Six pieces, Black to move and winning: Black king g8, queen d8, pawns g7 and
# h7; White king g1, pawn g2. Black to move makes the White-view conversion
# visible: a win for Black is mate -1 from White's side.
SIX_PIECES = chess.Board("3q2k1/6pp/8/8/8/8/6P1/6K1 b - - 0 1")

TABLEBASE_WIN = {
    "checkmate": False,
    "stalemate": False,
    "variant_win": False,
    "variant_loss": False,
    "insufficient_material": False,
    "dtz": 1,
    "precise_dtz": 1,
    "dtm": 21,
    "category": "win",
    "moves": [
        {
            "uci": "d8d1",
            "san": "Qd1+",
            "zeroing": False,
            "checkmate": False,
            "stalemate": False,
            "variant_win": False,
            "variant_loss": False,
            "insufficient_material": False,
            "dtz": -2,
            "precise_dtz": -2,
            "dtm": -20,
            "category": "loss",
        },
        {
            "uci": "d8d2",
            "san": "Qd2",
            "zeroing": False,
            "checkmate": False,
            "stalemate": False,
            "variant_win": False,
            "variant_loss": False,
            "insufficient_material": False,
            "dtz": -2,
            "precise_dtz": -2,
            "dtm": -24,
            "category": "loss",
        },
    ],
}

TABLEBASE_DRAW = {**TABLEBASE_WIN, "category": "draw", "dtz": 0, "precise_dtz": 0, "dtm": None, "moves": []}

# The engine's answer for the same position, from Black's (the mover's) view.
ENGINE_SCORES = {
    _fen_key(SIX_PIECES): [
        {"cp": 250, "pv": ["d8d1", "g1h2"]},
        {"cp": 200, "pv": ["d8d2", "g1h1"]},
    ]
}


def test_tablebase_win(data_dir, tmp_path, fixtures_dir):
    assert len(SIX_PIECES.piece_map()) == 6
    assert SIX_PIECES.turn == chess.BLACK
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, ENGINE_SCORES)
    requests = []

    def handler(request):
        requests.append(request)
        if _is_tablebase_request(request):
            # Near the 50-move limit the same placement is a draw (Lichess weighs the half-move clock).
            halfmove = request.url.params.get("fen", "").replace("_", " ").split()[4]
            return httpx.Response(200, json=TABLEBASE_DRAW if halfmove == "98" else TABLEBASE_WIN)
        return httpx.Response(404)

    late = chess.Board(SIX_PIECES.fen().rsplit(" ", 2)[0] + " 98 80")
    conn = db_module.connect()
    settings = _settings(wrapper)
    evaluator = Evaluator(settings, conn, client=_client(settings, conn, handler))
    try:
        result = evaluator.evaluate(SIX_PIECES.copy())
        late_result = evaluator.evaluate(late)
    finally:
        _close(evaluator)
        conn.close()

    # The cached win at clock 0 is not reused at clock 98: that position is asked for and is a draw.
    assert (late_result.cp, late_result.mate) == (0, None)

    # One request per position: the first position's, then the late one's.
    tablebase_requests = [r for r in requests if _is_tablebase_request(r)]
    assert len(tablebase_requests) == 2
    assert _requested_fen_key(tablebase_requests[0]) == _fen_key(SIX_PIECES)

    # A win for Black, the side to move, is mate -1 in White's view.
    assert result.cp is None
    assert result.mate == -1
    assert _side_to_move_win_pct(result, SIX_PIECES) == pytest.approx(winpct.win_pct(mate=1))
    assert _go_count(count_file) == 0


def test_fallback_to_engine(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, ENGINE_SCORES)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503, text="Service Unavailable")

    conn = db_module.connect()
    settings = _settings(wrapper)
    evaluator = Evaluator(settings, conn, client=_client(settings, conn, handler))
    try:
        result = evaluator.evaluate(SIX_PIECES.copy())
    finally:
        _close(evaluator)
        conn.close()

    # The tablebase was asked, failed, and the engine answered instead:
    # Black's +250 is -250 in White's view.
    assert any(_is_tablebase_request(r) for r in requests)
    assert _go_count(count_file) == 1
    assert result.cp == -250
    assert result.mate is None


# Eight pieces: the six above plus a White knight on b1 and a Black pawn on a7.
EIGHT_PIECES = chess.Board("3q2k1/p5pp/8/8/8/8/6P1/1N4K1 b - - 0 1")


def test_not_probed(data_dir, tmp_path, fixtures_dir):
    assert len(EIGHT_PIECES.piece_map()) == 8
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, ENGINE_SCORES)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=TABLEBASE_WIN)

    conn = db_module.connect()
    try:
        settings = _settings(wrapper)
        evaluator = Evaluator(settings, conn, client=_client(settings, conn, handler))
        try:
            evaluator.evaluate(EIGHT_PIECES.copy())
        finally:
            _close(evaluator)

        disabled = _settings(wrapper)
        disabled.set("tablebase.enabled", False)
        evaluator = Evaluator(disabled, conn, client=_client(disabled, conn, handler))
        try:
            result = evaluator.evaluate(SIX_PIECES.copy())
        finally:
            _close(evaluator)
    finally:
        conn.close()

    assert requests == []
    assert _go_count(count_file) == 2
    assert result.cp == -250
