"""Analysis runs that fail or are cut short (M4 code-review regressions)."""

import pytest

from chess_coach import analysis
from chess_coach import db as db_module
from chess_coach.engine.evaluate import EngineFailed, Evaluator
from test_analysis import (
    BLUNDER_ID,
    MATE_ID,
    _analyze_game,
    _analyzed_at,
    _blunder_scores,
    _blunder_setup,
    _close,
    _game_id,
    _Interrupted,
    _lichess_game,
    _mate_scores,
    _setup,
    _StopAfter,
)


class _FailOnCheckmate:
    """Lets the real evaluator through, except on a checkmate position, where
    it fails as a crashed engine would."""

    def __init__(self, evaluator):
        self._evaluator = evaluator

    def evaluate(self, board):
        if board.is_checkmate():
            raise EngineFailed("engine crashed")
        return self._evaluator.evaluate(board)

    def __getattr__(self, name):
        return getattr(self._evaluator, name)


def test_failed_game_does_not_block_older_ones(data_dir, tmp_path, fixtures_dir):
    # The mate game is the newest and fails; the older blunder game is still analysed.
    blunder = _lichess_game(
        fixtures_dir, "blunder_game.pgn", BLUNDER_ID, 1795000000000, "resign", "white"
    )
    mate = _lichess_game(fixtures_dir, "mate_game.pgn", MATE_ID, 1795100000000, "mate", "white")
    scores = {**_blunder_scores(fixtures_dir), **_mate_scores(fixtures_dir)}
    settings, _, profile_id = _setup(tmp_path, fixtures_dir, scores, [blunder, mate])

    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        result = analysis.analyze_pending(
            profile_id, evaluator=_FailOnCheckmate(evaluator), settings=settings, db=conn
        )
        mate_id = _game_id(conn, MATE_ID)
        blunder_id = _game_id(conn, BLUNDER_ID)
        assert result.failed == [mate_id]
        assert result.games == 1
        assert _analyzed_at(conn, mate_id) is None
        assert _analyzed_at(conn, blunder_id) is not None
    finally:
        _close(evaluator)
        conn.close()


def test_cut_reanalysis_is_not_marked_analysed(data_dir, tmp_path, fixtures_dir):
    settings, _, _ = _blunder_setup(tmp_path, fixtures_dir)
    _analyze_game(BLUNDER_ID, settings)

    settings.set("engine.depth", settings.get("engine.depth") + 2)
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        with pytest.raises(_Interrupted):
            analysis.analyze_game(
                _game_id(conn, BLUNDER_ID), _StopAfter(evaluator, 3), settings, conn
            )
        row = conn.execute(
            "SELECT analyzed_at, analysis_engine_key FROM games WHERE id = ?",
            (_game_id(conn, BLUNDER_ID),),
        ).fetchone()
    finally:
        _close(evaluator)
        conn.close()
    assert row == (None, None)
