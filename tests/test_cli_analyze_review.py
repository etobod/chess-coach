import os

from typer.testing import CliRunner

from chess_coach import db as db_module
from chess_coach import jobs
from chess_coach.cli import app
from test_analysis import (
    BLUNDER_ID,
    BLUNDER_PLIES,
    MATE_ID,
    _blunder_scores,
    _blunder_setup,
    _go_count,
    _lichess_game,
    _mate_scores,
    _setup,
)
from test_cli_analyze import _game_analyzed_at
from test_jobs import _insert_job, _now_text

runner = CliRunner()


def test_last_is_not_merged_into_a_queued_full_analysis(data_dir, tmp_path, fixtures_dir):
    blunder = _lichess_game(
        fixtures_dir, "blunder_game.pgn", BLUNDER_ID, 1795000000000, "resign", "white"
    )
    mate = _lichess_game(
        fixtures_dir, "mate_game.pgn", MATE_ID, 1794000000000, "mate", "white"
    )
    scores = dict(_mate_scores(fixtures_dir))
    scores.update(_blunder_scores(fixtures_dir))
    _, count_file, profile_id = _setup(tmp_path, fixtures_dir, scores, [blunder, mate])
    # A full analysis of the same profile waits in the queue (queued by the web page).
    jobs.queue("analyze", {"profile_id": profile_id, "last": None})

    result = runner.invoke(app, ["analyze", "--last", "1", "--profile", "lichess:alice"])

    assert result.exit_code == 0, result.output
    assert _game_analyzed_at(BLUNDER_ID) is not None
    assert _game_analyzed_at(MATE_ID) is None
    assert _go_count(count_file) == BLUNDER_PLIES + 1


def test_busy_profile_leaves_no_job_behind(data_dir, tmp_path, fixtures_dir):
    _, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)
    # A full analysis of the same profile is running in this (live) process.
    now = _now_text()
    _insert_job(
        "analyze", {"profile_id": profile_id, "last": None}, state="running",
        owner_pid=os.getpid(), heartbeat_at=now, started_at=now,
    )

    result = runner.invoke(app, ["analyze", "--last", "1", "--profile", "lichess:alice"])

    assert result.exit_code == 1, result.output
    assert _go_count(count_file) == 0
    conn = db_module.connect()
    try:
        queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0]
    finally:
        conn.close()
    assert queued == 0
