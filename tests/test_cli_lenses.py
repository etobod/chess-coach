"""Plan 019 M4 K3: `coach lenses` runs the lenses job and prints its counts."""

from typer.testing import CliRunner

from chess_coach import db as db_module
from chess_coach.cli import app
from test_cli_analyze import GAMES_WORD, MISTAKES_WORD, _count_in
from test_jobs import LENSES_GAME_MOVES, _forbid_engine, _insert_analyzed_game, _mistake_rows

runner = CliRunner()

# API assumptions kept in one place (the criterion does not fix them):
# - the command is `coach lenses` of the Typer `app` in `chess_coach.cli`,
#   invoked as `["lenses"]`, with no options;
# - like `coach analyze`, it runs its job in this process, so a `lenses` row
#   is in the `jobs` table, done, when the command returns;
# - the summary gives each count next to its word, as in tests/test_cli_analyze.py
#   ("<word>: <n>", "<word> <n>" or "<n> <word>", words "game(s)" and "mistake(s)");
# - hand-made analysed games as in tests/test_jobs.py::test_lenses_job; with the
#   default settings (min quality mistake) the 35 pp blunder and the 25 pp
#   mistake get rows and the 12 pp inaccuracy does not.

# The second game has only the opening move and the blunder.
SHORT_GAME_MOVES = [move for move in LENSES_GAME_MOVES if move[0] in (1, 41)]


def _lenses_jobs():
    conn = db_module.connect()
    try:
        return conn.execute(
            "SELECT state FROM jobs WHERE kind = 'lenses' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_cli_lenses(data_dir, monkeypatch):
    full_game = _insert_analyzed_game("lichess", "alice", "lens0001")
    short_game = _insert_analyzed_game("lichess", "alice", "lens0002", SHORT_GAME_MOVES)
    started = _forbid_engine(monkeypatch)

    result = runner.invoke(app, ["lenses"])

    assert result.exit_code == 0, result.output
    assert started == []
    # The job ran: one `lenses` job, done, and the rows are written.
    assert [row[0] for row in _lenses_jobs()] == ["done"]
    assert [row[:3] for row in _mistake_rows(full_game)] == [
        (41, "other", "other_middlegame"),
        (45, "other", "other_middlegame"),
    ]
    assert [row[:3] for row in _mistake_rows(short_game)] == [(41, "other", "other_middlegame")]
    # The summary: 2 games, 3 mistakes written.
    assert _count_in(result.output, GAMES_WORD) == 2
    assert _count_in(result.output, MISTAKES_WORD) == 3
