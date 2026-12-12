import json
import sys

import chess

from chess_coach import db as db_module
from chess_coach.engine.evaluate import Evaluator
from chess_coach.settings import Settings

# API assumptions kept in one place (the milestone does not fix them):
# - the engine is found through the `engine.path` setting of M1; the fake
#   engine is started by a small wrapper (a `.bat` on Windows, a shell script
#   elsewhere) that runs `tests/fixtures/fake_engine.py` with the current
#   Python;
# - `Evaluator(settings, conn)` takes a `db.connect()` connection; `close()`
#   is called when the evaluator has one;
# - `evaluate(board)` returns an object with `cp` (int or None), `mate`
#   (int or None), `mated` (a chess colour or None), `best_move` (UCI text or
#   a `chess.Move`, None when there is none) and `lines` (one list of moves,
#   UCI text or `chess.Move`, per multipv line).

def _fake_engine_script(fixtures_dir):
    return fixtures_dir / "fake_engine.py"


def _install_fake_engine(tmp_path, fixtures_dir, scores):
    """Write the score table and a wrapper; return (wrapper, count file)."""
    folder = tmp_path / "fake_engine"
    folder.mkdir(parents=True, exist_ok=True)
    scores_file = folder / "scores.json"
    scores_file.write_text(json.dumps(scores), encoding="utf-8")
    count_file = folder / "go_count.txt"
    script = _fake_engine_script(fixtures_dir)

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


def _close(evaluator):
    close = getattr(evaluator, "close", None)
    if callable(close):
        close()


def _uci(move):
    return None if move is None else str(move)


def _view(result):
    """The observable result as plain values, independent of its type."""
    return {
        "cp": result.cp,
        "mate": result.mate,
        "mated": result.mated,
        "best_move": _uci(result.best_move),
        "lines": [[_uci(move) for move in line] for line in result.lines],
    }


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


def _after_e4():
    board = chess.Board()
    board.push_uci("e2e4")
    return board


# After 1.e4 Black is to move. The engine reports from Black's view, so the
# evaluator's White-view score is +30. Default multipv is 2: both lines come back.
AFTER_E4_SCORES = {
    _fen_key(_after_e4()): [
        {"cp": -30, "pv": ["e7e5", "g1f3", "b8c6"]},
        {"cp": -40, "pv": ["c7c5", "g1f3"]},
        {"cp": -60, "pv": ["a7a6", "d2d4"]},
    ]
}

AFTER_E4_EXPECTED = {
    "cp": 30,
    "mate": None,
    "mated": None,
    "best_move": "e7e5",
    "lines": [["e7e5", "g1f3", "b8c6"], ["c7c5", "g1f3"]],
}


def test_position_evaluated_once(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    conn = db_module.connect()
    evaluator = Evaluator(_settings(wrapper), conn)
    try:
        first = _view(evaluator.evaluate(_after_e4()))
        second = _view(evaluator.evaluate(_after_e4()))
    finally:
        _close(evaluator)
        conn.close()

    assert _go_count(count_file) == 1
    assert first == AFTER_E4_EXPECTED
    assert second == first


def test_game_over_positions(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, {})

    # Fool's mate: White is checkmated.
    mated = chess.Board()
    for uci in ("f2f3", "e7e5", "g2g4", "d8h4"):
        mated.push_uci(uci)
    assert mated.is_checkmate()

    # Black king h8, White queen f7 and king g6, Black to move: stalemate.
    stalemate = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")
    assert stalemate.is_stalemate()

    conn = db_module.connect()
    evaluator = Evaluator(_settings(wrapper), conn)
    try:
        mate_result = evaluator.evaluate(mated)
        stalemate_result = evaluator.evaluate(stalemate)
    finally:
        _close(evaluator)
        conn.close()

    assert mate_result.mate == 0
    assert mate_result.mated == chess.WHITE
    assert mate_result.best_move is None

    assert stalemate_result.cp == 0
    assert stalemate_result.mate is None
    assert stalemate_result.best_move is None

    assert _go_count(count_file) == 0


def test_cache_survives_restart(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    settings = _settings(wrapper)
    settings.save()

    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        first = _view(evaluator.evaluate(_after_e4()))
    finally:
        _close(evaluator)
        conn.close()
    assert _go_count(count_file) == 1

    # A restart: settings reloaded from disk, a new connection, a new Evaluator.
    conn = db_module.connect()
    evaluator = Evaluator(Settings.load(), conn)
    try:
        again = _view(evaluator.evaluate(_after_e4()))
    finally:
        _close(evaluator)
        conn.close()

    assert _go_count(count_file) == 1
    assert first == AFTER_E4_EXPECTED
    assert again == first


def test_depth_changes_key(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    conn = db_module.connect()
    try:
        settings = _settings(wrapper)
        evaluator = Evaluator(settings, conn)
        try:
            evaluator.evaluate(_after_e4())
        finally:
            _close(evaluator)
        assert _go_count(count_file) == 1

        settings.set("engine.depth", settings.get("engine.depth") + 2)
        evaluator = Evaluator(settings, conn)
        try:
            again = _view(evaluator.evaluate(_after_e4()))
        finally:
            _close(evaluator)
        rows = conn.execute("SELECT COUNT(DISTINCT engine_key) FROM positions").fetchone()[0]
    finally:
        conn.close()

    assert _go_count(count_file) == 2
    assert again == AFTER_E4_EXPECTED
    assert rows == 2


def test_fen_key_ignores_counters(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    early = _after_e4()
    late = chess.Board(early.fen().rsplit(" ", 2)[0] + " 7 23")
    assert late.fen() != early.fen()
    assert _fen_key(late) == _fen_key(early)

    conn = db_module.connect()
    evaluator = Evaluator(_settings(wrapper), conn)
    try:
        first = _view(evaluator.evaluate(early))
        second = _view(evaluator.evaluate(late))
        rows = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    finally:
        _close(evaluator)
        conn.close()

    assert _go_count(count_file) == 1
    assert rows == 1
    assert first == second == AFTER_E4_EXPECTED


# Plan 043 M1: one [cp, mate] pair per engine line, from White's view. With the
# default multipv of 2, the two first lines of AFTER_E4_SCORES (Black's view
# -30 and -40) give White-view +30 and +40.
AFTER_E4_LINE_SCORES = [[30, None], [40, None]]


def _pairs(line_scores):
    """Line scores as plain lists, whether the pairs are tuples or lists."""
    return None if line_scores is None else [list(pair) for pair in line_scores]


def _stored_row(conn):
    rows = conn.execute(
        "SELECT line_scores_json, line_multipv, score_cp, best_move_uci, pv_uci FROM positions"
    ).fetchall()
    assert len(rows) == 1
    return tuple(rows[0])


def test_line_scores_stored_and_cached(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    conn = db_module.connect()
    evaluator = Evaluator(_settings(wrapper), conn)
    try:
        first = evaluator.evaluate(_after_e4())
        assert _go_count(count_file) == 1
        line_scores_json, line_multipv, *_ = _stored_row(conn)
        second = evaluator.evaluate(_after_e4())
    finally:
        _close(evaluator)
        conn.close()

    assert _pairs(first.line_scores) == AFTER_E4_LINE_SCORES
    assert json.loads(line_scores_json) == AFTER_E4_LINE_SCORES
    assert line_multipv == 2
    # The second call came from the cache: the engine was not asked again.
    assert _go_count(count_file) == 1
    assert _pairs(second.line_scores) == AFTER_E4_LINE_SCORES


def test_evaluate_lines_fills_missing_scores(data_dir, tmp_path, fixtures_dir):
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    conn = db_module.connect()
    evaluator = Evaluator(_settings(wrapper), conn)
    try:
        evaluator.evaluate(_after_e4())
        assert _go_count(count_file) == 1
        # A row as stored before migration 0011: no line scores.
        conn.execute("UPDATE positions SET line_scores_json = NULL, line_multipv = NULL")
        conn.commit()
        _, _, score_cp, best_move_uci, pv_uci = _stored_row(conn)

        cached = evaluator.evaluate(_after_e4())
        count_after_evaluate = _go_count(count_file)

        evaluator.evaluate_lines(_after_e4())
        count_after_lines = _go_count(count_file)
        after = _stored_row(conn)
    finally:
        _close(evaluator)
        conn.close()

    # evaluate() keeps its behaviour: a cache hit, without the engine.
    assert count_after_evaluate == 1
    assert _view(cached) == AFTER_E4_EXPECTED
    assert cached.line_scores is None
    # evaluate_lines() treats the NULL row as a miss and analyses again.
    assert count_after_lines == 2
    assert json.loads(after[0]) == AFTER_E4_LINE_SCORES
    # The row's other columns are as they were.
    assert after[2:] == (score_cp, best_move_uci, pv_uci)


def test_multipv_override(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M1 K4: a `multipv` given to the constructor wins over `engine.multipv`."""
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    settings = _settings(wrapper)
    settings.set("engine.multipv", 1)
    conn = db_module.connect()
    plain = Evaluator(settings, conn)
    override = Evaluator(settings, conn, multipv=3)
    try:
        plain_key = plain.engine_key
        override_key = override.engine_key
    finally:
        _close(plain)
        _close(override)
        conn.close()
    assert plain_key.endswith("multipv 1")
    assert override_key.endswith("multipv 3")


class _PartialEngine:
    """An engine whose MultiPV answer has a scoreless second line, as on an early stop."""

    id = {"name": "partial engine"}

    def analyse(self, board, limit, multipv=None):
        e4, d4, c4 = (chess.Move.from_uci(uci) for uci in ("e2e4", "d2d4", "c2c4"))
        return [
            {"score": chess.engine.PovScore(chess.engine.Cp(30), chess.WHITE), "pv": [e4]},
            {"pv": [d4]},
            {"score": chess.engine.PovScore(chess.engine.Cp(10), chess.WHITE), "pv": [c4]},
        ]


def test_partial_answer_stores_no_line_scores(data_dir, tmp_path, fixtures_dir):
    """Final review 043: a scoreless line leaves no line scores, so no drill is judged on it."""
    from chess_coach import drills

    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, AFTER_E4_SCORES)
    settings = _settings(wrapper)
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn, multipv=3)
    evaluator._start = lambda: _PartialEngine()
    board = chess.Board()
    try:
        result = evaluator.evaluate_lines(board)
        stored = drills.stored_lines(conn, board.fen())
    finally:
        conn.close()
    assert result.line_scores is None
    assert result.lines == [["e2e4"], ["d2d4"], ["c2c4"]]
    assert stored is None
    assert drills.decide(board.fen(), result.lines, result.line_scores, settings) == "unknown"
