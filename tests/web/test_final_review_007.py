"""Regressions from the final review of plan 007: the shared 429 wait, account removal,
the welcome errors and headings, and the Jobs page texts."""

import json
import re
import sys
from pathlib import Path

import httpx
import pytest

from chess_coach import db, i18n, jobs, profiles, sync
from chess_coach.engine import setup as engine_setup
from chess_coach.engine.evaluate import EngineMissing
from chess_coach.sources.common import ContactMissing
from chess_coach.settings import Settings
from chess_coach.sources import http
from chess_coach.web import accounts

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import add_profile  # noqa: E402
from test_jobs_page import (  # noqa: E402
    _client,
    _form_text,
    _insert_job,
    _job_state,
    _no_network,
    _settings,
)

URL = "https://api.chess.com/pub/player/alice"


def _t():
    return i18n.translator(Settings.load().get("ui.language"))


def _http_client(handler, slept, host_wait=None):
    settings = Settings.load()
    settings.set("import.contact", "player@example.org")
    return http.PoliteClient(settings, None, transport=httpx.MockTransport(handler),
                             sleep=slept.append, host_wait=host_wait)


# ------------------------------------------------------------------ the shared 429 wait


def _rate_limited_then_ok(retry_after, during_wait):
    """A client whose host answers one 429 with `retry_after`, then 200; `during_wait` runs in its wait."""
    answers = iter([httpx.Response(429, headers={"Retry-After": str(retry_after)}), httpx.Response(200)])

    def sleep(seconds):
        if seconds >= retry_after:
            during_wait()

    settings = Settings.load()
    settings.set("import.contact", "player@example.org")
    return http.PoliteClient(settings, None, transport=httpx.MockTransport(lambda request: next(answers)),
                             sleep=sleep)


def test_check_does_not_send_into_another_clients_429_wait(data_dir):
    sent = []
    outcome = {}

    def check():
        checker = _http_client(lambda request: sent.append(request) or httpx.Response(200), [], host_wait=5)
        try:
            checker.get(URL)
        except http.SourceBusy as error:
            outcome["error"] = error
        checker.close()

    worker = _rate_limited_then_ok(30, check)
    assert worker.get(URL).status_code == 200
    worker.close()
    # The check gave up at once (30 s is over its 5 s) and sent nothing into the window.
    assert isinstance(outcome.get("error"), http.SourceBusy)
    assert sent == []


def test_other_client_waits_out_the_429_window(data_dir):
    slept = []

    def other():
        client = _http_client(lambda request: httpx.Response(200), slept)
        assert client.get(URL).status_code == 200
        client.close()

    worker = _rate_limited_then_ok(30, other)
    worker.get(URL)
    worker.close()
    assert slept and max(slept) > 25


def test_window_ends_when_the_source_answers(data_dir):
    worker = _rate_limited_then_ok(30, lambda: None)
    worker.get(URL)
    worker.close()
    slept = []
    client = _http_client(lambda request: httpx.Response(200), slept)
    client.get(URL)
    client.close()
    assert all(seconds < 25 for seconds in slept)


def test_check_does_not_wait_out_its_own_long_429(data_dir):
    slept = []
    client = _http_client(lambda request: httpx.Response(429, headers={"Retry-After": "30"}), slept, host_wait=5)
    with pytest.raises(http.SourceBusy):
        client.get(URL)
    client.close()
    assert all(seconds <= 5 for seconds in slept)


def test_check_gives_up_on_a_host_held_by_another_client(data_dir):
    sent = []
    client = _http_client(lambda request: sent.append(request) or httpx.Response(200), [], host_wait=0.1)
    lock = http._host_lock(URL)
    lock.acquire()
    try:
        with pytest.raises(http.SourceBusy):
            client.get(URL)
    finally:
        lock.release()
        client.close()
    assert sent == []


def test_account_check_waits_only_the_configured_time(data_dir, monkeypatch):
    seen = {}

    class Done(Exception):
        pass

    def make_client(settings, conn, transport=None, host_wait=None):
        seen["host_wait"] = host_wait
        raise Done

    monkeypatch.setattr(accounts.sync, "make_client", make_client)
    settings = Settings.load()
    conn = db.connect()
    try:
        with pytest.raises(Done):
            accounts.check(settings, "lichess", "bob", conn)
    finally:
        conn.close()
    assert seen["host_wait"] == settings.get("import.check_wait_seconds")


def test_busy_source_is_its_own_account_error(data_dir, monkeypatch):
    def busy(*args, **kwargs):
        raise http.SourceBusy("busy")

    monkeypatch.setattr(accounts.sync, "confirm_account", busy)
    conn = db.connect()
    try:
        with pytest.raises(accounts.AccountError) as caught:
            accounts.check(Settings.load(), "lichess", "bob", conn)
    finally:
        conn.close()
    assert caught.value.key == "accounts.error.source_busy"


# ------------------------------------------------------------------ account removal


def test_removal_refused_while_a_job_runs(data_dir):
    _settings(app__auto_sync_on_start=False)
    profile_id = add_profile("lichess", "bob")
    _insert_job("sync", {"profile_id": profile_id}, "running")
    queued = _insert_job("analyze", {"profile_id": profile_id}, "queued")
    removed = []
    assert jobs.withdraw_for_profile(profile_id, then=lambda: removed.append(True)) is False
    assert removed == []
    assert _job_state(queued) == "queued"


def test_failed_removal_cancels_nothing(data_dir):
    _settings(app__auto_sync_on_start=False)
    profile_id = add_profile("lichess", "bob")
    queued = _insert_job("sync", {"profile_id": profile_id}, "queued")

    def refuse():
        raise profiles.ProfileError("a game arrived")

    with pytest.raises(profiles.ProfileError):
        jobs.withdraw_for_profile(profile_id, then=refuse)
    assert _job_state(queued) == "queued"


def test_removal_cancels_the_queue_with_the_account(data_dir):
    _settings(app__auto_sync_on_start=False)
    profile_id = add_profile("lichess", "bob")
    queued = _insert_job("sync", {"profile_id": profile_id}, "queued")
    conn = db.connect()
    try:
        assert jobs.withdraw_for_profile(
            profile_id, conn, then=lambda: profiles.remove_profile(profile_id, delete_games=False, conn=conn))
    finally:
        conn.close()
    assert _job_state(queued) == "cancelled"
    assert profiles.get_profile(profile_id) is None


# ------------------------------------------------------------------ welcome errors and headings


def _csrf(html):
    match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
    assert match, "no CSRF token on the page"
    return match.group(1)


def _start_welcome(client, monkeypatch, refuse_source=None):
    monkeypatch.setattr(accounts, "check", lambda settings, source, nick, conn: nick)
    monkeypatch.setattr(accounts, "queue_engine", lambda settings: None)
    original_add = accounts.add

    def add(source, name, conn):
        if source == refuse_source:
            raise accounts.AccountError("accounts.error.duplicate", source, name)
        return original_add(source, name, conn)

    monkeypatch.setattr(accounts, "add", add)
    token = _csrf(client.get("/welcome").text)
    return client.post("/welcome", data={"csrf_token": token, "chesscom": "alice", "lichess": "bob",
                                         "import.contact": "player@example.org"}, follow_redirects=True)


def _set_all_jobs(state):
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = ?, finished_at = datetime('now')", (state,))
        conn.commit()
    finally:
        conn.close()


def test_welcome_names_the_account_that_was_not_added(data_dir, monkeypatch):
    _no_network(monkeypatch)
    client = _client(data_dir)
    page = _start_welcome(client, monkeypatch, refuse_source="lichess")
    assert page.status_code == 200
    t = _t()
    # The error names the refused account, not the added one.
    assert "bob" in t("accounts.error.duplicate", source=t("source.lichess"), nick="bob")
    assert t("accounts.error.duplicate", source=t("source.lichess"), nick="bob") in page.text
    assert t("accounts.error.duplicate", source=t("source.chesscom"), nick="alice") not in page.text


@pytest.mark.parametrize("state, key", [("done", "welcome.progress.ready"), ("failed", "welcome.progress.problems")])
def test_welcome_heading_follows_the_outcome(data_dir, monkeypatch, state, key):
    _no_network(monkeypatch)
    client = _client(data_dir)
    working = _start_welcome(client, monkeypatch)
    assert _t()("welcome.progress.title") in working.text
    _set_all_jobs(state)
    page = client.get("/welcome/progress")
    assert _t()(key) in page.text


# ------------------------------------------------------------------ the Jobs page texts


def test_reinstall_engine_label(data_dir, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    monkeypatch.setattr(engine_setup, "find_engine", lambda *args, **kwargs: tmp_path / "stockfish.exe")
    _settings(app__auto_sync_on_start=False)
    client = _client(data_dir)
    page = client.get("/jobs")
    assert page.status_code == 200, page.status_code
    assert _form_text(page.text, "/jobs/engine") == _t()("jobs.engine.reinstall")


@pytest.mark.parametrize("language", ["en", "pl"])
def test_running_job_says_what_it_does(data_dir, monkeypatch, language):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False, ui__language=language)
    profile_id = add_profile("lichess", "bob")
    _insert_job("sync", {"profile_id": profile_id}, "running", done=1, total=3)
    page = _client(data_dir).get("/jobs")
    assert _t()("jobs.running.sync") in page.text


def _failed_job(message, kind="setup_engine", params=None, cause=None):
    job_id = _insert_job(kind, params or {}, "failed", finished=True)
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET message = ?, stats_json = ? WHERE id = ?",
                     (message, None if cause is None else json.dumps({"cause": cause}), job_id))
        conn.commit()
    finally:
        conn.close()
    return job_id


def _visible_text(html):
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def test_failed_job_shows_its_reason(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    _failed_job("download answered 503")
    text = _visible_text(_client(data_dir).get("/jobs").text)
    assert "download answered 503" in text
    assert _t()("jobs.result.failed") in text


# The advice as the player reads it (en), written out so a wrong button or settings name fails.
# Plan 093 M7: sync and analysis run again with the one Update button, so the advice names it.
ADVICE = {
    "contact": "chess.com asks for a contact: enter it in Settings › Import, then use “Update” again.",
    "not_found": "The source has no such account any more: check its name in Settings › Accounts.",
    "engine": "The engine is missing or did not work: use “Download engine”, then “Update” again.",
    "engine_build": "There is no ready Stockfish for this computer: install it yourself, enter its path "
                    "in Settings › Engine › “Stockfish path”, then use “Update”.",
    "network": "The site did not answer as expected: use “Update” again later.",
    "other": "Use “Update” again; if it fails the same way, the error text says why.",
}


def test_failed_job_shows_the_host_and_keeps_the_full_text(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    url = "https://lichess.org/api/games/user/bob?clocks=true"
    job_id = _failed_job(f"{url} answered 503", cause="network")
    html = _client(data_dir).get("/jobs").text
    shown = re.search(r'<span class="jobs__detail">([^<]*)</span>', html)
    assert shown and shown.group(1).strip() == "lichess.org answered 503"
    # The whole text stays on the page, behind a summary the polls leave open (hx-preserve, stable id).
    details = re.search(r"<details([^>]*)>(.*?)</details>", html, re.S)
    assert details and url in details.group(2)
    assert f'id="job-{job_id}-full"' in details.group(1) and "hx-preserve" in details.group(1)


@pytest.mark.parametrize("error, cause", [
    (ContactMissing(), "contact"),
    (http.HttpError("https://lichess.org/x", 404), "not_found"),
    (sync.AccountNotFound("lichess", "bob"), "not_found"),
    (http.HttpError("https://lichess.org/x", 503), "network"),
    (http.RateLimited("429"), "network"),
    (EngineMissing(), "engine"),
    (engine_setup.EngineAssetMissing("Plan9", "mips"), "engine_build"),
    (engine_setup.EngineDownloadError("download answered 503"), "network"),
    (ValueError("bad"), "other"),
])
def test_failure_cause(error, cause):
    assert jobs.failure_cause(error) == cause


@pytest.mark.parametrize("cause, wrong", [
    ("contact", "network"), ("not_found", "other"), ("engine", "network"),
    ("engine_build", "engine"), ("network", "engine"), (None, "network"),
])
def test_failed_job_advice_follows_its_cause(data_dir, monkeypatch, cause, wrong):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False, ui__language="en")
    profile_id = add_profile("chesscom", "alice")
    _failed_job("it failed", kind="sync", params={"profile_id": profile_id}, cause=cause)
    text = _visible_text(_client(data_dir).get("/jobs").text)
    assert ADVICE[cause or "other"] in text
    assert ADVICE[wrong] not in text


def test_worker_records_the_cause_of_a_failure(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False, import__contact="")
    profile_id = add_profile("chesscom", "alice")
    job_id = _insert_job("sync", {"profile_id": profile_id}, "queued")
    try:
        jobs.run_job(job_id)
    except Exception:
        pass
    conn = db.connect()
    try:
        state, stats = conn.execute("SELECT state, stats_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        conn.close()
    assert state == "failed"
    assert json.loads(stats) == {"cause": "contact"}


def test_failed_job_without_reason_says_so(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    _failed_job(None)
    text = _visible_text(_client(data_dir).get("/jobs").text)
    assert _t()("jobs.result.failed_unknown") in text
