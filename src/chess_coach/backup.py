"""A backup of the player's data as one zip, and the reset of all local data (plan 054).

The backup holds a snapshot of the database taken with SQLite's backup API, the settings without any
secret, the repertoire files and a manifest; never the engine, the logs, the session key or the instance
files. D-04: a file the player may share holds no secret.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any

import chess_coach
from chess_coach import db, paths, repertoire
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
# Held by a backup while it reads the data and by a reset while it deletes it: a backup is never a mix of
# the data before a reset and after it.
_data_lock = threading.Lock()


def _claim(prefix: str, suffix: str) -> Path:
    """A new empty temporary file in the data folder, marked in use until `release`."""
    with _in_use_lock:
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=paths.data_dir())
        os.close(fd)
        path = Path(name)
        _in_use.add(path.name)
    return path


def release(path: Path) -> None:
    """Delete a file made by `_claim` or `start_download` and take it off the files in use."""
    with contextlib.suppress(OSError):
        Path(path).unlink()
    with _in_use_lock:
        _in_use.discard(Path(path).name)


def _in_use_now(path: Path) -> bool:
    # A snapshot's -wal, -shm and -journal files belong to it.
    return any(path.name.startswith(name) for name in _in_use)


def start_download() -> Path:
    """A new temporary file for a backup download, in use until `release`. A process stopped while sending
    leaves its file behind, so the download files no backup is using are deleted first."""
    path = _claim(DOWNLOAD_PREFIX, ".zip")
    with _in_use_lock:
        stale = [old for old in paths.data_dir().glob(f"{DOWNLOAD_PREFIX}*.zip") if not _in_use_now(old)]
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
    data folder and always deleted; a failed backup leaves no partial zip either. A reset in this process waits
    until the backup is written."""
    with _data_lock:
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
        try:
            with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.write(snapshot, db.DB_FILE)
                archive.writestr(SETTINGS_ENTRY, json.dumps(settings, indent=2, sort_keys=True) + "\n")
                archive.writestr(MANIFEST, json.dumps(manifest, indent=2) + "\n")
                for color in repertoire.COLORS:
                    stored = repertoire.path(color)
                    if stored.is_file():
                        archive.write(stored, f"{repertoire.FOLDER}/{color}.pgn")
        except BaseException:
            with contextlib.suppress(OSError):
                target.unlink()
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
    """A reset asked for while a job is queued or running; `reason` is `jobs`."""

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
    the logs, the session key and the instance files are not touched.
    Refused with `ResetRefused` while a job is queued or running: the check and the deletion are one
    `BEGIN IMMEDIATE` transaction. A backup in this process being written is waited for; the files a backup
    is sending right now are left to it.
    Returns `ResetLeft`: the names of the files that could not be deleted, and whether the start-at-login entry
    could not be removed."""
    with _data_lock:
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
            leftovers += [path for path in [*folder.glob(f"{DOWNLOAD_PREFIX}*.zip"),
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
