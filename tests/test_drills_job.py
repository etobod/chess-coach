"""Plan 043 M3: the `drills` job, and when it is queued."""

import json
import os
from datetime import date, datetime, timezone
from html.parser import HTMLParser

import chess
from fastapi.testclient import TestClient

from chess_coach import db, jobs
from chess_coach.settings import Settings
from test_evaluate import _install_fake_engine

# API assumptions kept in one place (plan 043 M3 names the behaviour, not every call):
# - the job is queued with `jobs.queue("drills", {})` and run with `jobs.run_job(id)`;
#   `jobs.get_many([id])[0]` gives its `state` and its parsed `stats`;
# - the stats name the counts `candidates`, `added` and `not_unique`;
# - `queue_drills_on_start()` takes no argument and is found in `chess_coach.jobs`
#   (else in `chess_coach.drills`); what it returns is not checked, the `jobs` rows are;
# - `drill_checks` rows carry the candidate's `game_id` and `ply`;
# - the engine is found through `engine.path` or the data folder's own engine
#   (`engine_setup.find_engine`); the fake engine is started by the wrapper of
#   tests/test_evaluate.py and answers from its score table, best line first, scores
#   from the side to move's view;
# - a finished `analyze` job is stood in for by a runner in `jobs.RUNNERS` (as in
#   tests/test_jobs.py); the training group posts to `/settings/training`
#   (tests/web/test_settings_page.py), with the CSRF token of the page.

BASE_URL = "http://127.0.0.1:8765"
TRAINING_URL = "/settings/training"

# The player is White. Plies 5, 7, 9 are the player's blunder, mistake and inaccuracy;
# ply 6 is the opponent's blunder.
GAME_UCI = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "f8c5", "d2d3", "g8f6", "b1c3"]
QUALITY = {5: ("blunder", 35.0), 6: ("blunder", 35.0), 7: ("mistake", 25.0), 9: ("inaccuracy", 12.0)}
BLUNDER_PLY = 5
MISTAKE_PLY = 7
INACCURACY_PLY = 9
BLUNDER_BEST = "f1b5"
MISTAKE_BEST = "c2c3"
PGN = "1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5 4. d3 Nf6 5. Nc3 *"


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


def _boards_before():
    """{ply: the board before that ply is played}."""
    board = chess.Board()
    before = {}
    for ply, uci in enumerate(GAME_UCI, start=1):
        before[ply] = board.copy()
        board.push_uci(uci)
    return before


_BEFORE = _boards_before()

# Before the blunder one move is far better than the next (unique); before the
# mistake the two best lines are almost equal (not unique). White is to move in both.
SCORES = {
    _fen_key(_BEFORE[BLUNDER_PLY]): [
        {"cp": 500, "pv": [BLUNDER_BEST, "a7a6"]},
        {"cp": -200, "pv": ["f1c4", "f8c5"]},
    ],
    _fen_key(_BEFORE[MISTAKE_PLY]): [
        {"cp": 40, "pv": [MISTAKE_BEST, "g8f6"]},
        {"cp": 39, "pv": ["b1c3", "g8f6"]},
    ],
}


# ------------------------------------------------------------------ helpers


def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _save_settings(engine_path=None, **values):
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("profiles.current", "lichess:alice")
    settings.set("ui.language", "en")
    if engine_path is None:
        settings.set("engine.path", settings.field("engine.path").default)
    else:
        settings.set("engine.path", str(engine_path))
    for key, value in values.items():
        settings.set(key, value)
    settings.save()
    return settings


def _insert_game():
    """Alice's analysed game with the four marked moves; returns (profile id, game id)."""
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username, created_at) VALUES ('lichess', 'alice', '2026-01-01')"
        ).lastrowid
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, player_rating,"
            " opponent_rating, pgn, analyzed_at, analysis_engine_key)"
            " VALUES (?, 'drill001', '2026-12-01T10:00:00Z', 'white', 'loss', 1500, 1480, ?, ?, 'test-engine')",
            (profile_id, PGN, _now_text()),
        ).lastrowid
        for ply, uci in enumerate(GAME_UCI, start=1):
            board = _BEFORE[ply]
            color = "white" if ply % 2 else "black"
            quality, drop = QUALITY.get(ply, (None, 0.0))
            win_before = 50.0
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after,"
                " win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (game_id, ply, color, board.san(chess.Move.from_uci(uci)), uci, board.fen(),
                 win_before, win_before - drop, drop, quality),
            )
            if quality is not None and color == "white":
                conn.execute(
                    "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                    " VALUES (?, ?, 'other', 'other_opening', ?, ?)",
                    (game_id, ply, quality, json.dumps({"win_drop": drop, "phase": "opening"})),
                )
        conn.commit()
        return profile_id, game_id
    finally:
        conn.close()


def _drills():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT game_id, ply, best_move_uci FROM drills ORDER BY game_id, ply").fetchall()
    finally:
        conn.close()
    return [tuple(row) for row in rows]


def _drill_checks():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT game_id, ply FROM drill_checks").fetchall()
    finally:
        conn.close()
    return {tuple(row) for row in rows}


def _drills_jobs():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT id, state FROM jobs WHERE kind = 'drills' ORDER BY id").fetchall()
    finally:
        conn.close()
    return [tuple(row) for row in rows]


def _execute(sql, params=()):
    conn = db.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _forget_drills_jobs():
    _execute("DELETE FROM jobs WHERE kind = 'drills'")


def _set_job_state(job_id, state):
    now = _now_text()
    if state == "running":
        _execute("UPDATE jobs SET state = 'running', owner_pid = ?, started_at = ?, heartbeat_at = ? WHERE id = ?",
                 (os.getpid(), now, now, job_id))
    else:
        _execute("UPDATE jobs SET state = ?, finished_at = ? WHERE id = ?", (state, now, job_id))


def _run_drills():
    job_id = jobs.queue("drills", {})
    jobs.run_job(job_id)
    return jobs.get_many([job_id])[0]


def _queue_on_start():
    """`queue_drills_on_start()`, wherever the code keeps it (see the assumptions)."""
    function = getattr(jobs, "queue_drills_on_start", None)
    if function is None:
        from chess_coach import drills

        function = drills.queue_drills_on_start
    return function()


class _Forms(HTMLParser):
    """Every form's named controls, and the page's CSRF token."""

    def __init__(self):
        super().__init__()
        self.forms = []
        self.csrf = None
        self._form = None
        self._select = None
        self._textarea = None

    def handle_starttag(self, tag, attrs):
        attrs = {key: (value if value is not None else "") for key, value in attrs}
        name = attrs.get("name", "")
        token = attrs.get("value") or attrs.get("content")
        if "csrf" in name.lower() and token and self.csrf is None:
            self.csrf = (name, token)
        if tag == "form":
            self._form = []
            self.forms.append(self._form)
        elif self._form is None:
            return
        elif tag == "input":
            self._form.append(("input", attrs, None))
        elif tag == "select":
            self._select = []
            self._form.append(("select", attrs, self._select))
        elif tag == "option" and self._select is not None:
            self._select.append(attrs)
        elif tag == "textarea":
            self._textarea = []
            self._form.append(("textarea", attrs, self._textarea))

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._select = None
        elif tag == "textarea":
            self._textarea = None

    def handle_data(self, data):
        if self._textarea is not None:
            self._textarea.append(data)


def _form_values(form):
    """What a browser submits for the form without pressing a named button."""
    values = {}
    for tag, attrs, inner in form:
        name = attrs.get("name")
        if not name or "disabled" in attrs:
            continue
        if tag == "input":
            kind = attrs.get("type", "text").lower()
            if kind in ("submit", "button", "reset", "image", "file"):
                continue
            if kind in ("checkbox", "radio") and "checked" not in attrs:
                continue
            values.setdefault(name, []).append(attrs.get("value", "on" if kind in ("checkbox", "radio") else ""))
        elif tag == "select":
            chosen = [option for option in inner if "selected" in option] or inner[:1]
            for option in chosen:
                values.setdefault(name, []).append(option.get("value", ""))
        else:
            values.setdefault(name, []).append("".join(inner))
    return values


def _post_training(client, key, value):
    """Submit the training group as the page renders it, with `key` set to `value`."""
    page = client.get("/settings")
    assert page.status_code == 200, page.status_code
    parser = _Forms()
    parser.feed(page.text)
    parser.close()
    form = next((form for form in parser.forms if any(attrs.get("name") == key for _, attrs, _ in form)), None)
    assert form is not None, f"{key} is not inside a form"
    assert parser.csrf is not None, "no CSRF token on the page"
    values = _form_values(form)
    values[key] = [value]
    field, token = parser.csrf
    data = {name: (items if len(items) != 1 else items[0]) for name, items in values.items()}
    data[field] = token
    data["csrf_token"] = token
    response = client.post(TRAINING_URL, data=data, headers={"X-CSRF-Token": token}, follow_redirects=False)
    assert response.status_code in (200, 303), response.status_code
    return response


def _broken_engine(tmp_path):
    """A file that exists where an engine is looked for, but cannot be started."""
    folder = tmp_path / "broken_engine"
    folder.mkdir()
    path = folder / ("stockfish.exe" if os.name == "nt" else "stockfish")
    path.write_bytes(b"this is not an engine\x00\x01\x02")
    path.chmod(0o755)
    return path


# -------------------------------------------------------------------- tests


def test_drills_job_builds_unique_mistakes(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M3 K2: one drill, for the unique blunder, with its best move; a second run adds nothing."""
    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    _save_settings(engine_path=wrapper)
    _, game_id = _insert_game()

    first = _run_drills()

    assert first["state"] == "done", first
    assert _drills() == [(game_id, BLUNDER_PLY, BLUNDER_BEST)]
    stats = first["stats"]
    assert (stats["candidates"], stats["added"], stats["not_unique"]) == (2, 1, 1), stats

    second = _run_drills()

    assert second["state"] == "done", second
    assert second["stats"]["added"] == 0, second["stats"]
    assert _drills() == [(game_id, BLUNDER_PLY, BLUNDER_BEST)]


def test_drills_job_min_quality(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M3 K3: with `training.min_quality` at `inaccuracy` the same game gives three candidates."""
    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    _save_settings(engine_path=wrapper, **{"training.min_quality": "inaccuracy"})
    _insert_game()

    job = _run_drills()

    assert job["state"] == "done", job
    assert job["stats"]["candidates"] == 3, job["stats"]


def test_analyze_queues_drills(data_dir, tmp_path, fixtures_dir, monkeypatch):
    """Plan 043 M3 K4: a finished analyze job queues one drills job, not a second while it is queued.
    Plan 093 AC-07 (rewrites "a second one while it runs"): a running drills job takes the trigger in, so
    no second job is queued and the running one is flagged to look for new work again."""
    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    _save_settings(engine_path=wrapper)
    profile_id, _ = _insert_game()
    monkeypatch.setitem(jobs.RUNNERS, "analyze", lambda params, conn, settings, progress: {"games": 0})

    def finish_analyze():
        job_id = jobs.queue("analyze", {"profile_id": profile_id, "last": None})
        jobs.run_job(job_id)
        assert jobs.get_many([job_id])[0]["state"] == "done"

    assert _drills_jobs() == []
    finish_analyze()
    queued = _drills_jobs()
    assert [state for _, state in queued] == ["queued"]

    finish_analyze()
    assert _drills_jobs() == queued

    _set_job_state(queued[0][0], "running")
    finish_analyze()
    after = _drills_jobs()
    assert after == [(queued[0][0], "running")]
    conn = db.connect()
    try:
        assert conn.execute("SELECT recheck FROM jobs WHERE id = ?", (queued[0][0],)).fetchone()[0] == 1
    finally:
        conn.close()


# ------------------------------------------- plan 093: a running drills job takes triggers in


def test_drills_run_checks_candidate_that_came_in(data_dir, tmp_path, fixtures_dir):
    """Plan 093 AC-07: a finished analysis and a training change during a drills run add no queued drills
    job; a candidate that appeared during the run is checked by that same job before it ends."""
    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    settings = _save_settings(engine_path=wrapper)
    settings.set("training.min_quality", "mistake")
    settings.save()
    _, game_id = _insert_game()
    # Only the blunder qualifies when the run starts; the mistake arrives during it.
    _execute("UPDATE moves SET quality = NULL WHERE game_id = ? AND ply = ?", (game_id, MISTAKE_PLY))
    job_id = jobs.queue("drills", {})
    triggered = []

    def on_progress(done, total, message):
        if triggered:
            return
        triggered.append(True)
        _execute("UPDATE moves SET quality = 'mistake' WHERE game_id = ? AND ply = ?", (game_id, MISTAKE_PLY))
        jobs.queue_drills()  # what a finished analysis does
        jobs.queue_drills_if_changed({}, Settings.load())  # what a saved training change does
        assert _drills_jobs() == [(job_id, "running")]

    jobs.run_job(job_id, on_progress=on_progress)

    assert triggered
    assert _drills_jobs() == [(job_id, "done")]
    assert {(game_id, BLUNDER_PLY), (game_id, MISTAKE_PLY)} <= _drill_checks()
    assert (game_id, BLUNDER_PLY, BLUNDER_BEST) in _drills()


def test_drills_trigger_after_last_check_is_kept(data_dir, monkeypatch):
    """Plan 093 AC-08, AC-12: a trigger a running drills job takes in after its last check for work queues one
    drills job when it ends, whether it ends done or failed; with no trigger nothing follows."""
    data_dir.mkdir(parents=True, exist_ok=True)
    _save_settings()

    def quiet(params, conn, settings, progress):
        return {"candidates": 0, "added": 0, "not_unique": 0, "failed": []}

    def late_trigger(params, conn, settings, progress):
        jobs.queue_drills()
        return {"candidates": 0, "added": 0, "not_unique": 0, "failed": []}

    def trigger_then_fail(params, conn, settings, progress):
        jobs.queue_drills()
        raise RuntimeError("the engine stopped")

    expected = (("done",), ("done", "queued"), ("failed", "queued"))
    for runner, states in zip((quiet, late_trigger, trigger_then_fail), expected):
        _execute("DELETE FROM jobs")
        monkeypatch.setitem(jobs.RUNNERS, "drills", runner)
        job_id = jobs.queue("drills", {})
        try:
            jobs.run_job(job_id)
        except Exception:  # noqa: BLE001 - a failed job is checked through its stored row
            pass
        found = _drills_jobs()
        assert tuple(state for _, state in found) == states, (runner.__name__, found)
        assert found[0][0] == job_id


def test_drills_queued_for_old_games_and_settings(data_dir, tmp_path, fixtures_dir, monkeypatch):
    """Plan 043 M3 K6: drills jobs queued at the start and on a changed `training.min_quality`."""
    from chess_coach.drills import add_drill
    from chess_coach.web.app import create_app

    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    _save_settings(engine_path=wrapper)
    _, game_id = _insert_game()
    empty_path = tmp_path / "empty_path"
    empty_path.mkdir()

    # An analysed game whose blunder has no drill: one job.
    _queue_on_start()
    assert [state for _, state in _drills_jobs()] == ["queued"]

    # Every candidate is a drill: none.
    _forget_drills_jobs()
    conn = db.connect()
    try:
        add_drill(conn, game_id, BLUNDER_PLY, "auto", BLUNDER_BEST, date.today())
        add_drill(conn, game_id, MISTAKE_PLY, "auto", MISTAKE_BEST, date.today())
        conn.commit()
    finally:
        conn.close()
    _queue_on_start()
    assert _drills_jobs() == []
    _execute("DELETE FROM drills")

    # A changed `training.min_quality` posted: one job; posted unchanged: none.
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    assert Settings.load().get("training.min_quality") == "mistake"
    _post_training(client, "training.min_quality", "inaccuracy")
    assert Settings.load().get("training.min_quality") == "inaccuracy"
    assert [state for _, state in _drills_jobs()] == ["queued"]
    _forget_drills_jobs()
    _post_training(client, "training.min_quality", "inaccuracy")
    assert _drills_jobs() == []
    _save_settings(engine_path=wrapper, **{"training.min_quality": "mistake"})

    # After a run: a check row for the added and for the not-unique candidate,
    # and with those rows under the current key nothing more is queued.
    job = _run_drills()
    assert job["state"] == "done", job
    assert _drills() == [(game_id, BLUNDER_PLY, BLUNDER_BEST)]
    assert _drill_checks() == {(game_id, BLUNDER_PLY), (game_id, MISTAKE_PLY)}
    _forget_drills_jobs()
    _queue_on_start()
    assert _drills_jobs() == []

    # No engine found: nothing, even with the blunder back without a drill or a check.
    _execute("DELETE FROM drills")
    _execute("DELETE FROM drill_checks")
    _save_settings(engine_path=None)
    with monkeypatch.context() as local:
        local.setenv("PATH", str(empty_path))
        _queue_on_start()
    assert _drills_jobs() == []

    # An engine that fails to start: queued by the key alone, nothing raised, and the app still starts.
    _save_settings(engine_path=_broken_engine(tmp_path))
    _queue_on_start()
    assert [state for _, state in _drills_jobs()] == ["queued"]
    _forget_drills_jobs()
    with TestClient(create_app(data_dir), base_url=BASE_URL) as started:
        home = started.get("/")
        assert home.status_code == 200, home.status_code

    # A changed `training.min_quality` saved with no engine found: nothing.
    _save_settings(engine_path=None)
    _forget_drills_jobs()
    with monkeypatch.context() as local:
        local.setenv("PATH", str(empty_path))
        client = TestClient(create_app(data_dir), base_url=BASE_URL)
        _post_training(client, "training.min_quality", "inaccuracy")
    assert Settings.load().get("training.min_quality") == "inaccuracy"
    assert _drills_jobs() == []


def test_drills_job_skips_a_failing_candidate(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M3 review fix: one candidate that cannot be evaluated is skipped without a check row,
    and the later candidates are still checked."""
    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    _save_settings(engine_path=wrapper)
    _, game_id = _insert_game()
    _execute("UPDATE moves SET fen_before = 'not a fen' WHERE game_id = ? AND ply = ?", (game_id, BLUNDER_PLY))

    job = _run_drills()

    assert job["state"] == "done", job
    assert job["stats"]["failed"] == [[game_id, BLUNDER_PLY]]
    assert _drill_checks() == {(game_id, MISTAKE_PLY)}


def test_drills_added_queue_ai_pass(data_dir, tmp_path, fixtures_dir):
    """Plan 093 AC-06 (M5): a drills job that adds drills queues an AI pass for their ideas, with a key;
    one that adds none queues no pass."""
    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, SCORES)
    _save_settings(engine_path=wrapper, **{"ai.api_key": "sk-test"})
    _insert_game()

    def explain_states():
        conn = db.connect()
        try:
            return [row[0] for row in conn.execute("SELECT state FROM jobs WHERE kind = 'explain' ORDER BY id")]
        finally:
            conn.close()

    job = _run_drills()
    assert job["state"] == "done", job
    assert job["stats"]["added"] >= 1, job["stats"]
    assert explain_states() == ["queued"]

    _execute("UPDATE jobs SET state = 'done' WHERE kind = 'explain'")
    again = _run_drills()
    assert again["stats"]["added"] == 0, again["stats"]
    assert explain_states() == ["done"]
