import json
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"


def _run(folder):
    return subprocess.run([sys.executable, "-B", str(SCRIPT), str(folder)], capture_output=True, text=True,
                          timeout=300)


def _state(folder):
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        games = conn.execute(
            "SELECT source_game_id, analyzed_at IS NOT NULL FROM games ORDER BY source_game_id").fetchall()
        blunders = conn.execute("SELECT COUNT(*) FROM moves WHERE quality = 'blunder'").fetchone()[0]
        lines = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE pv_uci IS NOT NULL AND pv_uci NOT IN ('', '[]')").fetchone()[0]
    finally:
        conn.close()
    return games, blunders, lines


def test_seed(tmp_path):
    folder = tmp_path / "ui-game"
    folder.mkdir()
    (folder / "leftover.txt").write_text("old", encoding="utf-8")

    first = _run(folder)
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip().splitlines()[-1] == "seeded 3 games"
    assert not (folder / "leftover.txt").exists()

    games, blunders, lines = _state(folder)
    assert len(games) == 3
    # The third game, the player as Black, has its own entry and a categorised mistake.
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        third = conn.execute(
            "SELECT id, played_at, eco, opening_name FROM games WHERE played_at LIKE '2026-11-22%'").fetchall()
        assert len(third) == 1
        assert third[0][2:] == ("C50", "Italian Game")
        assert conn.execute("SELECT COUNT(*) FROM mistakes WHERE game_id = ?", (third[0][0],)).fetchone()[0] >= 1
    finally:
        conn.close()
    assert any(analysed for _, analysed in games)
    assert blunders >= 1
    assert lines >= 1
    settings = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
    assert settings["app.auto_sync_on_start"] is False
    assert settings["app.first_run_done"] is True

    second = _run(folder)
    assert second.returncode == 0, second.stderr
    assert _state(folder)[0] == games
