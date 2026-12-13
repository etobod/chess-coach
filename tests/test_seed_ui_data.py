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
    assert first.stdout.strip().splitlines()[-1] == "seeded 6 games"
    assert not (folder / "leftover.txt").exists()

    games, blunders, lines = _state(folder)
    assert len(games) == 6
    # The third game, the player as Black, has its own entry and a categorised mistake.
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        third = conn.execute(
            "SELECT id, played_at, eco, opening_name FROM games WHERE color = 'black' AND source_game_id = 'blund002'").fetchall()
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


def test_seed_explorer_cases(tmp_path, monkeypatch):
    """Plan 038 M5 K1: the seed holds an `other_*` row on a player middlegame inaccuracy, keeps its `ok`
    explanation on its game page, and holds a current `ok` `aimless_plan` review on a player phase-transition
    key moment with no mistakes row."""
    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from fastapi.testclient import TestClient

    from chess_coach import db, i18n, notes
    from chess_coach.ai import explain
    from chess_coach.lenses import cost
    from chess_coach.lenses.facts import build_facts
    from chess_coach.settings import Settings
    from chess_coach.web.app import create_app

    settings = Settings.load()
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "SELECT id FROM profiles WHERE source = 'lichess' AND username = 'alice'").fetchone()[0]

        def facts_of(game_id):
            engine_key = conn.execute(
                "SELECT analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()[0]
            facts = build_facts(conn, game_id, settings, engine_key)
            return facts, {ply.ply: ply for ply in facts.plies}

        # Case 1: an `other_*` mistakes row on a player middlegame ply whose quality is `inaccuracy`.
        candidates = conn.execute(
            "SELECT mk.game_id, mk.ply, mk.lens, mk.category, mv.quality FROM mistakes mk"
            " JOIN moves mv ON mv.game_id = mk.game_id AND mv.ply = mk.ply"
            " JOIN games g ON g.id = mk.game_id"
            " WHERE g.profile_id = ? AND mk.category LIKE 'other\\_%' ESCAPE '\\' AND mv.quality = 'inaccuracy'",
            (profile_id,)).fetchall()
        middlegame_rows = []
        for game_id, ply, lens, category, quality in candidates:
            facts, plies = facts_of(game_id)
            fact = plies[ply]
            if fact.color == facts.color and fact.phase == "middlegame":
                middlegame_rows.append((game_id, ply, lens, category, quality))
        assert middlegame_rows, candidates
        assert any(lens == "other" and category == "other_middlegame" and quality == "inaccuracy"
                   for _, _, lens, category, quality in middlegame_rows), middlegame_rows

        # Case 2: a current `ok` `aimless_plan` review on a player phase-transition key moment, no mistakes row.
        found = []
        for entry in cost.plan_reviews(conn, profile_id):
            if entry["category"] != "aimless_plan":
                continue
            game_id, ply = entry["game_id"], entry["ply"]
            if conn.execute("SELECT COUNT(*) FROM mistakes WHERE game_id = ? AND ply = ?",
                            (game_id, ply)).fetchone()[0]:
                continue
            moments = {moment["ply"]: moment for moment in notes.game_key_moments(conn, game_id, settings)}
            if ply not in moments or moments[ply]["kind"] not in ("middlegame", "endgame"):
                continue
            facts, plies = facts_of(game_id)
            if plies[ply].color != facts.color:
                continue
            found.append((game_id, ply))
        assert found, cost.plan_reviews(conn, profile_id)
        game_id, ply = found[0]
        # The review row itself: `ok`, of `aimless_plan`, written no earlier than the note it reviews.
        review_row = conn.execute(
            "SELECT r.status, r.category, r.text, r.created_at >= n.updated_at FROM note_reviews r"
            " JOIN notes n ON n.game_id = r.game_id AND n.ply = r.ply"
            " WHERE r.game_id = ? AND r.ply = ? AND r.status = 'ok' ORDER BY r.created_at DESC, r.id DESC",
            (game_id, ply)).fetchone()
        assert review_row is not None
        status, category, text, current = review_row
        assert (status, category, bool(current)) == ("ok", "aimless_plan", True)
        assert text and text.strip()

        # The seeded `ok` explanation stays under the real hash of its move's dossier.
        stored = conn.execute(
            "SELECT input_hash, game_id, ply, status, text, model, language FROM explanations WHERE status = 'ok'"
        ).fetchall()
        assert len(stored) == 1, stored
        key, explained_game, explained_ply, status, explanation, model, language = stored[0]
        assert explanation
        row = conn.execute("SELECT id, game_id, ply, lens, category, severity, details_json FROM mistakes"
                           " WHERE game_id = ? AND ply = ? ORDER BY id", (explained_game, explained_ply)).fetchone()
        assert row is not None
        facts, _ = facts_of(explained_game)
        assert key == explain.input_hash(explain.dossier(facts, explained_ply, row), explain.PROMPT_VERSION,
                                         model, language)
    finally:
        conn.close()

    page = TestClient(create_app(folder), base_url="http://127.0.0.1:8765").get(f"/games/{explained_game}")
    assert page.status_code == 200, page.status_code
    html = page.text.replace("&#39;", "'").replace("&#34;", '"').replace("&quot;", '"').replace("&amp;", "&")
    t = i18n.translator(settings.get("ui.language"))
    assert explanation in html
    assert t("game.explain.mark") in html


def _utc_date(played_at):
    from datetime import datetime, timezone

    moment = datetime.fromisoformat(played_at.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).date()


def test_seed_relative_dates(tmp_path):
    """Plan 036 M4 K1: the three games are played 15, 8 and 1 days before today, in order, in distinct weeks.

    Plan 038 M5: the fourth game is played on the third game's day, earlier, so the third stays the newest.
    Plan 046 M2: the fifth game, the thrown rook ending, is played 30 days before today."""
    from datetime import datetime, timedelta, timezone

    folder = tmp_path / "ui-game"
    before = datetime.now(timezone.utc).date()
    result = _run(folder)
    after = datetime.now(timezone.utc).date()
    assert result.returncode == 0, result.stderr

    # Source ids come from the fixtures' Site headers: blunder_game.pgn, mate_game.pgn, black_blunder_game.pgn.
    order = ["blund001", "mate0001", "blund002"]
    fourth = "middle01"
    fifth = "endgm001"
    sixth = "blund003"
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        rows = dict(conn.execute("SELECT source_game_id, played_at FROM games").fetchall())
    finally:
        conn.close()
    assert sorted(rows) == sorted([*order, fourth, fifth, sixth]), rows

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
    assert _utc_date(rows[fourth]) == dates[2]
    assert datetime.fromisoformat(rows[fourth].replace("Z", "+00:00")) < moments[2], rows
    assert _utc_date(rows[fifth]) in {today - timedelta(days=30) for today in {before, after}}, rows
    # The sixth game ends 20 minutes before the 8-day game starts, on the same day.
    assert _utc_date(rows[sixth]) == dates[1]
    sixth_moment = datetime.fromisoformat(rows[sixth].replace("Z", "+00:00"))
    assert (moments[1] - sixth_moment).total_seconds() == 20 * 60, rows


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
        # Plan 038 M5 adds a second note, the plan-only case, on the fourth game.
        stored = conn.execute("SELECT game_id, ply, text FROM notes WHERE game_id = 3").fetchall()
        assert len(stored) == 1, stored
        assert conn.execute("SELECT game_id FROM notes WHERE game_id != 3").fetchall() == [(4,)]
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


def test_seed_adds_drills(tmp_path, monkeypatch):
    """Plan 043 M3 K5: four drills for alice (two due on the seed day, one never reviewed, one due later,
    one in box 4); with the fake engine found, `queue_drills_on_start()` queues no job."""
    from datetime import date, datetime, timezone

    from test_drills_job import _queue_on_start

    folder = tmp_path / "ui-game"
    before = {date.today(), datetime.now(timezone.utc).date()}
    result = _run(folder)
    after = {date.today(), datetime.now(timezone.utc).date()}
    assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        rows = conn.execute(
            "SELECT d.due_on, d.reviews, d.box FROM drills d JOIN games g ON g.id = d.game_id"
            " JOIN profiles p ON p.id = g.profile_id WHERE p.username = 'alice' ORDER BY d.id").fetchall()
    finally:
        conn.close()
    assert len(rows) == 4, rows
    assert sum(1 for _, reviews, _ in rows if reviews == 0) == 1, rows
    assert sum(1 for _, _, box in rows if box == 4) == 1, rows

    def fits(day):
        today = day.isoformat()
        due_today = sum(1 for due_on, _, _ in rows if due_on[:10] == today)
        due_later = sum(1 for due_on, _, _ in rows if due_on[:10] > today)
        return due_today == 2 and due_later >= 1

    # The run may cross midnight; the seed day is today on one side of it, local or UTC.
    assert any(fits(day) for day in before | after), rows

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from chess_coach import db
    from chess_coach.settings import Settings

    from chess_coach import drills, jobs
    from chess_coach.engine.setup import find_engine

    # The seed's own engine, as saved in the folder's settings: its path is part of the check key.
    settings = Settings.load()
    engine_path = find_engine(settings)
    assert engine_path is not None, "the seeded folder has no engine of its own"
    key = drills.check_key(settings, engine_path)

    conn = db.connect()
    try:
        jobs_before = [tuple(row) for row in conn.execute("SELECT id, kind, state FROM jobs ORDER BY id").fetchall()]
        # Under the seed's own key no candidate is left: each qualifying move is a drill or has a check row.
        assert jobs._drill_candidates(conn, settings, key) == []
    finally:
        conn.close()

    _queue_on_start()

    conn = db.connect()
    try:
        jobs_after = [tuple(row) for row in conn.execute("SELECT id, kind, state FROM jobs ORDER BY id").fetchall()]
    finally:
        conn.close()
    assert jobs_after == jobs_before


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
        # Plan 038 M5 adds a second review, of the plan-only note on the fourth game.
        rows = conn.execute("SELECT game_id, ply, input_hash, status, text FROM note_reviews WHERE game_id = 3"
                            ).fetchall()
        assert len(rows) == 1, rows
        assert conn.execute("SELECT game_id FROM note_reviews WHERE game_id != 3").fetchall() == [(4,)]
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


# The fifth seeded game (plan 046 M2): `endgame_game.pgn`, a drawn rook endgame that was won.
ENDGAME_SOURCE = "endgm001"


def test_seed_endgame_game(tmp_path):
    """Plan 046 M2 K1: six analysed games; the endgame game has one `wasted_win` row with its `peak_ply`."""
    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        analysed = conn.execute("SELECT COUNT(*) FROM games WHERE analyzed_at IS NOT NULL").fetchone()[0]
        game = conn.execute("SELECT id, result, time_class, color FROM games WHERE source_game_id = ?",
                            (ENDGAME_SOURCE,)).fetchone()
        assert analysed == 6
        assert game is not None
        rows = conn.execute("SELECT ply, details_json FROM mistakes WHERE game_id = ? AND category = 'wasted_win'",
                            (game[0],)).fetchall()
    finally:
        conn.close()
    assert game[1:] == ("draw", "rapid", "white")
    assert len(rows) == 1, rows
    details = json.loads(rows[0][1])
    assert isinstance(details["peak_ply"], int)
    assert details["peak_ply"] < rows[0][0]


def test_seed_endgame_summary(tmp_path, monkeypatch):
    """Plan 046 M2 K2: the seeded profile's window has one thrown endgame win, a rook endgame, forcing."""
    from datetime import datetime, timezone

    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from chess_coach import db
    from chess_coach.lenses import dashboard, endgame_stats
    from chess_coach.settings import Settings

    settings = Settings.load()
    since, _ = dashboard.window(datetime.now(timezone.utc).date(), int(settings.get("dashboard.window_days")))
    conn = db.connect()
    try:
        profile_id = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
        games = endgame_stats.page_games(conn, profile_id, settings, since, "rapid")
        summary = endgame_stats.summary(games, settings)
        assert [(entry.type, entry.forcing) for entry in summary["thrown"]] == [("rook", True)]
        source = conn.execute("SELECT source_game_id FROM games WHERE id = ?",
                              (summary["thrown"][0].game_id,)).fetchone()[0]
    finally:
        conn.close()
    assert source == ENDGAME_SOURCE


def test_seed_answers(tmp_path, monkeypatch):
    """Plan 049 M5: one answer 12 days before the seed runs, the training start, and answers on three days of the
    last completed week; the drills keep their counts."""
    from datetime import date, timedelta

    folder = tmp_path / "ui-game"
    before = date.today()
    result = _run(folder)
    after = date.today()
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from chess_coach import db, drills

    conn = db.connect()
    try:
        profile_id = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM drills").fetchone()[0] == 4
        answered = [date.fromisoformat(day) for day, in conn.execute(
            "SELECT answered_on FROM drill_answers ORDER BY answered_on").fetchall()]
        start = drills.training_start(conn, profile_id)
        counts = {}
        for today in {before, after}:
            last_monday = today - timedelta(days=today.weekday() + 7)
            # On a Sunday the start answer (12 days ago) falls in the last completed week too.
            extra = 1 if last_monday <= today - timedelta(days=12) else 0
            counts[today] = (drills.answers(conn, profile_id, last_monday, last_monday + timedelta(days=7)),
                             (3 + extra, 3 + extra))
    finally:
        conn.close()
    assert len(answered) == 4, answered
    # The run may cross midnight; the seed day is today on one side of it.
    assert any(answered[0] == today - timedelta(days=12) and start == answered[0] for today in {before, after})
    assert any(found == expected for found, expected in counts.values()), counts


def test_seed_before_after(tmp_path, monkeypatch):
    """Plan 049 M5: before and after training over the seeded profile, for the week of the 8-day game, has four
    rows; the clock times of the 15-day and the sixth game give seconds per move on both sides, and the after
    games never reach the eval ply."""
    from datetime import datetime, timedelta, timezone

    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from chess_coach import db
    from chess_coach.lenses import weekly
    from chess_coach.settings import Settings

    settings = Settings.load()
    today = datetime.now(timezone.utc).date()
    conn = db.connect()
    try:
        profile_id = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
        found = weekly.before_after(conn, profile_id, settings, weekly.monday(today - timedelta(days=8)))
    finally:
        conn.close()
    assert found is not None
    assert (found.before_games, found.after_games) == (2, 2)
    rows = {row.key: row for row in found.rows}
    assert set(rows) == {"tactics_errors", "thrown_per_10", "eval_after_opening", "seconds_per_move"}
    key = "eval_after_opening"
    assert (rows[key].before, rows[key].after, rows[key].verdict) == (None, None, None), rows[key]
    for key in ("tactics_errors", "thrown_per_10", "seconds_per_move"):
        assert rows[key].before is not None and rows[key].after is not None, rows[key]
        assert rows[key].verdict in ("better", "worse", "same"), rows[key]


def test_seed_motifs(tmp_path, monkeypatch):
    """Plan 060 AC-16: the seeded explorer shows a motif row, and one seeded mistake's panel shows a missed and an
    allowed motif chip."""
    folder = tmp_path / "ui-game"
    result = _run(folder)
    assert result.returncode == 0, result.stderr

    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    from fastapi.testclient import TestClient

    from chess_coach.web.app import create_app

    client = TestClient(create_app(folder), base_url="http://127.0.0.1:8765")
    page = client.get("/mistakes")
    assert page.status_code == 200, page.status_code
    assert re.search(r'data-motif-row="(?:missed|allowed):\w+"', page.text), "no motif row on /mistakes"

    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        rows = conn.execute("SELECT game_id, ply, details_json FROM mistakes ORDER BY game_id, ply").fetchall()
    finally:
        conn.close()
    both = []
    for game_id, ply, details in rows:
        found = json.loads(details or "{}").get("motifs") or {}
        if found.get("missed") and found.get("allowed"):
            both.append((game_id, ply))
    assert both, "no seeded mistake has both a missed and an allowed tag"

    shown = []
    for game_id, ply in both:
        panel = client.get(f"/mistakes?time_class=all&item={game_id}-{ply}")
        assert panel.status_code == 200, panel.status_code
        selected = panel.text.split("data-selected-panel", 1)[-1]
        chips = re.findall(r'data-motif="(missed|allowed):\w+"', selected)
        if f"/games/{game_id}?ply={ply}" in selected and "missed" in chips and "allowed" in chips:
            shown.append((game_id, ply))
    assert shown, both


def test_seed_board_marks(tmp_path, monkeypatch):
    """Plan 065 M6 (AC-15): `/games/3?ply=6` opens with a user arrow and a user circle in two colours."""
    from fastapi.testclient import TestClient

    from chess_coach.web.app import create_app

    folder = tmp_path / "ui-game"
    folder.mkdir()
    assert _run(folder).returncode == 0
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))

    page = TestClient(create_app(folder), base_url="http://127.0.0.1:8765").get("/games/3?ply=6")

    assert page.status_code == 200, page.status_code
    found = re.search(r'<script type="application/json" id="game-data">(.*?)</script>', page.text, re.S)
    assert found, "no #game-data on the game page"
    marks = json.loads(found.group(1))["annotations"].get("6", [])
    arrows = [mark for mark in marks if mark["kind"] == "arrow"]
    circles = [mark for mark in marks if mark["kind"] == "circle"]
    assert arrows and circles, marks
    assert any(arrow["colour"] != circle["colour"] for arrow in arrows for circle in circles), marks
