"""The running instance of the site: `instance.json` and the launcher's start lock.

While a server answers, `<data>/instance.json` holds its pid, port and a random
token, and `GET /instance` returns that token, so a launcher can tell a live
server from a stale file. A launcher holds `<data>/launcher.lock` while it
starts a server, so two quick clicks never start two.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator

import httpx

FILE_NAME = "instance.json"
LOCK_NAME = "launcher.lock"
HOST = "127.0.0.1"
LOCK_POLL_SECONDS = 0.1


def _path(data_dir: Path) -> Path:
    return Path(data_dir) / FILE_NAME


def new_token() -> str:
    """A random token for one run of the server."""
    return secrets.token_urlsafe(16)


def write(data_dir: Path, port: int, token: str | None = None) -> str:
    """Write `instance.json` atomically for this process and `port`; return its token."""
    token = token or new_token()
    folder = Path(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    record = {"pid": os.getpid(), "port": int(port), "token": token}
    handle, temp = tempfile.mkstemp(dir=folder, prefix=".instance-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(record, out)
        os.replace(temp, _path(folder))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return token


def read(data_dir: Path) -> dict | None:
    """The record of `instance.json`, or None when it is missing or not a valid record."""
    try:
        record = json.loads(_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    port, token = record.get("port"), record.get("token")
    if isinstance(port, bool) or not isinstance(port, int) or not isinstance(token, str) or not token:
        return None
    return record


def remove(data_dir: Path, token: str | None) -> bool:
    """Remove `instance.json` when it still holds `token` (or is unreadable and `token` is None)."""
    record = read(data_dir)
    path = _path(data_dir)
    if record is None:
        if token is not None or not path.exists():
            return False
    elif record.get("token") != token:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def alive(record: dict | None, timeout: float) -> bool:
    """True only when the server named by `record` answers `GET /instance` with the same token."""
    if not record:
        return False
    url = f"http://{HOST}:{record['port']}/instance"
    try:
        # trust_env=False: a proxy from HTTP_PROXY and the like must not get the local check.
        response = httpx.get(url, timeout=timeout, trust_env=False)
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        return response.json().get("token") == record["token"]
    except (ValueError, AttributeError):
        return False


def _try_lock(handle) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def start_lock(data_dir: Path, wait_seconds: float | None = None) -> Iterator[None]:
    """Hold the exclusive start lock; wait up to `app.start_lock_seconds`, then raise `TimeoutError`."""
    if wait_seconds is None:
        from chess_coach.settings import Settings

        wait_seconds = float(Settings.load().get("app.start_lock_seconds"))
    folder = Path(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    handle = open(folder / LOCK_NAME, "a+b")
    try:
        deadline = time.monotonic() + wait_seconds
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"another launcher held {folder / LOCK_NAME} for {wait_seconds:g} s")
            time.sleep(LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            _unlock(handle)
    finally:
        handle.close()
