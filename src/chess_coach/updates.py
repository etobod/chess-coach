"""Finding a newer release of the app on GitHub (B-44).

`check` asks `releases/latest` of the `app.update_repo` repository, at most once
per `app.update_check_hours` while `app.check_updates` is on (or at once when
forced), and stores what it learnt in `<data>/update.json`. Its requests carry the
project's User-Agent without the player's contact. A missing repository, a network
error or an unreadable answer means "no update": logged, never shown as a failure.

In the frozen Windows build, `download_installer` (the `update_app` job) fetches the
release's installer and `SHA256SUMS.txt` over HTTPS from `ALLOWED_HOSTS` only (checked
before every request, redirects included) and keeps the installer in `<data>/updates/`
only when its SHA-256 matches. `verified_installer` finds it again, checked anew, and
`launch` runs it silently.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx

from chess_coach import __version__, paths, resources
from chess_coach.download import stream_to_file
from chess_coach.settings import Settings
from chess_coach.sources.http import user_agent

logger = logging.getLogger(__name__)

RELEASES = "https://api.github.com/repos/{repo}/releases/latest"
STATE_FILE = "update.json"
INSTALLER_PREFIX = "ChessCoach-Setup-"
CHECKSUMS = "SHA256SUMS.txt"
GITHUB_ACCEPT = "application/vnd.github+json"
UPDATES_DIR = "updates"
# Release assets are served by github.com, which redirects to its asset hosts
# (release-assets.githubusercontent.com since 2025, objects.githubusercontent.com before).
ALLOWED_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
CHUNK = 1 << 20


class UpdateError(RuntimeError):
    """The update could not be downloaded or verified."""


def installer_name(version: str) -> str:
    """The release asset of the Windows installer of `version`."""
    return f"{INSTALLER_PREFIX}{version}.exe"


def parse_version(text: Any) -> tuple[int, ...] | None:
    """`"v0.10.0"` → `(0, 10, 0)`; None when a part is not a number."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    parts = text.split(".")
    if not text or not all(part.isascii() and part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def newer(latest: Any, current: str = __version__) -> bool:
    """True when `latest` is a higher version than `current` (numeric comparison)."""
    found, mine = parse_version(latest), parse_version(current)
    return found is not None and mine is not None and found > mine


def state_path() -> Path:
    return paths.data_dir() / STATE_FILE


def state() -> dict | None:
    """The stored `update.json`, or None when there is none or it cannot be read."""
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# One writer of `update.json` at a time in this process: a check and a download each re-read the
# file and merge only their own keys under it, so neither drops what the other wrote meanwhile.
_STATE_LOCK = threading.Lock()


def _merge(keys: dict) -> dict:
    """Re-read `update.json`, put `keys` in and write it back; the merged record."""
    with _STATE_LOCK:
        record = state() or {}
        record.update(keys)
        _save(record)
        return record


def downloadable(stored: dict | None) -> bool:
    """True when the stored check found a newer release with both the installer and SHA256SUMS assets."""
    stored = stored or {}
    latest = stored.get("latest") if isinstance(stored.get("latest"), str) else None
    return newer(latest) and isinstance(stored.get("asset"), str) and isinstance(stored.get("sha_asset"), str)


def _save(data: dict) -> None:
    """Write `update.json` atomically (a temporary file, then `os.replace`)."""
    target = state_path()
    handle, temporary = tempfile.mkstemp(prefix="update-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def _checked_at(data: dict | None) -> datetime | None:
    if not data or not isinstance(data.get("checked_at"), str):
        return None
    try:
        moment = datetime.fromisoformat(data["checked_at"])
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def due(settings: Settings, now: datetime | None = None) -> bool:
    """True when the automatic check is on and the last check is older than `app.update_check_hours`."""
    if not settings.get("app.check_updates"):
        return False
    last = _checked_at(state())
    if last is None:
        return True
    return _now(now) - last >= timedelta(hours=int(settings.get("app.update_check_hours")))


def make_client(settings: Settings, transport: httpx.BaseTransport | None = None,
                event_hooks: dict[str, list[Callable]] | None = None) -> httpx.Client:
    """An HTTP client for GitHub: the project User-Agent without the player's contact."""
    return httpx.Client(
        transport=transport,
        headers={"User-Agent": user_agent("")},
        timeout=float(settings.get("import.request_timeout_seconds")),
        follow_redirects=True,
        event_hooks=event_hooks,
    )


def _asset_url(assets: Any, name: str) -> str | None:
    if not isinstance(assets, list):
        return None
    for asset in assets:
        if isinstance(asset, dict) and asset.get("name") == name:
            url = asset.get("browser_download_url")
            return url if isinstance(url, str) and url else None
    return None


def _ask(settings: Settings, http: httpx.Client) -> dict | None:
    """The latest release as `{latest, url, asset, sha_asset}`, or None (the cause logged)."""
    url = RELEASES.format(repo=settings.get("app.update_repo"))
    try:
        response = http.get(url, headers={"Accept": GITHUB_ACCEPT})
    except httpx.HTTPError as error:
        logger.info("Update check: %s could not be reached: %s", url, error)
        return None
    if response.status_code != 200:
        if response.status_code in (403, 429) and response.headers.get("X-RateLimit-Remaining") == "0":
            logger.info("Update check: GitHub's limit of requests without an account is used up")
        else:
            logger.info("Update check: %s answered %s", url, response.status_code)
        return None
    try:
        data = response.json()
    except ValueError as error:
        logger.info("Update check: unreadable answer from %s: %s", url, error)
        return None
    tag = data.get("tag_name") if isinstance(data, dict) else None
    if parse_version(tag) is None:
        logger.info("Update check: the release of %s has no version tag (%r)", url, tag)
        return None
    latest = tag.strip()[1:] if tag.strip()[:1] in ("v", "V") else tag.strip()
    html_url = data.get("html_url")
    return {
        "latest": latest,
        "url": html_url if isinstance(html_url, str) else None,
        "asset": _asset_url(data.get("assets"), installer_name(latest)),
        "sha_asset": _asset_url(data.get("assets"), CHECKSUMS),
    }


def check(settings: Settings, client: httpx.Client | None = None, force: bool = False,
          now: datetime | None = None) -> dict:
    """Ask GitHub for the latest release when due (or `force`); `{available, latest, checked_at}`.

    When not due, the stored result is returned without a request. A failed check (network error,
    404, rate limit, unreadable answer) keeps what the last good check found, and the downloaded
    installer's record, so a known newer version does not vanish while GitHub is out of reach.
    """
    stored = state() or {}
    if not force and not due(settings, now):
        return result(stored)
    http = client if client is not None else make_client(settings)
    try:
        found = _ask(settings, http)
    finally:
        if client is None:
            http.close()
    keys = {"checked_at": _now(now).isoformat(timespec="seconds"), **(found or {})}
    try:
        record = _merge(keys)
    except OSError as error:
        logger.warning("Update check: %s could not be written: %s", STATE_FILE, error)
        record = {**stored, **keys}
    return result(record)


def result(data: dict | None) -> dict:
    """`{available, latest, checked_at}` of a stored check."""
    data = data or {}
    latest = data.get("latest") if isinstance(data.get("latest"), str) else None
    return {"available": newer(latest), "latest": latest,
            "checked_at": data.get("checked_at") if isinstance(data.get("checked_at"), str) else None}


# ------------------------------------------------------------------ download and install


def allowed_url(url: httpx.URL | str) -> bool:
    """True for an `https` URL whose host is one of `ALLOWED_HOSTS`."""
    try:
        parsed = httpx.URL(str(url))
    except httpx.InvalidURL:
        return False
    return parsed.scheme == "https" and (parsed.host or "").lower() in ALLOWED_HOSTS


def _check_request(request: httpx.Request) -> None:
    if not allowed_url(request.url):
        raise UpdateError(f"the update download was refused: {request.url.host or request.url} is not a GitHub host")


def _check_response(response: httpx.Response) -> None:
    for step in (*response.history, response):
        if not allowed_url(step.url):
            raise UpdateError(f"the update download was refused: {step.url.host or step.url} is not a GitHub host")


def updates_dir() -> Path:
    return paths.data_dir() / UPDATES_DIR


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_sha(checksums: str, name: str) -> str | None:
    """The SHA-256 that a `SHA256SUMS.txt` text gives for the file `name`, or None."""
    for line in checksums.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, file_name = parts
        if file_name.lstrip("*").strip() == name and len(digest) == 64:
            try:
                int(digest, 16)
            except ValueError:
                continue
            return digest.lower()
    return None


def _plain_name(name: Any) -> bool:
    return isinstance(name, str) and bool(name) and Path(name).name == name and name not in (".", "..")


def download_installer(settings: Settings, progress: Callable[[int, int], Any] = lambda done, total: None,
                       transport: httpx.BaseTransport | None = None, version: str | None = None) -> dict:
    """Download and verify the newer release's installer into `<data>/updates/` (the `update_app` job).

    Refused outside the frozen build or without a stored newer release with both asset
    URLs, or when `version` is given and is no longer the stored latest (checked in the same read of
    `update.json` that picks the files, so a check landing meanwhile cannot change what is downloaded).
    Works in a scratch folder under the data folder: on any failure `<data>/updates/`
    gets no new file. Returns `{"installer", "sha256", "version"}`.
    """
    if not resources.frozen():
        raise UpdateError("the update is installed by the Windows app only; upgrade this install as the README says")
    stored = state() or {}
    if not downloadable(stored):
        raise UpdateError("no newer version with a Windows installer is known; use Check now first")
    if version is not None and version != stored["latest"]:
        raise UpdateError(f"v{version} is no longer the latest release (v{stored['latest']} is); press Update again")
    latest, asset, sha_asset = stored["latest"], stored["asset"], stored["sha_asset"]
    name = installer_name(latest)
    data = paths.data_dir()
    work = Path(tempfile.mkdtemp(prefix="update-download-", dir=data))
    try:
        with make_client(settings, transport, {"request": [_check_request], "response": [_check_response]}) as http:

            @contextmanager
            def open_stream(url: str) -> Iterator[httpx.Response]:
                if not allowed_url(url):
                    raise UpdateError(f"the update download was refused: {url} is not a GitHub https address")
                with http.stream("GET", url) as response:
                    response.raise_for_status()
                    yield response

            sums_file = work / CHECKSUMS
            stream_to_file(open_stream, sha_asset, sums_file, lambda done, total: None, UpdateError, "checksum")
            expected = expected_sha(sums_file.read_text(encoding="utf-8", errors="replace"), name)
            if expected is None:
                raise UpdateError(f"{CHECKSUMS} of the release has no line for {name}")
            downloaded = work / name
            stream_to_file(open_stream, asset, downloaded, progress, UpdateError, "update")
        actual = sha256(downloaded)
        if actual != expected:
            raise UpdateError(f"the downloaded {name} does not match its SHA-256 in {CHECKSUMS}; try again")
        folder = updates_dir()
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            if old.is_dir():
                shutil.rmtree(old, ignore_errors=True)
            else:
                old.unlink(missing_ok=True)
        os.replace(downloaded, folder / name)
        record = {"installer": name, "sha256": actual, "version": latest}
        _merge(record)
        return record
    finally:
        shutil.rmtree(work, ignore_errors=True)


def verified_installer() -> Path | None:
    """The downloaded installer of the latest version found, when it is still there with its recorded SHA-256.

    An installer of an older release than the last check found is not offered: "Update" fetches the new one.
    """
    stored = state() or {}
    name, digest, version = stored.get("installer"), stored.get("sha256"), stored.get("version")
    if not _plain_name(name) or not isinstance(digest, str) or not newer(version):
        return None
    if version != stored.get("latest"):
        return None
    if name != installer_name(version):
        return None
    path = updates_dir() / name
    try:
        if not path.is_file() or sha256(path) != digest.lower():
            return None
    except OSError:
        return None
    return path


def launch(path: Path) -> None:
    """Start the installer silently, detached from this process, which then quits."""
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([str(path), "/SILENT", "/SUPPRESSMSGBOXES"], creationflags=flags, close_fds=True)
