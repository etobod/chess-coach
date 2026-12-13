"""A backup of the player's data as one zip, and the reset of all local data (plan 054).

The backup holds a snapshot of the database taken with SQLite's backup API, the settings without any
secret, the repertoire files and a manifest; never the engine, the logs, the session key or the instance
files. D-04: a file the player may share holds no secret.

A restore brings such a zip back (plan 077): it replaces the rows, the settings and the repertoire files, and
keeps the AI spend, the secrets and the settings that belong to this computer.

A backup, a reset and a restore hold one file lock in the data folder, `data.lock`, so they exclude each other
across processes too: a `coach backup` on the command line and a reset or a restore on the site never run at once
(plan 058).
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any, Iterator

import chess_coach
from chess_coach import db, instance, paths, repertoire
from chess_coach.launcher import autostart
from chess_coach.settings import BAD_SUFFIX, Settings, SettingsError

APP = "chess-coach"
MANIFEST = "manifest.json"
SETTINGS_ENTRY = "settings.json"
_TEMP_PREFIX = "backup-"
_TEMP_SUFFIX = ".sqlite3"
# The backup zips the site writes for a download, in the data folder until sent.
DOWNLOAD_PREFIX = "download-"
# The database a restore extracts from the zip and checks, in the data folder while the restore runs.
_RESTORE_PREFIX = "restore-"
# The site's copy of an uploaded backup zip, in the data folder while the restore runs.
UPLOAD_PREFIX = "upload-"
# The settings that belong to this computer and keep their local value on a restore. Every `secret` field is kept
# too, found by its type, so a future secret is never taken from a zip. `app.update_repo` chooses whose installer
# the app downloads and runs, so it stays local unless the player takes the backup's when asked (plan 081).
LOCAL_SETTINGS = ("engine.path", "app.start_with_windows", "ui.port", "app.update_repo")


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
    and so are the copies of the data left in the data folder by an interrupted download or snapshot and an uploaded
    backup waiting for the choice of update source.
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
            # An uploaded backup waiting for the choice of update source is a copy of data too.
            _drop_waiting()
            _drain()
            leftovers += [path for path in [*_download_files(folder),
                                            *folder.glob(f"{_TEMP_PREFIX}*{_TEMP_SUFFIX}*"),
                                            *folder.glob(f"{_RESTORE_PREFIX}*{_TEMP_SUFFIX}*"),
                                            *folder.glob(f"{UPLOAD_PREFIX}*.zip")]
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


class RestoreRefused(Exception):
    """A restore refused before anything changed. `reason` is one of:
    `not_backup` (not a backup zip of this app), `newer` (made by a newer version), `damaged` (its database cannot
    be opened or is not intact), `too_large` (over `app.restore_max_mb`), `jobs` (a job is queued or running),
    `busy` (a backup, a reset or another restore held the data lock longer than `app.data_lock_seconds`) or
    `settings` (the local `settings.json` could not be read, so the values kept from it would be lost)."""

    def __init__(self, reason: str):
        super().__init__(f"restore refused: {reason}")
        self.reason = reason


@dataclasses.dataclass(frozen=True)
class RestoreLeft:
    """The files a restore could not write after the rows were replaced: `settings.json`, `repertoire/<colour>.pgn`."""

    files: list[str]

    def __bool__(self) -> bool:
        return bool(self.files)


# The name of the one uploaded copy waiting for the player's choice of update source (plan 081), or `None`. Read
# and written with `_in_use_lock` held. The copy stays claimed, so no sweep deletes it while it waits.
_waiting: str | None = None


def _drop_waiting() -> None:
    """Release the copy waiting for a choice, if any. Called with `_in_use_lock` held; `release` takes no lock."""
    global _waiting
    if _waiting is not None:
        release(paths.data_dir() / _waiting)
        _waiting = None


def claim_upload() -> Path:
    """A new empty file in the data folder for the site's copy of an uploaded zip; free it with `release`. The copy
    still waiting from an earlier choice is released first, and, as a process stopped mid-restore leaves its copy
    behind, the uploaded copies no request is using are deleted."""
    with _in_use_lock:
        _drop_waiting()
    path = _claim(UPLOAD_PREFIX, ".zip")
    with _in_use_lock:
        _drain()
        stale = [old for old in paths.data_dir().glob(f"{UPLOAD_PREFIX}*.zip") if not _in_use_now(old)]
    for old in stale:
        with contextlib.suppress(OSError):
            old.unlink()
    return path


def keep_upload(path: Path) -> None:
    """Keep the claimed copy at `path` waiting for the player's choice instead of releasing it; the copy waiting
    before, if it is another one, is released, so at most one copy waits."""
    global _waiting
    name = Path(path).name
    with _in_use_lock:
        if _waiting != name:
            _drop_waiting()
        _waiting = name


def take_upload(name: str) -> Path | None:
    """The data-folder path of the copy waiting for a choice when `name` is exactly its name, no longer waiting
    (free it with `release`); else `None`. No path is ever built from another name. `None` too, releasing the
    name, when the waiting file is gone (a reset of another process deleted it)."""
    global _waiting
    with _in_use_lock:
        if _waiting is None or name != _waiting:
            return None
        path = paths.data_dir() / _waiting
        _waiting = None
    if not path.is_file():
        release(path)
        return None
    return path


# The zip entries a restore reads, each by its exact name: no other entry is extracted, so no name from the zip
# ever becomes a file name.
_REPERTOIRE_ENTRIES = {color: f"{repertoire.FOLDER}/{color}.pgn" for color in repertoire.COLORS}
_RESTORE_ENTRIES = (MANIFEST, db.DB_FILE, SETTINGS_ENTRY, *_REPERTOIRE_ENTRIES.values())
# What reading a zip entry raises on a broken or unsupported archive (a bad CRC, a cut stream, encryption, an
# unknown compression method).
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError)


def _json_entry(archive: zipfile.ZipFile, name: str) -> Any:
    try:
        return json.loads(archive.read(name).decode("utf-8"))
    except (ValueError, *_ZIP_ERRORS) as error:
        raise RestoreRefused("not_backup") from error


def _open_zip(zip_path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as error:
        raise RestoreRefused("not_backup") from error


def _check_zip(archive: zipfile.ZipFile, local: Settings) -> tuple[int, dict, dict[str, bytes]]:
    """The checks of a backup zip before any data is read from its database: its size by the declared sizes,
    before any entry is read; then the manifest, the settings and the repertoire entries. Returns the newest
    schema this app knows, the zip's settings and the repertoire files it holds; raises `RestoreRefused`
    (`too_large`, `not_backup`, `newer`)."""
    limit = int(local.get("app.restore_max_mb")) * 1024 * 1024
    if sum(info.file_size for info in archive.infolist()) > limit:
        raise RestoreRefused("too_large")
    names = set(archive.namelist())
    if MANIFEST not in names or db.DB_FILE not in names:
        raise RestoreRefused("not_backup")
    manifest = _json_entry(archive, MANIFEST)
    if not isinstance(manifest, dict) or manifest.get("app") != APP:
        raise RestoreRefused("not_backup")
    schema = manifest.get("schema_version")
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise RestoreRefused("not_backup")
    newest = db.newest_version()
    if schema > newest:
        raise RestoreRefused("newer")
    zip_settings: Any = _json_entry(archive, SETTINGS_ENTRY) if SETTINGS_ENTRY in names else {}
    if not isinstance(zip_settings, dict):
        raise RestoreRefused("not_backup")
    pgn: dict[str, bytes] = {}
    for color, entry in _REPERTOIRE_ENTRIES.items():
        if entry in names:
            try:
                pgn[color] = archive.read(entry)
            except _ZIP_ERRORS as error:
                raise RestoreRefused("not_backup") from error
    return newest, zip_settings, pgn


UPDATE_REPO = "app.update_repo"


def update_sources(zip_path: Path) -> tuple[str, str] | None:
    """This computer's update source and the backup's, `(local, backup)`, when the backup zip at `zip_path` would
    set a different one; `None` when both are the same. The backup's is the value the app would use after taking
    the zip's settings: its valid value, else the default. Runs the zip checks of `restore`, in its order, and raises
    the same `RestoreRefused`; reads no database and writes nothing, so a damaged database is refused only by
    `restore`."""
    local = Settings.load()
    with _open_zip(Path(zip_path)) as archive:
        _, zip_settings, _ = _check_zip(archive, local)
    if local._unread is not None:
        raise RestoreRefused("settings")
    mine = local.get(UPDATE_REPO)
    theirs = Settings.from_data(zip_settings).get(UPDATE_REPO)
    return None if theirs == mine else (mine, theirs)


def restore(zip_path: Path, take_update_repo: bool = False) -> RestoreLeft:
    """Replace the local data with the backup zip at `zip_path`: every row except the AI spend (`ai_usage`) and the
    queued or running jobs of the zip, the settings except the secrets and `LOCAL_SETTINGS`, and the repertoire
    files (a colour the zip lacks is removed). An older backup is migrated first. The update source
    `app.update_repo` stays local unless `take_update_repo` is set: then it is the zip's (see `update_sources`).
    Raises `RestoreRefused`, changing nothing, when the zip cannot be restored. The database file is never
    swapped: its rows are replaced in one `BEGIN IMMEDIATE` transaction, so connections opened before keep working.
    The restore holds the data lock `data.lock` from before that transaction to the last file written.
    Returns `RestoreLeft`: the files that could not be written after the rows were replaced."""
    zip_path = Path(zip_path)
    local = Settings.load()
    with _open_zip(zip_path) as archive:
        # 1. The zip: its size, the manifest, the settings and the repertoire entries.
        newest, zip_settings, pgn = _check_zip(archive, local)
        # 2. The local settings: the values kept from them must be readable.
        if local._unread is not None:
            raise RestoreRefused("settings")
        # 3. The database: extracted into the data folder, migrated and checked there.
        temp = _claim(_RESTORE_PREFIX, _TEMP_SUFFIX)
        try:
            try:
                with archive.open(db.DB_FILE) as source, open(temp, "wb") as target:
                    shutil.copyfileobj(source, target)
            except _ZIP_ERRORS as error:
                raise RestoreRefused("not_backup") from error
            _check_restored(temp, newest)
            # 4.–7. With the data lock held.
            with contextlib.ExitStack() as held:
                try:
                    held.enter_context(_data_lock())
                except TimeoutError as error:
                    raise RestoreRefused("busy") from error
                # The settings file is checked again under the lock, before any row changes.
                local = Settings.load()
                if local._unread is not None:
                    raise RestoreRefused("settings")
                _replace_rows(temp)
                # The settings writers do not take the data lock, so the kept values are read once more right after
                # the rows are replaced: a key saved while the rows were copied stays. A file that cannot be read
                # then (unreadable, or moved to `.bad` as unparseable, or gone) gives defaults, so the values read
                # under the lock before the rows changed are used instead.
                latest = Settings.load()
                read = latest._unread is None and latest.path.exists()
                left = _restore_settings(latest if read else local, zip_settings, take_update_repo)
                left += _restore_repertoire(pgn)
        finally:
            # A temp file that cannot be deleted now (an antivirus holding it) never hides the result: the reset's
            # sweep deletes it later.
            with contextlib.suppress(OSError):
                _remove(temp)
            release(temp)
    return RestoreLeft(left)


def _check_restored(temp: Path, newest: int) -> None:
    """Refuse a database made by a newer version (`newer`) or one that cannot be opened or is not intact (`damaged`);
    an older schema is migrated in place."""
    try:
        with contextlib.closing(sqlite3.connect(temp)) as plain:
            version = plain.execute("PRAGMA user_version").fetchone()[0]
        if version > newest:
            raise RestoreRefused("newer")
        with contextlib.closing(db.connect(temp)) as conn:
            result = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as error:
        raise RestoreRefused("damaged") from error
    if result != [("ok",)]:
        raise RestoreRefused("damaged")


def _replace_rows(temp: Path) -> None:
    """Replace every row of the live database except `KEPT_TABLES` with the rows of the checked copy at `temp`; the
    copy's queued or running jobs are left out. One `BEGIN IMMEDIATE` transaction, which also checks that no job is
    queued or running."""
    with contextlib.closing(db.connect()) as conn:
        # ATTACH runs outside a transaction.
        conn.execute("ATTACH DATABASE ? AS restored", (str(temp),))
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                # A job holding the write lock past the busy timeout is a running job: refused, not a crash.
                if "locked" not in str(error) and "busy" not in str(error):
                    raise
                raise RestoreRefused("jobs") from error
            try:
                # Self-references and the order of the inserts are checked at the commit.
                conn.execute("PRAGMA defer_foreign_keys = ON")
                placeholders = ", ".join("?" for _ in ACTIVE_JOB_STATES)
                active = conn.execute(f"SELECT COUNT(*) FROM main.jobs WHERE state IN ({placeholders})",
                                      ACTIVE_JOB_STATES).fetchone()[0]
                if active:
                    raise RestoreRefused("jobs")
                tables = [name for name in _tables_children_first(conn) if name not in KEPT_TABLES]
                for name in tables:
                    conn.execute(f'DELETE FROM main."{name}"')
                restored = {row[0] for row in conn.execute(
                    "SELECT name FROM restored.sqlite_master WHERE type = 'table'")}
                for name in reversed(tables):
                    if name not in restored:
                        continue
                    columns = ", ".join(f'"{row[1]}"' for row in conn.execute(f'PRAGMA main.table_info("{name}")'))
                    query = f'INSERT INTO main."{name}" ({columns}) SELECT {columns} FROM restored."{name}"'
                    if name == "jobs":
                        conn.execute(f"{query} WHERE state NOT IN ({placeholders})", ACTIVE_JOB_STATES)
                    else:
                        conn.execute(query)
                conn.commit()
            except BaseException as error:
                conn.rollback()
                if isinstance(error, sqlite3.IntegrityError):
                    # The copy's rows break a key: checked at the commit, as the foreign keys are deferred.
                    raise RestoreRefused("damaged") from error
                raise
        finally:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("DETACH DATABASE restored")


def _restore_settings(local: Settings, data: dict, take_update_repo: bool = False) -> list[str]:
    """Write the zip's settings, with the local value of every secret and of `LOCAL_SETTINGS` (but `app.update_repo`
    as the zip gives it when `take_update_repo` is set). A failure is reported as the file left, never raised: the
    rows are already replaced."""
    restored = Settings.from_data(data)
    kept = [key for key, field in restored.fields.items()
            if field.type == "secret" or (key in LOCAL_SETTINGS and not (take_update_repo and key == UPDATE_REPO))]
    for key in kept:
        restored._values.pop(key, None)
        restored._invalid.pop(key, None)
        if key in local._values:
            restored._values[key] = local._values[key]
        elif key in local._invalid:
            restored._invalid[key] = local._invalid[key]
    try:
        restored.save()
    except (OSError, SettingsError):
        return [SETTINGS_ENTRY]
    return []


def _restore_repertoire(pgn: dict[str, bytes]) -> list[str]:
    """Write each colour's file the zip holds, atomically, and remove the others. A failure is reported as the file
    left, never raised."""
    left = []
    for color in repertoire.COLORS:
        target = repertoire.path(color)
        try:
            if color in pgn:
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(pgn[color])
                    os.replace(tmp, target)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise
            else:
                with contextlib.suppress(FileNotFoundError):
                    target.unlink()
        except OSError:
            left.append(_REPERTOIRE_ENTRIES[color])
    return left
