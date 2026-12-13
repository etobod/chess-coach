"""A backup of the player's data as one zip, and the reset of all local data (plan 054).

The backup holds a snapshot of the database taken with SQLite's backup API, the settings without any
secret, the repertoire files and a manifest; never the engine, the logs, the session key or the instance
files. D-04: a file the player may share holds no secret.

A backup and a reset hold one file lock in the data folder, `data.lock`, so they exclude each other across
processes too: a `coach backup` on the command line and a reset on the site never run at once (plan 058).
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Iterator

import chess_coach
from chess_coach import db, instance, paths, repertoire
from chess_coach.launcher import autostart
from chess_coach.settings import BAD_SUFFIX, Settings

APP = "chess-coach"
MANIFEST = "manifest.json"
SETTINGS_ENTRY = "settings.json"
_TEMP_PREFIX = "backup-"
_TEMP_SUFFIX = ".sqlite3"
# The backup zips the site writes for a download, in the data folder until sent.
DOWNLOAD_PREFIX = "download-"


# The names of the temporary files in the data folder that a backup is writing or sending right now: the sweep
# of leftovers (the next download's and the reset's) never deletes one of them.
_in_use: set[str] = set()
_in_use_lock = threading.Lock()
# The names `release` has let go of, taken off `_in_use` by the next block that holds `_in_use_lock`. `release`
# may run as a garbage-collection finalizer on any thread, even one holding `_in_use_lock`, so it never takes the
# lock; a deque's append and popleft are thread-safe.
_released: collections.deque[str] = collections.deque()
# The file locked by a backup while it reads the data and by a reset while it deletes it, in this process or
# another one (the command line and the site): a backup is never a mix of the data before a reset and after it.
DATA_LOCK = "data.lock"


@contextlib.contextmanager
def _data_lock() -> Iterator[None]:
    """Hold the data lock `<data>/data.lock`; wait up to `app.data_lock_seconds`, then raise `TimeoutError`.
    A new handle on each use, so two threads of one process exclude each other as two processes do."""
    wait = float(Settings.load().get("app.data_lock_seconds"))
    folder = paths.data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / DATA_LOCK
    handle = open(path, "a+b")
    try:
        deadline = time.monotonic() + wait
        while not instance.try_lock(handle):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{path} was held for {wait:g} s")
            time.sleep(instance.LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            instance.unlock(handle)
    finally:
        handle.close()


def _claim(prefix: str, suffix: str) -> Path:
    """A new empty temporary file in the data folder, marked in use until `release`."""
    with _in_use_lock:
        _drain()
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=paths.data_dir())
        os.close(fd)
        path = Path(name)
        _in_use.add(path.name)
    return path


def release(path: Path) -> None:
    """Delete a file made by `_claim` or `start_download` and take it off the files in use. Takes no lock, so it
    is safe as a finalizer on any thread: the name leaves `_in_use` at the next `_drain`."""
    with contextlib.suppress(OSError):
        Path(path).unlink()
    _released.append(Path(path).name)


def _drain() -> None:
    """Take the names `release` let go of off `_in_use`. Called with `_in_use_lock` held, before `_in_use` is read."""
    while True:
        try:
            name = _released.popleft()
        except IndexError:
            return
        _in_use.discard(name)


def _in_use_now(path: Path) -> bool:
    # A snapshot's -wal, -shm and -journal files belong to it.
    return any(path.name.startswith(name) for name in _in_use)


def _download_files(folder: Path) -> list[Path]:
    """The download zips in `folder` and the temporary zips a backup writes before moving one into place."""
    return [*folder.glob(f"{DOWNLOAD_PREFIX}*.zip"), *folder.glob(f"{DOWNLOAD_PREFIX}*.zip.*.tmp")]


def start_download() -> Path:
    """A new temporary file for a backup download, in use until `release`. A process stopped while sending
    leaves its file behind, so the download files no backup is using are deleted first."""
    path = _claim(DOWNLOAD_PREFIX, ".zip")
    with _in_use_lock:
        _drain()
        stale = [old for old in _download_files(paths.data_dir()) if not _in_use_now(old)]
    for old in stale:
        with contextlib.suppress(OSError):
            old.unlink()
    return path


def _remove(path: Path) -> None:
    for name in (path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal")):
        with contextlib.suppress(FileNotFoundError):
            name.unlink()


def write_backup(target: Path) -> dict[str, Any]:
    """Write the backup zip to `target` and return its manifest. A temporary copy of the database is made in the
    data folder and always deleted. The zip is written to a temporary file beside `target` and moved onto it only
    when complete: a failed backup leaves no partial zip and a file already at `target` unchanged.
    The whole backup holds the data lock `data.lock`, shared across processes: a reset, in this process or another
    one, waits until the backup is written, and the snapshot exists only while the lock is held. Raises
    `TimeoutError` (an `OSError`) when the lock stays held longer than `app.data_lock_seconds`."""
    with _data_lock():
        return _write_backup(Path(target))


def _write_backup(target: Path) -> dict[str, Any]:
    snapshot = _claim(_TEMP_PREFIX, _TEMP_SUFFIX)
    try:
        with contextlib.closing(db.connect()) as source:
            schema = source.execute("PRAGMA user_version").fetchone()[0]
            with contextlib.closing(sqlite3.connect(snapshot)) as copy:
                source.backup(copy)
                # The copy is one self-contained file: no write-ahead log beside it.
                copy.execute("PRAGMA journal_mode = DELETE")
        manifest = {
            "app": APP, "app_version": chess_coach.__version__, "schema_version": schema,
            "created_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        }
        settings = Settings.load().as_dict(public=True)
        # The zip is written beside the target and moved onto it only when complete, so a failed backup never
        # touches a file already at the target. Its name starts with the target's, so a claimed download's
        # temporary zip counts as in use too.
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
        os.close(fd)
        partial = Path(name)
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.write(snapshot, db.DB_FILE)
                archive.writestr(SETTINGS_ENTRY, json.dumps(settings, indent=2, sort_keys=True) + "\n")
                archive.writestr(MANIFEST, json.dumps(manifest, indent=2) + "\n")
                for color in repertoire.COLORS:
                    stored = repertoire.path(color)
                    if stored.is_file():
                        archive.write(stored, f"{repertoire.FOLDER}/{color}.pgn")
            os.replace(partial, target)
        except BaseException:
            with contextlib.suppress(OSError):
                partial.unlink()
            raise
        return manifest
    finally:
        _remove(snapshot)
        release(snapshot)


# Rows a reset keeps: the month's AI spend, which the budget cap is checked against (B-29, D-10).
KEPT_TABLES = ("ai_usage",)
# The setting whose start-at-login entry lives outside the data folder; the reset removes that entry too.
AUTOSTART_KEY = "app.start_with_windows"
ACTIVE_JOB_STATES = ("queued", "running")


class ResetRefused(Exception):
    """A reset refused: `reason` is `jobs` (a job is queued or running) or `busy` (a backup or another reset
    held the data lock longer than `app.data_lock_seconds`)."""

    def __init__(self, reason: str = "jobs"):
        super().__init__(f"reset refused: {reason}")
        self.reason = reason


def _tables_children_first(conn: sqlite3.Connection) -> list[str]:
    """Every user table, each one after the tables that refer to it by a foreign key."""
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    parents = {name: {row[2] for row in conn.execute(f'PRAGMA foreign_key_list("{name}")')} - {name}
               for name in names}
    ordered: list[str] = []
    placed: set[str] = set()

    def place(name: str, path: tuple[str, ...]) -> None:
        if name in placed or name in path:
            return
        for child in names:
            if name in parents[child]:
                place(child, path + (name,))
        placed.add(name)
        ordered.append(name)

    for name in names:
        place(name, ())
    return ordered


@dataclasses.dataclass(frozen=True)
class ResetLeft:
    """What a reset could not delete after the rows were gone: file names, and the start-at-login entry."""

    files: list[str]
    autostart: bool = False

    def __bool__(self) -> bool:
        return bool(self.files) or self.autostart


def reset_all() -> ResetLeft:
    """Delete all local data: every row except the AI spend, the settings files and the repertoire files, so the
    app starts again at the welcome screen. A start-at-login entry the settings had turned on is removed with them,
    and so are the copies of the data left in the data folder by an interrupted download or snapshot.
    The database file and its schema stay, so connections opened before keep working; the downloaded engine,
    the logs, the session key, the instance files, the update check's `update.json` and the downloaded installer
    folder `updates/` are not touched.
    Refused with `ResetRefused` while a job is queued or running: the check and the deletion are one
    `BEGIN IMMEDIATE` transaction. The reset holds the data lock `data.lock`, shared across processes, from before
    that transaction to the end of its sweep: a backup being written, in this process or another one, is waited
    for, and its snapshot is never deleted under it; the files a backup is sending right now are left to it.
    Refused with `ResetRefused("busy")`, changing nothing, when the lock stays held longer than
    `app.data_lock_seconds`. `data.lock` itself is never deleted.
    Returns `ResetLeft`: the names of the files that could not be deleted, and whether the start-at-login entry
    could not be removed."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(_data_lock())
        except TimeoutError as error:
            raise ResetRefused("busy") from error
        with contextlib.closing(db.connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                # A job holding the write lock past the busy timeout is a running job: refused, not a crash.
                if "locked" not in str(error) and "busy" not in str(error):
                    raise
                raise ResetRefused("jobs") from error
            try:
                placeholders = ", ".join("?" for _ in ACTIVE_JOB_STATES)
                active = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE state IN ({placeholders})",
                                      ACTIVE_JOB_STATES).fetchone()[0]
                if active:
                    raise ResetRefused("jobs")
                for name in _tables_children_first(conn):
                    if name not in KEPT_TABLES:
                        conn.execute(f'DELETE FROM "{name}"')
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        # The rows are gone: from here on every step runs whatever the others do, and a file that cannot be
        # deleted is reported, never raised.
        autostart_was_on = bool(Settings.load().get(AUTOSTART_KEY))
        settings_file = Settings().path
        folder = paths.data_dir()
        leftovers = [
            *settings_file.parent.glob(settings_file.name),
            # A corrupt file set aside by Settings.load, and an interrupted save's temporary file.
            *settings_file.parent.glob(f"{settings_file.name}{BAD_SUFFIX}"),
            *settings_file.parent.glob(f"{settings_file.name}.*.tmp"),
            *(repertoire.path(color) for color in repertoire.COLORS),
        ]
        with _in_use_lock:
            _drain()
            leftovers += [path for path in [*_download_files(folder),
                                            *folder.glob(f"{_TEMP_PREFIX}*{_TEMP_SUFFIX}*")]
                          if not _in_use_now(path)]
        failed = []
        for path in leftovers:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                failed.append(path.name)
        autostart_failed = False
        if autostart_was_on:
            try:
                autostart.apply(False)
            except OSError:
                autostart_failed = True
        return ResetLeft(failed, autostart_failed)
