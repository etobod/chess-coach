"""Job queue regressions found in the M5 code review."""

import os
import sqlite3
import time

import pytest

from chess_coach import db as db_module
from chess_coach import jobs
from chess_coach.settings import Settings
from chess_coach.sources.common import ImportResult
from test_jobs import _insert_job, _job, _now_text, _wait_finished


def _poll_every_second():
    settings = Settings.load()
    settings.set("jobs.poll_seconds", 1)
    settings.save()


def test_heartbeat_moves_while_work_calls_no_progress(data_dir, monkeypatch):
    _poll_every_second()
    seen = {}

    def slow_sync(profile_id, conn=None, client=None, settings=None, today=None):
        reader = db_module.connect()
        try:
            seen["start"] = reader.execute("SELECT heartbeat_at FROM jobs").fetchone()[0]
            time.sleep(2.5)
            seen["end"] = reader.execute("SELECT heartbeat_at FROM jobs").fetchone()[0]
        finally:
            reader.close()
        return ImportResult()

    monkeypatch.setattr(jobs, "sync_profile", slow_sync)
    job_id = jobs.queue("sync", {"profile_id": 1})

    assert jobs.run_job(job_id)["state"] == "done"
    assert seen["end"] > seen["start"]


def test_worker_survives_a_database_error(data_dir, monkeypatch):
    _poll_every_second()
    monkeypatch.setattr(jobs, "sync_profile", lambda *args, **kwargs: ImportResult())
    real_next_job = jobs._next_job
    failures = {"left": 1}

    def flaky_next_job(conn):
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real_next_job(conn)

    monkeypatch.setattr(jobs, "_next_job", flaky_next_job)
    job_id = _insert_job("sync", {"profile_id": 1})

    jobs.start()
    try:
        job = _wait_finished(job_id)
    finally:
        jobs.stop()

    assert failures["left"] == 0
    assert job["state"] == "done"


def test_queue_after_cancel_makes_a_new_job(data_dir):
    running = _insert_job("analyze", {"profile_id": 1, "last": None}, state="running")
    jobs.cancel(running)

    again = jobs.queue("analyze", {"profile_id": 1, "last": None})

    assert again != running
    assert _job(again)["state"] == "queued"


def test_heartbeat_inside_stale_limit(data_dir):
    settings = Settings.load()
    settings.set("jobs.poll_seconds", 60)
    settings.set("jobs.stale_seconds", 30)

    assert jobs.beat_interval(settings) < settings.get("jobs.stale_seconds")


def test_no_second_run_while_cancelled_one_runs(data_dir):
    # Held by a live process (this one) with a fresh heartbeat, so it is not requeued.
    running = _insert_job(
        "sync", {"profile_id": 1}, state="running", owner_pid=os.getpid(),
        heartbeat_at=_now_text(), started_at=_now_text(),
    )
    jobs.cancel(running)
    again = jobs.queue("sync", {"profile_id": 1})

    with pytest.raises(jobs.JobBusy):
        jobs.run_job(again)

    assert _job(again)["state"] == "queued"
