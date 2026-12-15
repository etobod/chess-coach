import json
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import httpx
import pytest

from chess_coach import db as db_module
from chess_coach import jobs
from chess_coach import analysis
from chess_coach.engine import evaluate as evaluate_module
from chess_coach.engine.evaluate import Evaluator
from chess_coach.sources import http
from test_analysis import (
    BLUNDER_ID,
    BLUNDER_PLIES,
    _analyzed_at,
    _blunder_setup,
    _close,
    _game_id,
    _go_count,
    _Interrupted,
    _StopAfter,
)
from test_engine_setup import RELEASE_URL, _archives, _files_under, _release_json

# API assumptions kept in one place (the milestone does not fix them):
# - jobs are queued by inserting a row into the `jobs` table of migration
#   0005 (the milestone names its columns, not the function that queues);
#   `params_json` of an `analyze` job is {"profile_id": <profiles.id>,
#   "last": null}, of a `setup_engine` job {};
# - `jobs.run_job(job_id)` opens its own connection and builds its own
#   Evaluator / PoliteClient from the saved settings and the data folder;
# - the start of the queue, where running jobs are checked and stale ones
#   requeued, is `jobs.start()`, and `jobs.stop()` stops the worker thread
#   (see `_start_queue` / `_stop_queue`);
# - `run_job` refusing a job held by another process may raise or return;
#   either is accepted, the row and the engine are checked instead;
# - the job's own Evaluator calls `Evaluator.evaluate(board)` per position,
#   and its PoliteClient is built as `PoliteClient(settings, conn, ...)` with
#   `transport` / `sleep` passed by keyword when given.

WAIT_SECONDS = 60
FINISHED = ("done", "failed", "cancelled")


# ------------------------------------------------------------------ helpers


def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _insert_job(kind, params, state="queued", owner_pid=None, heartbeat_at=None, started_at=None):
    conn = db_module.connect()
    try:
        cursor = conn.execute(
            "INSERT INTO jobs (kind, params_json, state, done, total, owner_pid,"
            " heartbeat_at, created_at, started_at) VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?)",
            (kind, json.dumps(params), state, owner_pid, heartbeat_at, _now_text(), started_at),
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def _job(job_id):
    conn = db_module.connect()
    try:
        row = conn.execute(
            "SELECT state, done, total, owner_pid, heartbeat_at, started_at"
            " FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, f"job {job_id} is gone"
    keys = ("state", "done", "total", "owner_pid", "heartbeat_at", "started_at")
    return dict(zip(keys, row))


def _wait_finished(job_id):
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        job = _job(job_id)
        if job["state"] in FINISHED:
            return job
        time.sleep(0.1)
    return _job(job_id)


def _start_queue():
    jobs.start()


def _stop_queue():
    jobs.stop()


def _position_rows():
    conn = db_module.connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    finally:
        conn.close()


def _game_analyzed_at(source_game_id):
    conn = db_module.connect()
    try:
        return _analyzed_at(conn, _game_id(conn, source_game_id))
    finally:
        conn.close()


def _dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _run_in_thread(job_id):
    """Run `run_job` in its own thread; returns (thread, errors list)."""
    errors = []

    def target():
        try:
            jobs.run_job(job_id)
        except jobs.Cancelled:
            pass
        except BaseException as error:  # reported in the test thread
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, errors


# -------------------------------------------------------------------- tests


def test_job_runs_to_done(data_dir, tmp_path, fixtures_dir):
    _, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)
    job_id = _insert_job("analyze", {"profile_id": profile_id, "last": None})

    jobs.run_job(job_id)

    job = _job(job_id)
    assert job["state"] == "done"
    assert job["total"] > 0
    assert job["done"] == job["total"]
    # The job really analysed the game.
    assert _game_analyzed_at(BLUNDER_ID) is not None
    assert _go_count(count_file) == BLUNDER_PLIES + 1


def test_resume_after_restart(data_dir, tmp_path, fixtures_dir):
    settings, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)

    # A run cut after 3 positions: those 3 are in the cache.
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        with pytest.raises(_Interrupted):
            analysis.analyze_game(
                _game_id(conn, BLUNDER_ID), _StopAfter(evaluator, 3), settings, conn
            )
    finally:
        _close(evaluator)
        conn.close()
    assert _go_count(count_file) == 3

    # Its job was left `running` by a process that is gone.
    job_id = _insert_job(
        "analyze",
        {"profile_id": profile_id, "last": None},
        state="running",
        owner_pid=_dead_pid(),
        started_at=_now_text(),
    )

    _start_queue()
    try:
        job = _wait_finished(job_id)
    finally:
        _stop_queue()

    assert job["state"] == "done"
    assert job["done"] == job["total"]
    assert _game_analyzed_at(BLUNDER_ID) is not None
    # Only the positions not cached before reached the engine.
    assert _go_count(count_file) == BLUNDER_PLIES + 1


def test_cancel(data_dir, tmp_path, fixtures_dir, monkeypatch):
    # --- during an analysis
    _, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)
    job_id = _insert_job("analyze", {"profile_id": profile_id, "last": None})

    original_evaluate = evaluate_module.Evaluator.evaluate
    reached = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def gated_evaluate(self, board):
        calls["n"] += 1
        if calls["n"] == 4:
            # Three positions are done; hold the fourth until cancel is sent.
            reached.set()
            release.wait(WAIT_SECONDS)
        return original_evaluate(self, board)

    monkeypatch.setattr(evaluate_module.Evaluator, "evaluate", gated_evaluate)

    thread, errors = _run_in_thread(job_id)
    try:
        assert reached.wait(WAIT_SECONDS), "the analysis never reached its fourth position"
        jobs.cancel(job_id)
    finally:
        release.set()
        thread.join(WAIT_SECONDS)
    assert not thread.is_alive()
    if errors:
        raise errors[0]

    job = _job(job_id)
    assert job["state"] == "cancelled"
    # It stopped at the next position at the latest: of 8 positions, at most
    # the 3 before the cancel and the one being evaluated reached the engine.
    assert _go_count(count_file) <= 4
    assert _position_rows() <= 4
    assert _game_analyzed_at(BLUNDER_ID) is None

    monkeypatch.setattr(evaluate_module.Evaluator, "evaluate", original_evaluate)

    # --- during a setup_engine download
    archives = _archives()
    release_json = _release_json(archives)
    chunk_sent = threading.Event()
    resume = threading.Event()

    class _GatedStream(httpx.SyncByteStream):
        """Yields the first chunk, then waits until the test has cancelled."""

        def __init__(self, body):
            self._body = body

        def __iter__(self):
            step = 256
            for index, start in enumerate(range(0, len(self._body), step)):
                if index == 1:
                    chunk_sent.set()
                    resume.wait(WAIT_SECONDS)
                yield self._body[start : start + step]

    def handler(request):
        url = str(request.url)
        if url == RELEASE_URL:
            return httpx.Response(200, json=release_json)
        if url in archives:
            body = archives[url]
            return httpx.Response(
                200,
                stream=_GatedStream(body),
                headers={"Content-Length": str(len(body))},
            )
        return httpx.Response(404)

    original_init = http.PoliteClient.__init__

    def init_with_mock(self, *args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        kwargs.setdefault("sleep", lambda seconds: None)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(http.PoliteClient, "__init__", init_with_mock)

    setup_id = _insert_job("setup_engine", {})
    thread, errors = _run_in_thread(setup_id)
    try:
        assert chunk_sent.wait(WAIT_SECONDS), "the download never started"
        jobs.cancel(setup_id)
    finally:
        resume.set()
        thread.join(WAIT_SECONDS)
    assert not thread.is_alive()
    if errors:
        raise errors[0]

    assert _job(setup_id)["state"] == "cancelled"
    assert _files_under(data_dir / "engine") == []


def test_running_job_of_live_process_not_requeued(data_dir, tmp_path, fixtures_dir):
    _, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)

    # A finished job gives a heartbeat written by the code itself, seconds old.
    first_id = _insert_job("analyze", {"profile_id": profile_id, "last": None})
    jobs.run_job(first_id)
    first = _job(first_id)
    assert first["state"] == "done"
    fresh = first["heartbeat_at"] if first["heartbeat_at"] is not None else first["started_at"]
    assert fresh is not None

    # Forget the analysis, so any run of the held job would reach the engine.
    conn = db_module.connect()
    try:
        conn.execute("DELETE FROM positions")
        conn.execute("UPDATE games SET analyzed_at = NULL")
        conn.commit()
    finally:
        conn.close()
    go_before = _go_count(count_file)

    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    try:
        held_id = _insert_job(
            "analyze",
            {"profile_id": profile_id, "last": None},
            state="running",
            owner_pid=owner.pid,
            heartbeat_at=fresh,
            started_at=fresh,
        )
        held = _job(held_id)

        _start_queue()
        try:
            time.sleep(2)
            after_start = _job(held_id)
        finally:
            _stop_queue()

        # Not requeued, not taken over by this process.
        assert after_start == held
        assert _go_count(count_file) == go_before

        # run_job refuses it: it may raise or return, but it runs nothing.
        try:
            jobs.run_job(held_id)
        except (TypeError, AttributeError, NameError, sqlite3.Error):
            raise
        except Exception:
            pass

        assert _job(held_id) == held
        assert _go_count(count_file) == go_before
        assert _game_analyzed_at(BLUNDER_ID) is None
    finally:
        owner.kill()
        owner.wait()


def test_no_duplicate_jobs(data_dir):
    first = jobs.queue("sync", {"profile_id": 1})
    again = jobs.queue("sync", {"profile_id": 1})
    other = jobs.queue("sync", {"profile_id": 2})

    assert again == first
    assert other != first
    conn = db_module.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'sync'").fetchone()[0] == 2
    finally:
        conn.close()


def test_timing_recorded(data_dir, tmp_path, fixtures_dir):
    settings, count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)

    # Three positions are cached before the job, so the job's engine evaluates the other five.
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        with pytest.raises(_Interrupted):
            analysis.analyze_game(
                _game_id(conn, BLUNDER_ID), _StopAfter(evaluator, 3), settings, conn
            )
    finally:
        _close(evaluator)
        conn.close()

    job_id = jobs.queue("analyze", {"profile_id": profile_id, "last": None})
    jobs.run_job(job_id)

    conn = db_module.connect()
    try:
        state, stats_json = conn.execute(
            "SELECT state, stats_json FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    finally:
        conn.close()
    assert state == "done"
    stats = json.loads(stats_json)
    assert stats["engine_positions"] == BLUNDER_PLIES + 1 - 3
    assert _go_count(count_file) == BLUNDER_PLIES + 1
    assert isinstance(stats["seconds_per_position"], float)
    assert stats["seconds_per_position"] > 0


def test_history_size(data_dir):
    from chess_coach.settings import Settings

    settings = Settings.load()
    settings.set("jobs.history_size", 3)
    settings.save()
    finished = [
        _insert_job("sync", {"profile_id": n}, state="done", started_at=_now_text())
        for n in range(5)
    ]
    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET finished_at = datetime('now')")
        conn.commit()
    finally:
        conn.close()

    snap = jobs.snapshot()

    assert snap["active"] is None
    assert [job["id"] for job in snap["history"]] == list(reversed(finished))[:3]


# --------------------------------------------- plan 019 M4: the lenses job

import re as _re
from html.parser import HTMLParser as _HTMLParser
from pathlib import Path as _Path

import chess as _chess
import chess.engine as _chess_engine
from fastapi.testclient import TestClient as _TestClient

import chess_coach as _chess_coach
from chess_coach.settings import Settings as _Settings

# API assumptions (plan 019 M4 fixes the kind `lenses`, its params `{}` and that
# it recomputes every analysed game of every profile without the engine):
# - games and moves are inserted by hand with the columns tests/test_lenses.py
#   uses, plus `analyzed_at` and `analysis_engine_key`; a game's `color` is the
#   player's colour; `mistakes` rows carry `ply`, `lens`, `category`, `severity`;
# - with no lens matching (no clock, no tension, no captures, no engine lines,
#   no opponent moves, no endgame, no eval) every qualifying move gets its
#   "other" category, `other_middlegame` for a middlegame move (as in test_lenses.py);
# - default thresholds make a 35 pp drop a blunder, 25 pp a mistake and
#   12 pp an inaccuracy (tests/test_lenses.py);
# - the Jobs page is `/jobs` of `create_app(data_dir)` at host 127.0.0.1:8765
#   (tests/web/test_jobs_page.py) and lists finished jobs with their kind text
#   `jobs.kind.lenses` and result text `jobs.result.lenses`; a placeholder in
#   the result text is `{name}`, `%(name)s`, `%s` or `%d`.

_LOCALES = _Path(_chess_coach.__file__).parent / "locales"
_MIDDLE_W21 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 21"
_MIDDLE_W22 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 22"
_MIDDLE_W23 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 23"
_START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


def _hand_move(ply, fen, uci, win_before, win_drop, quality):
    board = _chess.Board(fen)
    return (ply, "white", board.san(_chess.Move.from_uci(uci)), uci, fen,
            win_before, win_before - win_drop, win_drop, quality)


# The player is White. Ply 1 an opening move without a drop; ply 41 a blunder
# (35 pp), ply 43 an inaccuracy (12 pp), ply 45 a mistake (25 pp), all middlegame.
LENSES_GAME_MOVES = [
    _hand_move(1, _START, "e2e4", 50.0, 0.0, None),
    _hand_move(41, _MIDDLE_W21, "g1f3", 60.0, 35.0, "blunder"),
    _hand_move(43, _MIDDLE_W22, "b1c3", 55.0, 12.0, "inaccuracy"),
    _hand_move(45, _MIDDLE_W23, "d2d4", 50.0, 25.0, "mistake"),
]


def _insert_analyzed_game(source, username, source_game_id, moves=LENSES_GAME_MOVES):
    """A profile (made when missing) with one analysed game; returns the game id."""
    conn = db_module.connect()
    try:
        row = conn.execute(
            "SELECT id FROM profiles WHERE source = ? AND username = ?", (source, username)
        ).fetchone()
        if row is None:
            profile_id = conn.execute(
                "INSERT INTO profiles (source, username) VALUES (?, ?)", (source, username)
            ).lastrowid
        else:
            profile_id = row[0]
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, color, result, player_rating,"
            " opponent_rating, pgn, analyzed_at, analysis_engine_key)"
            " VALUES (?, ?, 'white', 'loss', 1500, 1480, '', ?, 'test-engine')",
            (profile_id, source_game_id, _now_text()),
        ).lastrowid
        for move in moves:
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before,"
                " win_after, win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (game_id, *move),
            )
        conn.commit()
        return game_id
    finally:
        conn.close()


def _mistake_rows(game_id):
    conn = db_module.connect()
    try:
        return conn.execute(
            "SELECT ply, lens, category, severity FROM mistakes WHERE game_id = ? ORDER BY ply",
            (game_id,),
        ).fetchall()
    finally:
        conn.close()


def _forbid_engine(monkeypatch):
    """Record every attempt to build an Evaluator or start a UCI engine."""
    started = []

    def no_evaluator(self, *args, **kwargs):
        started.append("Evaluator")
        raise AssertionError("the lenses job built an Evaluator")

    def no_engine(*args, **kwargs):
        started.append("engine")
        raise AssertionError("the lenses job started an engine")

    monkeypatch.setattr(evaluate_module.Evaluator, "__init__", no_evaluator)
    monkeypatch.setattr(_chess_engine.SimpleEngine, "popen_uci", no_engine)
    return started


class _Text(_HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _visible_text(html):
    parser = _Text()
    parser.feed(html)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _template_numbers(template, text):
    """The numbers filling the template's placeholders where it occurs in `text`."""
    placeholder = _re.compile(r"\{[^{}]*\}|%\([^)]*\)[sd]|%[sd]")
    pieces = placeholder.split(" ".join(template.split()))
    pattern = r"(\d+)".join(_re.escape(piece) for piece in pieces)
    match = _re.search(pattern, text)
    assert match is not None, f"the result text {template!r} is not on the page:\n{text}"
    return [int(value) for value in match.groups()]


def test_lenses_job(data_dir, monkeypatch):
    alice_game = _insert_analyzed_game("lichess", "alice", "lens0001")
    bob_game = _insert_analyzed_game("chesscom", "bob", "lens0002")
    # Rows left by an earlier run with other settings: rewritten by the job.
    conn = db_module.connect()
    try:
        for game_id in (alice_game, bob_game):
            conn.execute(
                "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                " VALUES (?, 1, 'other', 'other_opening', 'game', '{}')",
                (game_id,),
            )
        conn.commit()
    finally:
        conn.close()

    settings = _Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("profiles.current", "lichess:alice")
    settings.set("ui.language", "en")
    settings.set("lenses.min_quality", "inaccuracy")
    settings.set("thresholds.mistake_pp", 26)
    settings.save()
    started = _forbid_engine(monkeypatch)

    job_id = jobs.queue("lenses", {})
    jobs.run_job(job_id)

    assert _job(job_id)["state"] == "done"
    assert started == []
    # Both profiles' games: the inaccuracy now has a row (min_quality), the 25 pp
    # move is downgraded to an inaccuracy (mistake_pp 26), the stale row is gone.
    expected = [
        (41, "other", "other_middlegame", "blunder"),
        (43, "other", "other_middlegame", "inaccuracy"),
        (45, "other", "other_middlegame", "inaccuracy"),
    ]
    assert _mistake_rows(alice_game) == expected
    assert _mistake_rows(bob_game) == expected
    conn = db_module.connect()
    try:
        qualities = conn.execute(
            "SELECT quality FROM moves WHERE ply = 45 ORDER BY game_id"
        ).fetchall()
    finally:
        conn.close()
    assert [row[0] for row in qualities] == ["inaccuracy", "inaccuracy"]

    # Its texts exist in both languages.
    for language in ("en", "pl"):
        catalogue = json.loads((_LOCALES / f"{language}.json").read_text(encoding="utf-8"))
        for key in ("jobs.kind.lenses", "jobs.result.lenses"):
            assert catalogue.get(key, "").strip(), f"{key} missing in {language}.json"

    # The Jobs page shows the finished job with its kind and result texts:
    # 2 games done, 6 mistakes written.
    from chess_coach.web.app import create_app

    data_dir.mkdir(parents=True, exist_ok=True)
    client = _TestClient(create_app(data_dir), base_url="http://127.0.0.1:8765")
    page = client.get("/jobs")
    assert page.status_code == 200, page.status_code
    text = _visible_text(page.text)
    assert "jobs.kind.lenses" not in text and "jobs.result.lenses" not in text
    english = json.loads((_LOCALES / "en.json").read_text(encoding="utf-8"))
    assert " ".join(english["jobs.kind.lenses"].split()) in text, text
    numbers = _template_numbers(english["jobs.result.lenses"], text)
    assert 6 in numbers, numbers
    assert set(numbers) <= {2, 6}, numbers


def test_lenses_job_skips_broken_game(data_dir, monkeypatch):
    # Plan 019 final review: one game that cannot be read keeps its rows; the later ones are recomputed.
    broken = _insert_analyzed_game("lichess", "alice", "lens0003")
    good = _insert_analyzed_game("lichess", "alice", "lens0004")
    conn = db_module.connect()
    try:
        conn.execute("UPDATE moves SET fen_before = 'not a fen' WHERE game_id = ?", (broken,))
        conn.commit()
    finally:
        conn.close()
    settings = _Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("lenses.min_quality", "inaccuracy")
    settings.save()
    _forbid_engine(monkeypatch)

    job_id = jobs.queue("lenses", {})
    jobs.run_job(job_id)

    job = jobs.get_many([job_id])[0]
    assert job["state"] == "done", job
    assert job["stats"]["failed_games"] == [broken]
    assert job["stats"]["games"] == 1
    assert _mistake_rows(broken) == []
    assert len(_mistake_rows(good)) == 3


def test_lenses_job_skips_game_with_any_error(data_dir, monkeypatch):
    # Plan 019 final review round 2: any error of one game's stored data, not only a bad FEN,
    # leaves the later games recomputed.
    broken = _insert_analyzed_game("lichess", "alice", "lens0005")
    good = _insert_analyzed_game("lichess", "alice", "lens0006")
    settings = _Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("lenses.min_quality", "inaccuracy")
    settings.save()
    _forbid_engine(monkeypatch)
    real = jobs.run_lenses

    def flaky(conn, game_id, settings, engine_key):
        if game_id == broken:
            raise KeyError("missing")
        return real(conn, game_id, settings, engine_key)

    monkeypatch.setattr(jobs, "run_lenses", flaky)

    job_id = jobs.queue("lenses", {})
    jobs.run_job(job_id)

    job = jobs.get_many([job_id])[0]
    assert job["state"] == "done", job
    assert job["stats"]["failed_games"] == [broken]
    assert len(_mistake_rows(good)) == 3


def _lenses_job_with(monkeypatch, error_for):
    settings = _Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.save()
    _forbid_engine(monkeypatch)
    real = jobs.run_lenses

    def flaky(conn, game_id, settings, engine_key):
        error = error_for(game_id)
        if error is not None:
            raise error
        return real(conn, game_id, settings, engine_key)

    monkeypatch.setattr(jobs, "run_lenses", flaky)
    job_id = jobs.queue("lenses", {})
    jobs.run_job(job_id)
    return jobs.get_many([job_id])[0]


def test_lenses_job_fails_on_database_error(data_dir, monkeypatch):
    # Plan 019 final review round 4: a database error is not one game's fault; the job fails.
    first = _insert_analyzed_game("lichess", "alice", "lens0007")
    _insert_analyzed_game("lichess", "alice", "lens0008")
    job = _lenses_job_with(
        monkeypatch, lambda game_id: sqlite3.OperationalError("database is locked") if game_id == first else None)
    assert job["state"] == "failed", job
    assert "database is locked" in job["message"]


def test_lenses_job_fails_when_every_game_fails(data_dir, monkeypatch):
    # Plan 019 final review round 4: every game failing is a broken recompute, not "done".
    _insert_analyzed_game("lichess", "alice", "lens0009")
    _insert_analyzed_game("lichess", "alice", "lens0010")
    job = _lenses_job_with(monkeypatch, lambda game_id: TypeError("lens bug"))
    assert job["state"] == "failed", job


# ---------------------------------------------------- plan 025 M4: explain after analysis


def _explain_jobs():
    conn = db_module.connect()
    try:
        return conn.execute("SELECT id, state FROM jobs WHERE kind = 'explain' ORDER BY id").fetchall()
    finally:
        conn.close()


def test_explain_queued_after_lenses(data_dir, monkeypatch):
    """Plan 025 M4 K5: a finished analyze or lenses job queues one explain job, only with a key."""
    monkeypatch.setitem(jobs.RUNNERS, "analyze", lambda params, conn, settings, progress: {"games": 0})
    monkeypatch.setitem(jobs.RUNNERS, "lenses", lambda params, conn, settings, progress: {"games": 0})

    # Without a key: nothing is queued.
    jobs.run_job(_insert_job("lenses", {}))
    assert _explain_jobs() == []

    settings = _Settings.load()
    settings.set("ai.api_key", "sk-test")
    settings.save()

    jobs.run_job(_insert_job("analyze", {"profile_id": 1, "last": None}))
    queued = _explain_jobs()
    assert [state for _, state in queued] == ["queued"]

    # A second finish while that one is queued adds none.
    jobs.run_job(_insert_job("lenses", {}))
    assert _explain_jobs() == queued

    # Once it has run, a finished lenses job queues a new one.
    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (queued[0][0],))
        conn.commit()
    finally:
        conn.close()
    jobs.run_job(_insert_job("lenses", {}))
    assert [state for _, state in _explain_jobs()] == ["done", "queued"]


def test_explain_queued_on_setting_change(data_dir):
    """Plan 025 final review: entering the key queues one explain job. Plan 093 AC-05, AC-11: so do a raised
    budget and a changed budget action; the model, the language, a lower budget and `notes.*` do not."""
    settings = _Settings.load()
    before = jobs.explain_values(settings)
    # No change: nothing is queued.
    assert jobs.queue_explain_if_changed(before, settings) is None
    assert _explain_jobs() == []

    # A change without a key queues nothing either.
    settings.set("ui.language", "pl" if settings.get("ui.language") != "pl" else "en")
    settings.save()
    assert jobs.queue_explain_if_changed(before, settings) is None
    assert _explain_jobs() == []

    before = jobs.explain_values(settings)
    settings.set("ai.api_key", "sk-test")
    settings.save()
    job_id = jobs.queue_explain_if_changed(before, settings)
    assert job_id is not None
    assert _explain_jobs() == [(job_id, "queued")]

    # Plan 093 AC-05, AC-11 (rewrites "another model or language queues one", as plan 093's Risks say).
    from chess_coach.ai import models as ai_models

    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()

    def change(key, value):
        before = jobs.explain_values(settings)
        settings.set(key, value)
        settings.save()
        return jobs.queue_explain_if_changed(before, settings)

    # With the key set, none of these queues a job: model, language, a lower budget, notes.*, other groups.
    budget = float(settings.get("ai.monthly_budget_usd"))
    for key, value in (("ai.model", next(m for m in ai_models.ids() if m != settings.get("ai.model"))),
                       ("ai.explanation_language", "pl" if settings.get("ai.explanation_language") != "pl"
                        else "en"),
                       ("ai.monthly_budget_usd", budget + 10.0),
                       ("ai.monthly_budget_usd", budget + 5.0),
                       ("notes.trend_plies", int(settings.get("notes.trend_plies")) + 1),
                       ("notes.max_chars", int(settings.get("notes.max_chars")) + 50),
                       ("engine.depth", int(settings.get("engine.depth")) + 1)):
        result = change(key, value)
        if (key, value) == ("ai.monthly_budget_usd", budget + 10.0):
            # The raise queues one; it is finished before the next change.
            assert result is not None
            conn = db_module.connect()
            try:
                conn.execute("UPDATE jobs SET state = 'done' WHERE kind = 'explain'")
                conn.commit()
            finally:
                conn.close()
            continue
        assert result is None, key
        assert all(state == "done" for _, state in _explain_jobs()), (key, _explain_jobs())

    # A changed budget action queues one; so does a new non-empty key; removing the key does not.
    other_action = next(a for a in settings.field("ai.budget_action").choices
                        if a != settings.get("ai.budget_action"))
    assert change("ai.budget_action", other_action) is not None
    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done' WHERE kind = 'explain'")
        conn.commit()
    finally:
        conn.close()
    assert change("ai.api_key", "sk-other") is not None
    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done' WHERE kind = 'explain'")
        conn.commit()
    finally:
        conn.close()
    assert change("ai.api_key", "") is None
    assert all(state == "done" for _, state in _explain_jobs())
