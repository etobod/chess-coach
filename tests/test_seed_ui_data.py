import json
import re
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


def test_seed(tmp_path, monkeypatch):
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
            "SELECT id, played_at, eco, opening_name FROM games WHERE color = 'black'").fetchall()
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
    assert settings["openings.tree_min_games"] == 1
    stored = (folder / "repertoire" / "white.pgn").read_text(encoding="utf-8")
    assert stored.split() == "1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5 *".split()
    assert not (folder / "repertoire" / "black.pgn").exists()
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        exit_row = conn.execute(
            "SELECT e.ply, e.by_player, e.san, e.repertoire_moves_json FROM repertoire_exits e "
            "JOIN games g ON g.id = e.game_id WHERE g.source_game_id = 'mate0001'").fetchall()
    finally:
        conn.close()
    assert [(ply, by_player, san, json.loads(moves)) for ply, by_player, san, moves in exit_row] == [
        (3, 1, "Bc4", ["Nf3"])]

    second = _run(folder)
    assert second.returncode == 0, second.stderr
    assert _state(folder)[0] == games

    # Plan 025 M5 K4: exactly one `ok` explanation, under the real hash of its move's dossier, shown on its page.
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from fastapi.testclient import TestClient

    from chess_coach import db, i18n
    from chess_coach.ai import explain
    from chess_coach.lenses.facts import build_facts
    from chess_coach.settings import Settings
    from chess_coach.web.app import create_app

    settings = Settings.load()
    conn = db.connect()
    try:
        stored = conn.execute("SELECT input_hash, game_id, ply, status, text, model, language FROM explanations"
                              ).fetchall()
        assert len(stored) == 1, stored
        key, game_id, ply, status, text, model, language = stored[0]
        assert status == "ok" and text
        assert model == settings.field("ai.model").default
        assert language == explain.language(settings)
        engine_key = conn.execute("SELECT analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()[0]
        row = conn.execute("SELECT id, game_id, ply, lens, category, severity, details_json FROM mistakes"
                           " WHERE game_id = ? AND ply = ? ORDER BY id", (game_id, ply)).fetchone()
        assert row is not None
        facts = build_facts(conn, game_id, settings, engine_key)
        assert key == explain.input_hash(explain.dossier(facts, ply, row), explain.PROMPT_VERSION, model, language)
    finally:
        conn.close()

    page = TestClient(create_app(folder), base_url="http://127.0.0.1:8765").get(f"/games/{game_id}")
    assert page.status_code == 200, page.status_code
    html = page.text.replace("&#39;", "'").replace("&#34;", '"').replace("&quot;", '"').replace("&amp;", "&")
    t = i18n.translator(settings.get("ui.language"))
    assert text in html
    assert t("game.explain.mark") in html


def _utc_date(played_at):
    from datetime import datetime, timezone

    moment = datetime.fromisoformat(played_at.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).date()


def test_seed_relative_dates(tmp_path):
    """Plan 036 M4 K1: the three games are played 15, 8 and 1 days before today, in order, in distinct weeks."""
    from datetime import datetime, timedelta, timezone

    folder = tmp_path / "ui-game"
    before = datetime.now(timezone.utc).date()
    result = _run(folder)
    after = datetime.now(timezone.utc).date()
    assert result.returncode == 0, result.stderr

    # Source ids come from the fixtures' Site headers: blunder_game.pgn, mate_game.pgn, black_blunder_game.pgn.
    order = ["blund001", "mate0001", "blund002"]
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        rows = dict(conn.execute("SELECT source_game_id, played_at FROM games").fetchall())
    finally:
        conn.close()
    assert sorted(rows) == sorted(order), rows

    played = [rows[source] for source in order]
    dates = [_utc_date(value) for value in played]
    # The run may cross midnight UTC; the dates must match "today" taken on one side of it.
    expected = [[today - timedelta(days=days) for days in (15, 8, 1)] for today in {before, after}]
    assert dates in expected, (dates, expected)

    moments = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in played]
    moments = [m if m.tzinfo else m.replace(tzinfo=timezone.utc) for m in moments]
    assert moments[0] < moments[1] < moments[2], played

    weeks = [date.isocalendar()[:2] for date in dates]
    assert len(set(weeks)) == 3, weeks


def test_seed_spend(tmp_path, monkeypatch):
    """Plan 025 M6 K3: one `ai_usage` row of the current month, next to the one `ok` explanation."""
    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from datetime import datetime, timezone

    from chess_coach import db
    from chess_coach.ai import spend

    conn = db.connect()
    try:
        rows = conn.execute("SELECT cost_usd FROM ai_usage").fetchall()
        assert len(rows) == 1, rows
        assert rows[0][0] > 0, rows
        # The one row falls in this calendar month, so the spend line shows it.
        assert spend.month_spend(conn, datetime.now(timezone.utc)) == rows[0][0]
        assert conn.execute("SELECT status FROM explanations").fetchall() == [("ok",)]
    finally:
        conn.close()


def test_seed_note(tmp_path, monkeypatch):
    """Plan 029 M4 K5: one note, on game 3 ply 6 (its largest-swing key moment), shown on /games/3?ply=6."""
    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from html import unescape

    from fastapi.testclient import TestClient

    from chess_coach import db, notes
    from chess_coach.settings import Settings
    from chess_coach.web.app import create_app

    settings = Settings.load()
    conn = db.connect()
    try:
        stored = conn.execute("SELECT game_id, ply, text FROM notes").fetchall()
        assert len(stored) == 1, stored
        game_id, ply, text = stored[0]
        assert (game_id, ply) == (3, 6)
        assert text.strip()
        moments = notes.game_key_moments(conn, game_id, settings)
        swings = [moment for moment in moments if moment["win_drop"] is not None]
        assert swings, moments
        assert max(swings, key=lambda moment: moment["win_drop"])["ply"] == ply
    finally:
        conn.close()

    page = TestClient(create_app(folder), base_url="http://127.0.0.1:8765").get("/games/3?ply=6")
    assert page.status_code == 200, page.status_code
    box = re.search(rf'<textarea[^>]*id="note-{ply}-text"[^>]*>([^<]*)</textarea>', page.text)
    assert box is not None, "no note box on the move"
    assert unescape(box.group(1)) == text


def test_seed_review(tmp_path, monkeypatch):
    """Plan 029 M6 K6: the seeded note has one ok review under its real hash, shown on /games/3?ply=6."""
    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from html import unescape

    from fastapi.testclient import TestClient

    from chess_coach import db, notes
    from chess_coach.ai import explain, review
    from chess_coach.lenses.facts import build_facts
    from chess_coach.settings import Settings
    from chess_coach.web.app import create_app

    settings = Settings.load()
    conn = db.connect()
    try:
        rows = conn.execute("SELECT game_id, ply, input_hash, status, text FROM note_reviews").fetchall()
        assert len(rows) == 1, rows
        game_id, ply, key, status, text = rows[0]
        assert (game_id, ply, status) == (3, 6, "ok")
        note = notes.notes_of(conn, game_id)[ply]
        engine_key = conn.execute("SELECT analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()[0]
        facts = build_facts(conn, game_id, settings, engine_key)
        facts_of_note = review.dossier(facts, ply, note, settings)
        assert key == explain.input_hash(facts_of_note, review.PROMPT_VERSION, settings.get("ai.model"),
                                         explain.language(settings))
        assert review.check(text, facts_of_note, explain.language(settings)) == []
    finally:
        conn.close()

    page = TestClient(create_app(folder), base_url="http://127.0.0.1:8765").get("/games/3?ply=6")
    assert page.status_code == 200, page.status_code
    block = re.search(rf'data-note-review="{ply}".*?data-review-text[^>]*>(.*?)</', page.text, re.DOTALL)
    assert block is not None, "no review text under the note"
    assert unescape(block.group(1)).strip() == text
