"""Regressions found in the final review of plan 006."""

import os
import time

import chess
import httpx
import pytest
from typer.testing import CliRunner

from chess_coach import db as db_module
from chess_coach import jobs
from chess_coach.cli import app
from chess_coach.engine.evaluate import EngineFailed, Evaluator
from chess_coach.settings import Settings
from chess_coach.sources import http
from chess_coach.sources.common import ImportResult
from test_analysis import _blunder_setup, _close
from test_jobs import _dead_pid, _insert_job, _job, _now_text, _wait_finished

runner = CliRunner()
URL = "https://example.org/archive"


def _poll_every_second():
    settings = Settings.load()
    settings.set("jobs.poll_seconds", 1)
    settings.set("import.contact", "player@example.org")
    settings.save()


def _live_running(kind, params):
    """A running job held by this (live) process with a fresh heartbeat: never requeued."""
    now = _now_text()
    return _insert_job(kind, params, state="running", owner_pid=os.getpid(), heartbeat_at=now, started_at=now)


def _mock_transport(monkeypatch, handler):
    original_init = http.PoliteClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["sleep"] = lambda seconds: None
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(http.PoliteClient, "__init__", init)


def _request_cancel(job_id):
    conn = db_module.connect()
    try:
        conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()


def test_worker_requeues_a_job_left_by_a_dead_process(data_dir, monkeypatch):
    _poll_every_second()
    monkeypatch.setattr(jobs, "sync_profile", lambda *args, **kwargs: ImportResult())
    jobs.start()
    try:
        # Left `running` by a process that died after the worker started.
        _insert_job(
            "sync", {"profile_id": 1}, state="running", owner_pid=_dead_pid(),
            heartbeat_at=_now_text(), started_at=_now_text(),
        )
        new = jobs.queue("sync", {"profile_id": 1, "again": True})
        job = _wait_finished(new)
    finally:
        jobs.stop()

    assert job["state"] == "done"


def test_cli_never_withdraws_a_job_it_did_not_queue(data_dir, tmp_path, fixtures_dir):
    _, _, profile_id = _blunder_setup(tmp_path, fixtures_dir)
    _live_running("analyze", {"profile_id": profile_id, "last": 5})
    # Queued earlier from elsewhere (the web page) with the same params the CLI asks for.
    theirs = _insert_job("analyze", {"profile_id": profile_id, "last": None})

    result = runner.invoke(app, ["analyze", "--profile", "lichess:alice"])

    assert result.exit_code == 1, result.output
    assert _job(theirs)["state"] == "queued"


def test_engine_restarts_after_a_crash(data_dir, tmp_path, fixtures_dir):
    settings, _, _ = _blunder_setup(tmp_path, fixtures_dir)
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        board = chess.Board()
        evaluator.evaluate(board)
        evaluator._engine.close()  # the engine process is gone, as after a crash
        board.push_uci("e2e4")
        with pytest.raises(EngineFailed):
            evaluator.evaluate(board)

        # The next position gets a fresh engine instead of the dead one.
        assert evaluator.evaluate(board).source == "engine"
    finally:
        _close(evaluator)
        conn.close()


def test_two_syncs_never_run_together(data_dir):
    _live_running("sync", {"profile_id": 1})
    other_profile = jobs.queue("sync", {"profile_id": 2})

    with pytest.raises(jobs.JobBusy):
        jobs.run_job(other_profile)


def test_cancel_stops_a_sync_between_requests(data_dir, monkeypatch):
    _poll_every_second()
    requested = []
    job = {}

    def handler(request):
        requested.append(str(request.url))
        _request_cancel(job["id"])
        return httpx.Response(200, json={})

    def importing(profile_id, conn=None, client=None, settings=None, today=None):
        for _ in range(5):
            client.get(URL)
        return ImportResult(new=5)

    _mock_transport(monkeypatch, handler)
    monkeypatch.setattr(jobs, "sync_profile", importing)
    job["id"] = jobs.queue("sync", {"profile_id": 1})

    jobs.run_job(job["id"])

    assert _job(job["id"])["state"] == "cancelled"
    assert len(requested) == 1


def test_a_finished_import_is_not_recorded_cancelled(data_dir, monkeypatch):
    job = {}

    def importing(profile_id, conn=None, client=None, settings=None, today=None):
        _request_cancel(job["id"])  # arrives after the last request
        return ImportResult(new=3)

    monkeypatch.setattr(jobs, "sync_profile", importing)
    job["id"] = jobs.queue("sync", {"profile_id": 1})

    result = jobs.run_job(job["id"])

    assert result["state"] == "done"
    assert result["stats"]["new"] == 3


def test_stop_interrupts_a_long_sync(data_dir, monkeypatch):
    _poll_every_second()
    started = {}

    def handler(request):
        started.setdefault("at", time.monotonic())
        time.sleep(0.2)
        return httpx.Response(200, json={})

    def importing(profile_id, conn=None, client=None, settings=None, today=None):
        for _ in range(100):  # about 20 seconds of requests
            client.get(URL)
        return ImportResult()

    _mock_transport(monkeypatch, handler)
    monkeypatch.setattr(jobs, "sync_profile", importing)
    job_id = jobs.queue("sync", {"profile_id": 1})
    jobs.start()
    try:
        deadline = time.monotonic() + 10
        while "at" not in started and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        stopping = time.monotonic()
        jobs.stop()
    stopped_after = time.monotonic() - stopping

    assert "at" in started
    assert stopped_after < 5
    assert _job(job_id)["state"] == "queued"


def test_cancel_interrupts_a_long_429_wait(data_dir, monkeypatch):
    _poll_every_second()
    slept = []
    job = {}

    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "3600"})

    def sleep(seconds):
        slept.append(seconds)
        _request_cancel(job["id"])

    original_init = http.PoliteClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["sleep"] = sleep
        original_init(self, *args, **kwargs)

    def importing(profile_id, conn=None, client=None, settings=None, today=None):
        client.get(URL)
        return ImportResult()

    monkeypatch.setattr(http.PoliteClient, "__init__", init)
    monkeypatch.setattr(jobs, "sync_profile", importing)
    job["id"] = jobs.queue("sync", {"profile_id": 1})

    jobs.run_job(job["id"])

    assert _job(job["id"])["state"] == "cancelled"
    # The hour-long wait was cut at the first poll interval, not slept through.
    assert slept and max(slept) <= Settings.load().get("jobs.poll_seconds")
