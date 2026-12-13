"""Plan 073 M5-M6: the update check and the verified installer download (AC-09, AC-11)."""

import hashlib
import json
import logging
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import chess_coach
from chess_coach import jobs, updates
from chess_coach.settings import Settings
from chess_coach.sources.http import user_agent

CONTACT = "player@example.com"
DEFAULT_REPO = "etobod/chess-coach"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
INSTALLER_BYTES = b"MZ the new installer " * 1000


def _higher(version=chess_coach.__version__):
    parts = version.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def _settings(**values):
    settings = Settings.load()
    settings.set("import.contact", CONTACT)
    for key, value in values.items():
        settings.set(key.replace("__", "."), value)
    settings.save()
    return Settings.load()


def _stored():
    return json.loads(updates.state_path().read_text(encoding="utf-8"))


def _release(version):
    base = f"https://github.com/{DEFAULT_REPO}/releases/download/v{version}"
    return {
        "tag_name": f"v{version}",
        "html_url": f"https://github.com/{DEFAULT_REPO}/releases/tag/v{version}",
        "assets": [
            {"name": f"ChessCoach-Setup-{version}.exe", "browser_download_url": f"{base}/ChessCoach-Setup-{version}.exe"},
            {"name": "SHA256SUMS.txt", "browser_download_url": f"{base}/SHA256SUMS.txt"},
        ],
    }


def _use_transport(monkeypatch, handler):
    """Every client `updates` builds sends through `handler`; returns the list of requests seen."""
    seen = []
    # A second call replaces the first transport instead of wrapping it.
    real = getattr(updates.make_client, "unwrapped", updates.make_client)

    def record(request):
        seen.append(request)
        return handler(request)

    def make_client(settings, transport=None, event_hooks=None):
        return real(settings, httpx.MockTransport(record), event_hooks)

    make_client.unwrapped = real
    monkeypatch.setattr(updates, "make_client", make_client)
    return seen


def _no_request(request):
    raise AssertionError(f"no request expected: {request.url}")


# ------------------------------------------------------------------ the check (AC-09)


def test_check_asks_latest_release_and_stores_it(data_dir, monkeypatch):
    settings = _settings()
    version = _higher()
    seen = _use_transport(monkeypatch, lambda request: httpx.Response(200, json=_release(version)))

    found = updates.check(settings, force=True, now=NOW)

    assert [str(request.url) for request in seen] == [
        f"https://api.github.com/repos/{DEFAULT_REPO}/releases/latest"]
    agent = seen[0].headers["User-Agent"]
    assert agent == user_agent("")
    assert CONTACT not in agent and "contact" not in agent.lower()
    assert found["available"] is True and found["latest"] == version
    stored = _stored()
    assert set(stored) >= {"checked_at", "latest", "url", "asset", "sha_asset"}
    assert stored["latest"] == version
    assert datetime.fromisoformat(stored["checked_at"]) == NOW
    release = _release(version)
    assert stored["asset"] == release["assets"][0]["browser_download_url"]
    assert stored["sha_asset"] == release["assets"][1]["browser_download_url"]
    assert stored["url"] == release["html_url"]


def test_check_uses_update_repo_setting(data_dir, monkeypatch):
    settings = _settings(app__update_repo="someone/other-repo")
    seen = _use_transport(monkeypatch, lambda request: httpx.Response(404))

    updates.check(settings, force=True, now=NOW)

    assert [str(request.url) for request in seen] == ["https://api.github.com/repos/someone/other-repo/releases/latest"]


@pytest.mark.parametrize("latest, available", [
    (_higher(), True),
    (chess_coach.__version__, False),
    ("0.0.0", False),
])
def test_check_available_only_when_higher(data_dir, monkeypatch, latest, available):
    settings = _settings()
    _use_transport(monkeypatch, lambda request: httpx.Response(200, json=_release(latest)))

    assert updates.check(settings, force=True, now=NOW)["available"] is available


def test_version_comparison_is_numeric():
    assert updates.newer("0.10.0", "0.9.2") is True
    assert updates.newer("v0.10.0", "0.9.2") is True
    assert updates.newer("0.9.2", "0.10.0") is False
    assert updates.newer("0.9.2", "0.9.2") is False
    assert updates.newer("nightly", "0.9.2") is False


def test_no_request_when_check_updates_off(data_dir, monkeypatch):
    settings = _settings(app__check_updates=False)
    _use_transport(monkeypatch, _no_request)

    found = updates.check(settings, now=NOW)

    assert found["available"] is False
    assert not updates.state_path().exists()
    assert updates.due(settings, NOW) is False

    seen = _use_transport(monkeypatch, lambda request: httpx.Response(200, json=_release(_higher())))
    assert updates.check(settings, force=True, now=NOW)["available"] is True
    assert len(seen) == 1


def test_no_request_while_last_check_is_young(data_dir, monkeypatch):
    settings = _settings(app__update_check_hours=24)
    seen = _use_transport(monkeypatch, lambda request: httpx.Response(200, json=_release(_higher())))
    updates.check(settings, force=True, now=NOW)
    assert len(seen) == 1

    updates.check(settings, now=NOW + timedelta(hours=23))
    assert len(seen) == 1
    assert updates.due(settings, NOW + timedelta(hours=23)) is False

    updates.check(settings, force=True, now=NOW + timedelta(hours=23))
    assert len(seen) == 2

    updates.check(settings, now=NOW + timedelta(hours=23 + 25))
    assert len(seen) == 3


def _raise_network_error(request):
    raise httpx.ConnectError("no route to host", request=request)


@pytest.mark.parametrize("handler", [
    lambda request: httpx.Response(404, json={"message": "Not Found"}),
    _raise_network_error,
    lambda request: httpx.Response(200, content=b"<html>not json</html>"),
    lambda request: httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}),
], ids=["404", "network", "unreadable", "rate-limit"])
def test_failure_means_no_update(data_dir, monkeypatch, caplog, handler):
    settings = _settings()
    _use_transport(monkeypatch, handler)

    with caplog.at_level(logging.INFO, logger="chess_coach.updates"):
        found = updates.check(settings, force=True, now=NOW)

    assert found["available"] is False
    assert found["latest"] is None
    assert [record for record in caplog.records if record.name == "chess_coach.updates"], "the cause is not logged"
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


# ------------------------------------------------------------------ the download (AC-11)


def _frozen(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)


def _known_release(version):
    """update.json as a check that found `version` leaves it."""
    release = _release(version)
    updates.state_path().parent.mkdir(parents=True, exist_ok=True)
    updates.state_path().write_text(json.dumps({
        "checked_at": NOW.isoformat(), "latest": version, "url": release["html_url"],
        "asset": release["assets"][0]["browser_download_url"],
        "sha_asset": release["assets"][1]["browser_download_url"],
    }), encoding="utf-8")


def _asset_server(version, sums=None, asset_host="release-assets.githubusercontent.com", body=INSTALLER_BYTES):
    """github.com redirects each asset to `asset_host`, which serves it."""
    name = f"ChessCoach-Setup-{version}.exe"
    if sums is None:
        sums = f"{hashlib.sha256(body).hexdigest()}  {name}\n"

    def handler(request):
        if request.url.host == "github.com":
            file_name = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(302, headers={"Location": f"https://{asset_host}/assets/{file_name}?sig=1"})
        if request.url.path.endswith("/SHA256SUMS.txt"):
            return httpx.Response(200, content=sums.encode())
        if request.url.path.endswith(f"/{name}"):
            return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})
        return httpx.Response(404)

    return handler


def _installers():
    folder = updates.updates_dir()
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


@pytest.mark.parametrize("asset_host", ["release-assets.githubusercontent.com", "objects.githubusercontent.com"])
def test_download_follows_github_redirect_and_verifies(data_dir, monkeypatch, asset_host):
    _settings()
    _frozen(monkeypatch)
    version = _higher()
    _known_release(version)
    seen = _use_transport(monkeypatch, _asset_server(version, asset_host=asset_host))
    steps = []

    record = updates.download_installer(Settings.load(), progress=lambda done, total: steps.append((done, total)))

    name = f"ChessCoach-Setup-{version}.exe"
    assert _installers() == [name]
    assert (updates.updates_dir() / name).read_bytes() == INSTALLER_BYTES
    assert record["installer"] == name and record["version"] == version
    assert record["sha256"] == hashlib.sha256(INSTALLER_BYTES).hexdigest()
    assert updates.verified_installer() == updates.updates_dir() / name
    assert {request.url.host for request in seen} == {"github.com", asset_host}
    assert all(request.url.scheme == "https" for request in seen)
    assert steps and steps[-1] == (len(INSTALLER_BYTES), len(INSTALLER_BYTES))
    assert all(request.headers["User-Agent"] == user_agent("") for request in seen)


def test_update_job_shows_progress(data_dir, monkeypatch):
    _settings()
    _frozen(monkeypatch)
    version = _higher()
    _known_release(version)
    _use_transport(monkeypatch, _asset_server(version))

    job = jobs.run_job(jobs.queue("update_app", {}))

    assert job["state"] == "done", job
    assert job["total"] == len(INSTALLER_BYTES) and job["done"] == len(INSTALLER_BYTES)
    assert _installers() == [f"ChessCoach-Setup-{version}.exe"]


def _wrong_sums(version):
    return f"{'0' * 64}  ChessCoach-Setup-{version}.exe\n"


def _other_file_sums(version):
    return f"{hashlib.sha256(INSTALLER_BYTES).hexdigest()}  ChessCoach-Setup-0.0.1.exe\n"


@pytest.mark.parametrize("server", [
    lambda version: _asset_server(version, sums=_wrong_sums(version)),
    lambda version: _asset_server(version, sums=_other_file_sums(version)),
    lambda version: _asset_server(version, asset_host="evil.example.com"),
    lambda version: _asset_server(version, asset_host="github.com.evil.example.com"),
], ids=["wrong-checksum", "missing-line", "foreign-redirect", "lookalike-host"])
def test_download_refused_leaves_no_installer(data_dir, monkeypatch, server):
    _settings()
    _frozen(monkeypatch)
    version = _higher()
    _known_release(version)
    _use_transport(monkeypatch, server(version))

    job = jobs.run_job(jobs.queue("update_app", {}))

    assert job["state"] == "failed"
    assert (job["message"] or "").strip()
    assert _installers() == []
    assert updates.verified_installer() is None
    assert [path.name for path in data_dir.iterdir() if path.is_dir() and path.name != "updates"
            and path.name.startswith("update")] == []


@pytest.mark.parametrize("asset", [
    "http://github.com/etobod/chess-coach/releases/download/v9/ChessCoach-Setup-9.exe",
    "https://evil.example.com/ChessCoach-Setup-9.exe",
], ids=["plain-http", "foreign-host"])
def test_download_refuses_foreign_asset_url(data_dir, monkeypatch, asset):
    _settings()
    _frozen(monkeypatch)
    version = _higher()
    _known_release(version)
    stored = _stored()
    stored["asset"] = asset
    updates.state_path().write_text(json.dumps(stored), encoding="utf-8")
    seen = _use_transport(monkeypatch, _asset_server(version))

    with pytest.raises(updates.UpdateError):
        updates.download_installer(Settings.load())

    assert all(request.url.host != "evil.example.com" and request.url.scheme == "https" for request in seen)
    assert _installers() == []


def test_update_job_refused_outside_frozen_build(data_dir, monkeypatch):
    _settings()
    monkeypatch.delattr(sys, "frozen", raising=False)
    _known_release(_higher())
    _use_transport(monkeypatch, _no_request)

    job = jobs.run_job(jobs.queue("update_app", {}))

    assert job["state"] == "failed"
    assert (job["message"] or "").strip()
    assert _installers() == []


def test_update_job_refuses_version_no_longer_latest(data_dir, monkeypatch):
    """AC-29: a job queued for a version a later check replaced downloads nothing and fails with a message."""
    _settings()
    _frozen(monkeypatch)
    older = _higher()
    latest = _higher(older)
    _known_release(latest)
    seen = _use_transport(monkeypatch, _no_request)

    job = jobs.run_job(jobs.queue("update_app", {"version": older}))

    assert job["state"] == "failed"
    assert (job["message"] or "").strip()
    assert seen == []
    assert _installers() == []
    assert updates.verified_installer() is None


def test_update_job_downloads_the_version_it_was_queued_for(data_dir, monkeypatch):
    """AC-29: a job queued for the latest version downloads that version's installer."""
    _settings()
    _frozen(monkeypatch)
    version = _higher()
    _known_release(version)
    _use_transport(monkeypatch, _asset_server(version))

    job = jobs.run_job(jobs.queue("update_app", {"version": version}))

    assert job["state"] == "done", job
    assert job["params"] == {"version": version}
    assert _installers() == [f"ChessCoach-Setup-{version}.exe"]


# ------------------------------------------------------------------ a failed check keeps the last good one (AC-24)


def _raise_timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize("handler", [
    _raise_network_error,
    _raise_timeout,
    lambda request: httpx.Response(404, json={"message": "Not Found"}),
    lambda request: httpx.Response(500),
    lambda request: httpx.Response(503),
    lambda request: httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}),
    lambda request: httpx.Response(429, headers={"X-RateLimit-Remaining": "0"}),
    lambda request: httpx.Response(200, content=b"<html>not json</html>"),
    lambda request: httpx.Response(200, json={"message": "no tag here"}),
], ids=["network", "timeout", "404", "500", "503", "rate-limit-403", "rate-limit-429", "unreadable", "no-tag"])
def test_failed_check_keeps_last_good_check(data_dir, monkeypatch, handler):
    settings = _settings()
    version = _higher()
    _use_transport(monkeypatch, lambda request: httpx.Response(200, json=_release(version)))
    updates.check(settings, force=True, now=NOW)
    # The installer record the update job adds after a good check.
    good = _stored()
    good.update({"installer": f"ChessCoach-Setup-{version}.exe", "sha256": "ab" * 32, "version": version})
    updates.state_path().write_text(json.dumps(good), encoding="utf-8")
    later = NOW + timedelta(hours=30)
    _use_transport(monkeypatch, handler)

    updates.check(settings, force=True, now=later)

    stored = _stored()
    assert datetime.fromisoformat(stored["checked_at"]) == later
    assert {key: value for key, value in stored.items() if key != "checked_at"} == \
        {key: value for key, value in good.items() if key != "checked_at"}
    assert stored["latest"] == version
    release = _release(version)
    assert stored["asset"] == release["assets"][0]["browser_download_url"]
    assert stored["sha_asset"] == release["assets"][1]["browser_download_url"]


# ------------------------------------------------------------------ a check keeps what was written meanwhile (AC-26)


def test_check_keeps_installer_record_written_while_it_ran(data_dir, monkeypatch):
    settings = _settings()
    version = _higher()
    _known_release(version)
    installer = {"installer": f"ChessCoach-Setup-{version}.exe", "sha256": "cd" * 32, "version": version}
    newer = _higher(version)

    def answer_after_download_finished(request):
        # The update job records its verified installer while the check waits for GitHub.
        stored = _stored()
        stored.update(installer)
        updates.state_path().write_text(json.dumps(stored), encoding="utf-8")
        return httpx.Response(200, json=_release(newer))

    _use_transport(monkeypatch, answer_after_download_finished)
    later = NOW + timedelta(hours=30)

    updates.check(settings, force=True, now=later)

    stored = _stored()
    assert {key: stored.get(key) for key in installer} == installer
    release = _release(newer)
    assert stored["latest"] == newer
    assert stored["asset"] == release["assets"][0]["browser_download_url"]
    assert stored["sha_asset"] == release["assets"][1]["browser_download_url"]
    assert stored["url"] == release["html_url"]
    assert datetime.fromisoformat(stored["checked_at"]) == later
