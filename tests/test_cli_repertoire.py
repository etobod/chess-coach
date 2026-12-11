"""Plan 022 M1 K4: `coach repertoire set|show|clear` stores the files and queues lenses."""

import re
from pathlib import Path

import chess
from typer.testing import CliRunner

from chess_coach import db as db_module
from chess_coach.cli import app

runner = CliRunner()

FIXTURES = Path(__file__).parent / "fixtures"
WHITE_PGN = FIXTURES / "repertoire_white.pgn"
WHITE_LINES = 4  # leaf variations in tests/fixtures/repertoire_white.pgn

# API assumptions kept in one place (from the plan's milestone text):
# - the commands are `coach repertoire set --color white|black <file>`,
#   `coach repertoire clear --color white|black` and `coach repertoire show`
#   of the Typer `app` in `chess_coach.cli`;
# - the files are stored as `<data>/repertoire/white.pgn` and `black.pgn`;
# - set and clear queue the lenses recompute: a `lenses` row in the `jobs` table;
# - `show` prints one line per colour naming it ("white"/"black"), with the
#   line count for a stored file or "none" when there is no file;
# - a "broken" file is a PGN with an illegal move.

BROKEN_PGN = """[Event "Broken repertoire"]
[Result "*"]

1. d4 d5 2. Qxd8 *
"""


def _lenses_job_count():
    conn = db_module.connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'lenses'").fetchone()[0]
    finally:
        conn.close()


def _finish_lenses_jobs():
    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done', finished_at = datetime('now') WHERE kind = 'lenses'")
        conn.commit()
    finally:
        conn.close()


def _colour_line(output, colour):
    """The single line of `show` output that names `colour`, lower-cased."""
    lines = [line.lower() for line in output.splitlines() if re.search(rf"\b{colour}\b", line, re.I)]
    assert len(lines) == 1, f"expected one line naming {colour!r} in:\n{output}"
    return lines[0]


def test_set_show_clear(data_dir, tmp_path):
    stored_white = data_dir / "repertoire" / "white.pgn"

    # set: exit 0, the file is stored, one lenses job is queued.
    result = runner.invoke(app, ["repertoire", "set", "--color", "white", str(WHITE_PGN)])
    assert result.exit_code == 0, result.output
    assert stored_white.is_file()
    assert _lenses_job_count() == 1

    # show: White with its line count, Black with none.
    shown = runner.invoke(app, ["repertoire", "show"])
    assert shown.exit_code == 0, shown.output
    white_line = _colour_line(shown.output, "white")
    assert re.search(rf"\b{WHITE_LINES}\b", white_line), white_line
    assert "none" in _colour_line(shown.output, "black")

    # set with a broken file: exit 1, an error is printed, the old file stays.
    stored_before = stored_white.read_bytes()
    broken = tmp_path / "broken_repertoire.pgn"
    broken.write_text(BROKEN_PGN, encoding="utf-8")
    failed = runner.invoke(app, ["repertoire", "set", "--color", "white", str(broken)])
    assert failed.exit_code == 1, failed.output
    assert failed.output.strip() != ""
    assert stored_white.read_bytes() == stored_before
    shown_again = runner.invoke(app, ["repertoire", "show"])
    assert re.search(rf"\b{WHITE_LINES}\b", _colour_line(shown_again.output, "white"))

    # clear: the file is gone, show says none for White, another lenses job is queued.
    # The first job is finished first: a still-queued one would absorb the new request.
    _finish_lenses_jobs()
    cleared = runner.invoke(app, ["repertoire", "clear", "--color", "white"])
    assert cleared.exit_code == 0, cleared.output
    assert not stored_white.exists()
    assert _lenses_job_count() == 2
    shown_cleared = runner.invoke(app, ["repertoire", "show"])
    assert shown_cleared.exit_code == 0, shown_cleared.output
    assert "none" in _colour_line(shown_cleared.output, "white")


# Plan 022 M2 K6. API assumptions (from the milestone text):
# - `coach lenses` runs the lenses job in this process (tests/test_cli_lenses.py);
# - `run_lenses` writes `repertoire_exits(game_id, ply, by_player, san, uci, ...)`
#   for a game of a colour with a file and leaves no row for a colour without one;
# - the exit is the first ply whose position before has a repertoire move and
#   whose position after is not in the file.
# The game (player White): 1. d4 Nf6 follow the file, 2. Nf3 leaves it (the file
# has only 2. c4 there), so the exit is the player's at ply 3.
def _exit_game_moves():
    board = chess.Board()
    moves = []
    for ply, uci in enumerate(["d2d4", "g8f6", "g1f3"], start=1):
        move = chess.Move.from_uci(uci)
        colour = "white" if board.turn == chess.WHITE else "black"
        fen = board.fen()
        san = board.san(move)
        moves.append((ply, colour, san, uci, fen, 50.0, 50.0, 0.0, None))
        board.push(move)
    return moves


def _exit_rows(game_id):
    conn = db_module.connect()
    try:
        return conn.execute(
            "SELECT ply, by_player, uci FROM repertoire_exits WHERE game_id = ?", (game_id,)
        ).fetchall()
    finally:
        conn.close()


def test_exits_follow_file(data_dir, monkeypatch):
    from test_jobs import _forbid_engine, _insert_analyzed_game

    game_id = _insert_analyzed_game("lichess", "alice", "rep00001", _exit_game_moves())
    started = _forbid_engine(monkeypatch)

    # With the White file stored, a lenses run gives the game its exit row.
    stored = runner.invoke(app, ["repertoire", "set", "--color", "white", str(WHITE_PGN)])
    assert stored.exit_code == 0, stored.output
    _finish_lenses_jobs()
    first = runner.invoke(app, ["lenses"])
    assert first.exit_code == 0, first.output
    assert [tuple(row) for row in _exit_rows(game_id)] == [(3, 1, "g1f3")]

    # With the file cleared, the next lenses run removes the row.
    cleared = runner.invoke(app, ["repertoire", "clear", "--color", "white"])
    assert cleared.exit_code == 0, cleared.output
    _finish_lenses_jobs()
    second = runner.invoke(app, ["lenses"])
    assert second.exit_code == 0, second.output
    assert _exit_rows(game_id) == []
    assert started == []
