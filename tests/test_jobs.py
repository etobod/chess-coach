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
