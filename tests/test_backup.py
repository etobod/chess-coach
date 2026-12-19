"""Plan 054 M2, M3: the backup zip and the reset of all local data (AC-01 to AC-05, AC-22, AC-26, AC-28, AC-31).
Plan 058: a failed backup keeps the target, a lock-free release, one data lock across processes (AC-01 to AC-04).
Plan 077: the restore of a backup zip (AC-01 to AC-11, AC-18, AC-20, AC-21)."""

import contextlib
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

import chess_coach
from chess_coach import backup, db, repertoire
from chess_coach.launcher import autostart
from chess_coach.settings import Settings

# Assumptions kept in one place (plan 054 M2/M3 fixes the names):
# - `backup.write_backup(target)` writes the zip; `backup.reset_all()` resets; `backup.ResetRefused` is raised;
# - the data come from `tools/seed_ui_data.py` (profile lichess:alice, five analysed games with moves, mistakes,
#   a note, drills, an explanation, one AI spend row and a White repertoire), copied per test.

SEED_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"
API_KEY = "sk-ant-test-Backup0123456789"
CONTACT = "player@example.com"
COMPARED_TABLES = ("games", "moves", "mistakes", "notes", "drills", "annotations")
OTHER_FILES = ("engine/stockfish.exe", "engine/nnue/net.bin", "logs/coach.log", "web_session.key",
               "instance.json", "launcher.lock")


@pytest.fixture(scope="module")
def _seeded_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed") / "ui-game"
    folder.mkdir()
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(folder)], capture_output=True, text=True,
                         timeout=300)
    assert run.returncode == 0, run.stderr
    return folder


@pytest.fixture
def data(_seeded_template, tmp_path, monkeypatch):
    """A copy of the seeded data folder with a stored key, a contact and files a backup must leave out."""
    folder = tmp_path / "data"
    shutil.copytree(_seeded_template, folder)
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    for name in OTHER_FILES:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"content of {name}".encode())
    settings = Settings.load()
    settings.set("ai.api_key", API_KEY)
    settings.set("import.contact", CONTACT)
    settings.save()
    return folder


# ------------------------------------------------------------ helpers


def _rows(conn, table):
    return sorted(tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"').fetchall())


def _all_tables(conn):
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _files(folder):
    # `data.lock` is the permanent data lock a backup and a reset take (plan 058), not a temporary file.
    return sorted(str(path.relative_to(folder)).replace("\\", "/") for path in folder.rglob("*")
                  if path.is_file() and path.name != backup.DATA_LOCK)


def _digests(folder):
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file()}


def _snapshot_db(zip_path, tmp_path):
    """The backup's database, extracted to a file of its own."""
    target = tmp_path / "extracted" / "coach.sqlite3"
    target.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        target.write_bytes(archive.read("coach.sqlite3"))
    return target


def _add_black_repertoire(data):
    white = repertoire.path("white")
    assert white.is_file(), "the seed has no White repertoire"
    repertoire.save("black", white.read_bytes())


# ------------------------------------------------------------ AC-01


def test_backup_entries_and_rows(data, tmp_path):
    for case, colours in (("white", ("white",)), ("both", ("white", "black")), ("none", ())):
        for colour in repertoire.COLORS:
            if colour not in colours:
                repertoire.clear(colour)
        if "black" in colours:
            _add_black_repertoire(data)
        before = _files(data)
        target = tmp_path / f"backup-{case}.zip"

        backup.write_backup(target)

        with zipfile.ZipFile(target) as archive:
            names = sorted(archive.namelist())
        expected = sorted(["coach.sqlite3", "settings.json", "manifest.json"]
                          + [f"repertoire/{colour}.pgn" for colour in colours])
        assert names == expected, case
        # No temporary file is left in the data folder.
        assert _files(data) == before, case

    copy = _snapshot_db(tmp_path / "backup-white.zip", tmp_path)
    with contextlib.closing(sqlite3.connect(copy)) as restored, contextlib.closing(db.connect()) as live:
        for table in COMPARED_TABLES:
            live_rows = _rows(live, table)
            assert live_rows, f"the seed has no {table} rows"
            assert _rows(restored, table) == live_rows, table


def test_backup_repertoire_entry_is_the_file(data, tmp_path):
    target = tmp_path / "backup.zip"

    backup.write_backup(target)

    with zipfile.ZipFile(target) as archive:
        assert archive.read("repertoire/white.pgn") == repertoire.path("white").read_bytes()


# ------------------------------------------------------------ AC-02


def test_backup_settings_without_key(data, tmp_path):
    target = tmp_path / "backup.zip"

    backup.write_backup(target)

    with zipfile.ZipFile(target) as archive:
        stored = json.loads(archive.read("settings.json"))
        manifest = json.loads(archive.read("manifest.json"))
        raw = archive.read("settings.json").decode("utf-8")
    expected = Settings.load().as_dict()
    assert expected["ai.api_key"] == API_KEY
    del expected["ai.api_key"]
    assert stored == expected
    assert API_KEY not in raw
    assert stored["import.contact"] == CONTACT

    with contextlib.closing(db.connect()) as conn:
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
    assert {key: manifest[key] for key in ("app", "app_version", "schema_version")} == {
        "app": "chess-coach", "app_version": chess_coach.__version__, "schema_version": schema}
    created = dt.datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    assert created.utcoffset() == dt.timedelta(0)
    assert abs((dt.datetime.now(dt.timezone.utc) - created).total_seconds()) < 300


# ------------------------------------------------------------ AC-03


def test_backup_during_write_transaction(data, tmp_path):
    target = tmp_path / "backup.zip"
    writer = db.connect()
    try:
        committed = _rows(writer, "profiles")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO profiles (source, username) VALUES ('chesscom', 'uncommitted')")
        outcome = {}

        def run():
            try:
                backup.write_backup(target)
                outcome["done"] = True
            except Exception as error:  # reported by the assertion below
                outcome["error"] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout=60)
        assert not thread.is_alive(), "the backup waited on the open write transaction"
        assert outcome == {"done": True}, outcome
    finally:
        writer.rollback()
        writer.close()

    copy = _snapshot_db(target, tmp_path)
    with contextlib.closing(sqlite3.connect(copy)) as restored:
        assert _rows(restored, "profiles") == committed
        assert restored.execute("SELECT COUNT(*) FROM profiles WHERE username = 'uncommitted'").fetchone()[0] == 0


# ------------------------------------------------------------ AC-04


def test_reset_empties_data_keeps_engine(data):
    _add_black_repertoire(data)
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.save()
    engine_before = _digests(data / "engine")
    early = db.connect()
    try:
        assert early.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued', 'running')").fetchone()[0] == 0
        spend = _rows(early, "ai_usage")
        assert spend, "the seed has no AI spend row"
        schema = early.execute("PRAGMA user_version").fetchone()[0]
        tables = _all_tables(early)
        assert _rows(early, "games"), "the seed has no games"

        backup.reset_all()

        # A connection opened before the reset reads the empty tables without an error.
        for table in tables:
            if table != "ai_usage":
                assert early.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0, table
        assert _rows(early, "ai_usage") == spend
    finally:
        early.close()

    assert (data / "coach.sqlite3").is_file()
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == schema
        assert _all_tables(conn) == tables
    assert not (data / "settings.json").exists()
    loaded = Settings.load()
    assert loaded.as_dict() == Settings().as_dict()
    assert (loaded.get("ai.api_key"), loaded.get("import.contact"), loaded.get("app.first_run_done")) == (
        "", "", False)
    assert not repertoire.path("white").exists()
    assert not repertoire.path("black").exists()
    assert _digests(data / "engine") == engine_before


# ------------------------------------------------------------ AC-05


def _state(data):
    with contextlib.closing(db.connect()) as conn:
        rows = {table: _rows(conn, table) for table in _all_tables(conn)}
    files = {name: (data / name).read_bytes() for name in ("settings.json", "repertoire/white.pgn",
                                                           "repertoire/black.pgn")}
    return rows, files


@pytest.mark.parametrize("job_state", ["queued", "running"])
def test_reset_refused_with_job(data, job_state):
    _add_black_repertoire(data)
    with contextlib.closing(db.connect()) as conn:
        conn.execute("INSERT INTO jobs (kind, state) VALUES ('sync', ?)", (job_state,))
        conn.commit()
    before = _state(data)

    with pytest.raises(backup.ResetRefused):
        backup.reset_all()

    assert _state(data) == before


# ------------------------------------------------------------ AC-22


class _FakeWinreg:
    """The part of `winreg` the start-at-login writer uses, over a dict of (root, key) -> {name: value}."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.keys = {}

    @contextlib.contextmanager
    def CreateKeyEx(self, root, key, reserved=0, access=0):
        yield self.keys.setdefault((root, key), {})

    def SetValueEx(self, key, name, reserved, kind, value):
        key[name] = value

    def DeleteValue(self, key, name):
        if name not in key:
            raise FileNotFoundError(name)
        del key[name]


def test_reset_removes_login_entry(data, monkeypatch, tmp_path):
    registry = _FakeWinreg()
    command = [str(tmp_path / "coach-app.exe")]
    real_apply = autostart.apply
    calls = []

    def fake_system_apply(enabled, **kwargs):
        calls.append(enabled)
        real_apply(enabled, platform="win32", winreg=registry, command=command)

    monkeypatch.setattr(autostart, "apply", fake_system_apply)
    # The app wrote the entry when the player turned "Start with Windows" on.
    settings = Settings.load()
    settings.set("app.start_with_windows", True)
    settings.save()
    real_apply(True, platform="win32", winreg=registry, command=command)
    run_key = registry.keys[("HKCU", autostart.RUN_KEY)]
    assert autostart.RUN_VALUE in run_key

    backup.reset_all()

    assert autostart.RUN_VALUE not in run_key
    assert calls == [False]
    assert Settings.load().get("app.start_with_windows") is False


# ------------------------------------------------------------ AC-26, AC-28


def test_reset_removes_download_and_snapshot_copies(data):
    copies = ["download-a1b2.zip", "download-c3d4.zip", "backup-e5f6.sqlite3", "backup-e5f6.sqlite3-wal",
              "backup-e5f6.sqlite3-journal"]
    for name in copies:
        (data / name).write_bytes(b"a copy of the data")

    backup.reset_all()

    assert [name for name in copies if (data / name).exists()] == []
    for name in OTHER_FILES:
        assert (data / name).is_file(), name


def test_reset_leaves_no_settings_file(data):
    (data / "settings.json.bad").write_text("{ a corrupt file set aside earlier", encoding="utf-8")
    (data / "settings.json.x1y2.tmp").write_text("{}", encoding="utf-8")

    backup.reset_all()

    assert [path.name for path in data.iterdir() if path.name.startswith("settings.json")] == []


def test_reset_with_corrupt_settings_leaves_no_settings_file(data):
    (data / "settings.json").write_text("{ not json", encoding="utf-8")

    backup.reset_all()

    assert [path.name for path in data.iterdir() if path.name.startswith("settings.json")] == []


def test_reset_check_and_delete_one_transaction(data, monkeypatch):
    statements = []
    real_connect = db.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "connect", traced_connect)

    backup.reset_all()

    upper = [statement.strip().upper() for statement in statements]
    begin = upper.index("BEGIN IMMEDIATE")
    check = next(i for i, s in enumerate(upper) if "FROM JOBS" in s and s.startswith("SELECT"))
    deletes = [i for i, s in enumerate(upper) if s.startswith("DELETE FROM")]
    assert deletes, "the reset deleted no rows"
    commit = next(i for i, s in enumerate(upper) if i > begin and s.startswith("COMMIT"))
    assert begin < check < deletes[0] and deletes[-1] < commit
    between = upper[begin + 1:commit]
    assert not any(s.startswith(("BEGIN", "COMMIT", "ROLLBACK", "END")) for s in between)


# ------------------------------------------------------------ AC-31


def _backup_contents(zip_path, tmp_path):
    """The backup's games count, its settings and its repertoire entries."""
    copy = _snapshot_db(zip_path, tmp_path)
    with contextlib.closing(sqlite3.connect(copy)) as restored:
        games = restored.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    with zipfile.ZipFile(zip_path) as archive:
        settings = json.loads(archive.read("settings.json"))
        repertoires = sorted(name for name in archive.namelist() if name.startswith("repertoire/"))
    return games, settings, repertoires


@pytest.mark.parametrize("paused", ["reset", "backup"])
def test_backup_during_reset_is_all_or_nothing(data, tmp_path, monkeypatch, paused):
    old_settings = Settings.load().as_dict(public=True)
    default_settings = Settings().as_dict(public=True)
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] > 0, "the seed has no games"
    assert repertoire.path("white").is_file(), "the seed has no White repertoire"
    target = tmp_path / "backup.zip"
    at_pause = threading.Event()
    go_on = threading.Event()
    real_unlink = Path.unlink
    real_load = Settings.load.__func__

    def pause_once():
        if not at_pause.is_set():
            at_pause.set()
            go_on.wait(timeout=30)

    def unlink(self, *args, **kwargs):
        # The reset has deleted the rows and is about to delete the settings file.
        if paused == "reset" and threading.current_thread().name == "reset" and self.name == "settings.json":
            pause_once()
        return real_unlink(self, *args, **kwargs)

    def load(cls, *args, **kwargs):
        # The backup has copied the database and is about to read the settings. Only the read made while the
        # backup holds the data lock: the lock's own read of its wait comes before the lock (plan 058).
        if (paused == "backup" and threading.current_thread().name == "backup"
                and sys._getframe(1).f_code.co_name == "_write_backup"):
            pause_once()
        return real_load(cls, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(Settings, "load", classmethod(load))
    outcome = {}

    def run(name, call):
        try:
            call()
            outcome[name] = "done"
        except Exception as error:  # reported by the assertion below
            outcome[name] = error

    first, second = ("reset", "backup") if paused == "reset" else ("backup", "reset")
    calls = {"reset": backup.reset_all, "backup": lambda: backup.write_backup(target)}
    threads = {name: threading.Thread(target=run, args=(name, calls[name]), name=name, daemon=True)
               for name in (first, second)}
    threads[first].start()
    assert at_pause.wait(timeout=60), f"the {first} never reached the pause"
    threads[second].start()
    threads[second].join(timeout=2)
    go_on.set()
    for thread in threads.values():
        thread.join(timeout=60)
        assert not thread.is_alive(), f"the {thread.name} did not finish"
    assert outcome == {"reset": "done", "backup": "done"}, outcome

    games, settings, repertoires = _backup_contents(target, tmp_path)
    all_old = (games > 0, settings, repertoires) == (True, old_settings, ["repertoire/white.pgn"])
    none_old = (games, settings, repertoires) == (0, default_settings, [])
    assert all_old or none_old, (games, settings == old_settings, settings == default_settings, repertoires)


# ------------------------------------------------------------ plan 058 AC-01


def test_failed_backup_keeps_file_at_target(data, tmp_path, monkeypatch):
    folder = tmp_path / "out"
    folder.mkdir()
    target = folder / "weekly.zip"
    old = b"last week's good backup"
    target.write_bytes(old)

    def full_disk(self, *args, **kwargs):
        raise OSError("disk full 4711")

    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, "writestr", full_disk)
        with pytest.raises(OSError, match="disk full 4711"):
            backup.write_backup(target)

    assert target.read_bytes() == old
    assert [path.name for path in folder.iterdir()] == ["weekly.zip"]

    backup.write_backup(target)

    assert [path.name for path in folder.iterdir()] == ["weekly.zip"]
    assert target.read_bytes() != old
    with zipfile.ZipFile(target) as archive:
        assert sorted(archive.namelist()) == ["coach.sqlite3", "manifest.json", "repertoire/white.pgn",
                                              "settings.json"]


# ------------------------------------------------------------ plan 058 AC-02


def _run_holding_in_use_lock(call):
    """Run `call` in a worker thread that holds `_in_use_lock`; fail, never hang, when it does not finish."""
    def run():
        with backup._in_use_lock:
            call()

    thread = threading.Thread(target=run, name="holds-in-use-lock", daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "the call waited on the lock its own thread holds"


def test_release_in_thread_holding_in_use_lock(data_dir, monkeypatch):
    data_dir.mkdir(parents=True)
    # A lock of this test's own, so a release that hangs leaves the module's lock free for the next tests.
    monkeypatch.setattr(backup, "_in_use_lock", threading.Lock())
    path = backup.start_download()
    assert path.is_file()

    _run_holding_in_use_lock(lambda: backup.release(path))

    assert not path.exists()
    path.write_bytes(b"a file left with the released name")
    later = backup.start_download()
    assert not path.exists(), "the next sweep still counts the released file as in use"
    backup.release(later)


# ------------------------------------------------------------ plan 058 AC-03


def _start(name, call, outcome):
    def run():
        try:
            outcome[name] = ("done", call())
        except Exception as error:  # reported by the assertions of the test
            outcome[name] = ("error", error)

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread


def test_reset_waits_for_data_lock_of_other_process(data, other_process_lock):
    snapshot = data / "backup-otherprocess.sqlite3"
    holder = other_process_lock(data, snapshot.name)
    assert snapshot.is_file()
    outcome = {}

    thread = _start("reset", backup.reset_all, outcome)
    thread.join(timeout=2)

    assert thread.is_alive(), f"the reset did not wait for the other process: {outcome}"
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] > 0
    assert (data / "settings.json").is_file()
    assert repertoire.path("white").is_file()
    assert snapshot.read_bytes() == b"the snapshot of another process"

    holder.release()
    thread.join(timeout=60)

    assert not thread.is_alive(), "the reset did not finish once the lock was let go"
    assert outcome["reset"][0] == "done", outcome
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
    assert not (data / "settings.json").exists()
    assert not repertoire.path("white").exists()


def test_backup_waits_for_data_lock_of_other_process(data, tmp_path, other_process_lock):
    holder = other_process_lock(data)
    target = tmp_path / "backup.zip"
    outcome = {}

    thread = _start("backup", lambda: backup.write_backup(target), outcome)
    thread.join(timeout=2)

    assert thread.is_alive(), f"the backup did not wait for the other process: {outcome}"
    assert not target.exists()
    assert list(data.glob("backup-*.sqlite3*")) == []
    # Data changed while the other process holds the lock: a backup that read nothing yet holds it.
    with contextlib.closing(db.connect()) as conn:
        conn.execute("INSERT INTO profiles (source, username) VALUES ('chesscom', 'written-while-held')")
        conn.commit()
    settings = Settings.load()
    settings.set("import.contact", "later@example.com")
    settings.save()

    holder.release()
    thread.join(timeout=60)

    assert not thread.is_alive(), "the backup did not finish once the lock was let go"
    assert outcome["backup"][0] == "done", outcome
    copy = _snapshot_db(target, tmp_path)
    with contextlib.closing(sqlite3.connect(copy)) as restored:
        assert restored.execute(
            "SELECT COUNT(*) FROM profiles WHERE username = 'written-while-held'").fetchone()[0] == 1
    with zipfile.ZipFile(target) as archive:
        assert json.loads(archive.read("settings.json"))["import.contact"] == "later@example.com"


# ------------------------------------------------------------ plan 058 AC-04


def test_reset_refused_busy_when_data_lock_held_too_long(data, other_process_lock):
    _add_black_repertoire(data)
    settings = Settings.load()
    settings.set("app.data_lock_seconds", 1)
    settings.save()
    other_process_lock(data)
    before = _state(data)
    started = time.monotonic()

    with pytest.raises(backup.ResetRefused) as refused:
        backup.reset_all()

    assert refused.value.reason == "busy"
    assert 0.9 <= time.monotonic() - started < 30
    assert _state(data) == before


# ------------------------------------------------------------ plan 073: the update check's files


def test_update_files_left_out_and_kept(data, tmp_path):
    """The update check's `update.json` and the `updates/` installer folder are neither backed up nor reset."""
    state = data / "update.json"
    state.write_text('{"latest": null}', encoding="utf-8")
    installer = data / "updates" / "ChessCoach-Setup-9.9.9.exe"
    installer.parent.mkdir()
    installer.write_bytes(b"MZ installer")
    target = tmp_path / "backup.zip"

    backup.write_backup(target)

    with zipfile.ZipFile(target) as archive:
        names = archive.namelist()
    assert not any(name.startswith("update") for name in names), names

    backup.reset_all()

    assert state.read_text(encoding="utf-8") == '{"latest": null}'
    assert installer.read_bytes() == b"MZ installer"


# ------------------------------------------------------------ plan 077: restore from a backup

# The settings that keep their local value on a restore (plan 077 AC-03).
LOCAL_KEYS = ("ai.api_key", "engine.path", "app.start_with_windows", "ui.port", "app.update_repo")
RESTORED_TABLES = ("profiles", "games", "moves", "mistakes", "notes", "drills")
FIXTURES = Path(__file__).resolve().parent / "fixtures"
MIGRATIONS = Path(chess_coach.__file__).resolve().parent / "migrations"
NEWEST = max(int(path.name.split("_", 1)[0]) for path in MIGRATIONS.glob("[0-9]*_*.sql"))


def _backup(tmp_path, name="backup.zip"):
    target = tmp_path / name
    backup.write_backup(target)
    return target


def _entries(zip_path):
    with zipfile.ZipFile(zip_path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _write_zip(target, entries):
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return target


def _changed_db(content, tmp_path, script):
    """The database bytes `content` after running the SQL `script` on them."""
    path = tmp_path / f"changed-{len(list(tmp_path.glob('changed-*.sqlite3')))}.sqlite3"
    path.write_bytes(content)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)
        conn.commit()
    return path.read_bytes()


def _db_rows(content, tmp_path):
    """{table: rows} of the database bytes `content`."""
    path = tmp_path / f"rows-{len(list(tmp_path.glob('rows-*.sqlite3')))}.sqlite3"
    path.write_bytes(content)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return {table: _rows(conn, table) for table in _all_tables(conn)}


def _manifest(schema_version):
    return json.dumps({"app": "chess-coach", "app_version": chess_coach.__version__,
                       "schema_version": schema_version, "created_at": "2026-12-01T12:00:00Z"})


def _restore_state(data):
    """Every row, the settings file and the repertoire files, as a refused restore must leave them."""
    with contextlib.closing(db.connect()) as conn:
        rows = {table: _rows(conn, table) for table in _all_tables(conn)}
    files = {}
    for name in ("settings.json", "repertoire/white.pgn", "repertoire/black.pgn"):
        path = data / name
        files[name] = "folder" if path.is_dir() else path.read_bytes() if path.is_file() else None
    return rows, files


def _change_local_data():
    with contextlib.closing(db.connect()) as conn:
        conn.execute("INSERT INTO profiles (source, username) VALUES ('chesscom', 'after-backup')")
        conn.execute("UPDATE notes SET text = 'written after the backup'")
        conn.commit()


# ------------------------------------------------------------ plan 077 AC-01


def test_restore_replaces_rows(data, tmp_path):
    zipped = _backup(tmp_path)
    expected = _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)
    for table in RESTORED_TABLES:
        assert expected[table], f"the backup has no {table} rows"
    _change_local_data()
    live = data / "coach.sqlite3"
    file_id = os.stat(live).st_ino
    early = db.connect()
    try:
        assert early.execute("SELECT COUNT(*) FROM profiles WHERE username = 'after-backup'").fetchone()[0] == 1

        left = backup.restore(zipped)

        assert not left and left.files == []
        # A connection opened before the restore reads the restored rows without an error.
        for table, rows in expected.items():
            if table not in ("ai_usage", "jobs"):
                assert _rows(early, table) == rows, table
    finally:
        early.close()
    with contextlib.closing(db.connect()) as conn:
        for table, rows in expected.items():
            if table not in ("ai_usage", "jobs"):
                assert _rows(conn, table) == rows, table
        assert conn.execute("SELECT COUNT(*) FROM profiles WHERE username = 'after-backup'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM notes WHERE text = 'written after the backup'").fetchone()[0] == 0
    assert live.is_file() and os.stat(live).st_ino == file_id
    with contextlib.closing(sqlite3.connect(live)) as plain:
        assert plain.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# ------------------------------------------------------------ plan 077 AC-02


def test_restore_keeps_local_spend_and_takes_finished_jobs(data, tmp_path):
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = _entries(_backup(tmp_path))
    entries["coach.sqlite3"] = _changed_db(entries["coach.sqlite3"], tmp_path, f"""
        INSERT INTO ai_usage (at, model, cost_usd) VALUES ('{now}', 'model-of-the-zip', 999.0);
        DELETE FROM jobs;
        INSERT INTO jobs (kind, state, message) VALUES
            ('sync', 'queued', 'zip'), ('analyze', 'running', 'zip'), ('lenses', 'done', 'zip'),
            ('drills', 'failed', 'zip'), ('explain', 'cancelled', 'zip');
    """)
    zipped = _write_zip(tmp_path / "jobs.zip", entries)
    zip_jobs = [row for row in _db_rows(entries["coach.sqlite3"], tmp_path)["jobs"]]
    with contextlib.closing(db.connect()) as conn:
        conn.execute("INSERT INTO jobs (kind, state, message) VALUES ('sync', 'done', 'local')")
        conn.commit()
        spend = _rows(conn, "ai_usage")
        state_column = [row[1] for row in conn.execute("PRAGMA table_info(jobs)")].index("state")
    assert spend, "the seed has no AI spend row"

    backup.restore(zipped)

    with contextlib.closing(db.connect()) as conn:
        assert _rows(conn, "ai_usage") == spend
        jobs = _rows(conn, "jobs")
    assert jobs == [row for row in zip_jobs if row[state_column] not in ("queued", "running")]
    assert sorted(row[state_column] for row in jobs) == ["cancelled", "done", "failed"]


# ------------------------------------------------------------ plan 077 AC-03


def test_restore_settings_keep_local_values(data, tmp_path):
    entries = _entries(_backup(tmp_path))
    zip_settings = json.loads(entries["settings.json"])
    assert "ai.api_key" not in zip_settings
    zip_settings.update({"import.contact": "zip@example.com", "ui.language": "pl", "engine.depth": 22,
                         "engine.path": "C:/zip/stockfish.exe", "ui.port": 9001, "app.start_with_windows": True,
                         "app.update_repo": "someone-else/their-fork", "future.key": {"kept": 1}})
    entries["settings.json"] = json.dumps(zip_settings).encode("utf-8")
    zipped = _write_zip(tmp_path / "settings.zip", entries)
    local = Settings.load()
    local.set("engine.path", "D:/local/stockfish.exe")
    local.set("ui.port", 8777)
    local.set("app.start_with_windows", False)
    local.set("app.update_repo", "local-owner/local-repo")
    local.save()
    local_values = {key: Settings.load().get(key) for key in LOCAL_KEYS}
    assert local_values["ai.api_key"] == API_KEY
    assert local_values["app.update_repo"] == "local-owner/local-repo"

    backup.restore(zipped)

    loaded = Settings.load()
    assert set(loaded.fields) - set(LOCAL_KEYS) <= set(zip_settings)
    for key in loaded.fields:
        if key in LOCAL_KEYS:
            assert loaded.get(key) == local_values[key], key
        else:
            assert loaded.get(key) == zip_settings[key], key
    stored = json.loads((data / "settings.json").read_text(encoding="utf-8"))
    assert stored["future.key"] == {"kept": 1}


# ------------------------------------------------------------ plan 077 AC-04


def test_restore_repertoire_files(data, tmp_path):
    entries = _entries(_backup(tmp_path))
    assert sorted(name for name in entries if name.startswith("repertoire/")) == ["repertoire/white.pgn"]
    _add_black_repertoire(data)
    repertoire.path("white").write_bytes(b"[Event \"changed after the backup\"]\n\n1. d4 *\n")

    backup.restore(_write_zip(tmp_path / "white.zip", entries))

    assert repertoire.path("white").read_bytes() == entries["repertoire/white.pgn"]
    assert not repertoire.path("black").exists()

    black = (FIXTURES / "repertoire_white.pgn").read_bytes()
    del entries["repertoire/white.pgn"]
    entries["repertoire/black.pgn"] = black

    backup.restore(_write_zip(tmp_path / "black.zip", entries))

    assert repertoire.path("black").read_bytes() == black
    assert not repertoire.path("white").exists()


# ------------------------------------------------------------ plan 077 AC-05


def test_restore_older_backup_is_migrated(data, tmp_path):
    older = NEWEST - 1
    folder = tmp_path / "older-migrations"
    folder.mkdir()
    for path in MIGRATIONS.glob("[0-9]*_*.sql"):
        if int(path.name.split("_", 1)[0]) <= older:
            shutil.copy(path, folder)
    old_db = tmp_path / "older.sqlite3"
    with contextlib.closing(db.connect(old_db, migrations_dir=folder)) as conn:
        conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'older-alice')")
        conn.commit()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == older
    zipped = _write_zip(tmp_path / "older.zip", {"manifest.json": _manifest(older),
                                                  "coach.sqlite3": old_db.read_bytes(), "settings.json": "{}"})

    backup.restore(zipped)

    with contextlib.closing(sqlite3.connect(data / "coach.sqlite3")) as plain:
        assert plain.execute("PRAGMA user_version").fetchone()[0] == NEWEST
        assert plain.execute("SELECT source, username FROM profiles").fetchall() == [("lichess", "older-alice")]
        assert plain.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0


@pytest.mark.parametrize("newer", ["manifest", "database"])
def test_restore_refuses_newer_backup(data, tmp_path, newer):
    _add_black_repertoire(data)
    entries = _entries(_backup(tmp_path))
    if newer == "manifest":
        entries["manifest.json"] = _manifest(NEWEST + 1)
    else:
        entries["coach.sqlite3"] = _changed_db(entries["coach.sqlite3"], tmp_path,
                                               f"PRAGMA user_version = {NEWEST + 1};")
    zipped = _write_zip(tmp_path / "newer.zip", entries)
    before = _restore_state(data)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert refused.value.reason == "newer"
    assert _restore_state(data) == before


# ------------------------------------------------------------ plan 077 AC-06


def _corrupt_pages(content):
    """The database bytes with every page after the first overwritten."""
    page_size = int.from_bytes(content[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    assert len(content) > page_size, "the database has one page only"
    return content[:page_size] + b"\xff" * (len(content) - page_size)


REFUSED_ZIPS = {
    "not a zip": ("not_backup", None),
    "no manifest": ("not_backup", lambda e: e.pop("manifest.json")),
    "no database": ("not_backup", lambda e: e.pop("coach.sqlite3")),
    "manifest not an object": ("not_backup", lambda e: e.update({"manifest.json": "[1, 2]"})),
    "manifest of another app": ("not_backup", lambda e: e.update({"manifest.json": json.dumps(
        {**json.loads(e["manifest.json"]), "app": "another-app"})})),
    "settings not an object": ("not_backup", lambda e: e.update({"settings.json": "[]"})),
    "database not sqlite": ("damaged", lambda e: e.update({"coach.sqlite3": b"not a database file " * 300})),
    "database not intact": ("damaged", lambda e: e.update({"coach.sqlite3": _corrupt_pages(e["coach.sqlite3"])})),
}


@pytest.mark.parametrize("case", sorted(REFUSED_ZIPS))
def test_restore_refuses_bad_zip(data, tmp_path, case):
    reason, change = REFUSED_ZIPS[case]
    _add_black_repertoire(data)
    entries = _entries(_backup(tmp_path))
    if change is None:
        zipped = tmp_path / "not-a-zip.zip"
        zipped.write_bytes(b"this file is not a zip archive")
    else:
        change(entries)
        zipped = _write_zip(tmp_path / "bad.zip", entries)
    before = _restore_state(data)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert refused.value.reason == reason
    assert _restore_state(data) == before


def test_restore_refuses_when_local_settings_unreadable(data, tmp_path):
    _add_black_repertoire(data)
    zipped = _backup(tmp_path)
    settings = data / "settings.json"
    settings.unlink()
    # A folder in place of the file: reading it fails, so `Settings.load` sets `_unread`.
    settings.mkdir()
    assert Settings.load()._unread is not None
    before = _restore_state(data)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert refused.value.reason == "settings"
    assert _restore_state(data) == before


# ------------------------------------------------------------ plan 077 AC-07


def test_restore_too_large_reads_no_entry(data, tmp_path, monkeypatch):
    _add_black_repertoire(data)
    settings = Settings.load()
    settings.set("app.restore_max_mb", 1)
    settings.save()
    entries = _entries(_backup(tmp_path))
    entries["coach.sqlite3"] = entries["coach.sqlite3"] + b"\0" * (1024 * 1024)
    zipped = _write_zip(tmp_path / "large.zip", entries)
    before = _restore_state(data)
    opened = []
    real_open = zipfile.ZipFile.open

    def recording_open(self, name, *args, **kwargs):
        opened.append(name if isinstance(name, str) else name.filename)
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", recording_open)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert refused.value.reason == "too_large"
    assert opened == []
    assert list(data.glob("restore-*")) == []
    assert _restore_state(data) == before


# ------------------------------------------------------------ plan 077 AC-08


@pytest.mark.parametrize("job_state", ["queued", "running"])
def test_restore_refused_with_job(data, tmp_path, job_state):
    _add_black_repertoire(data)
    zipped = _backup(tmp_path)
    _change_local_data()
    with contextlib.closing(db.connect()) as conn:
        conn.execute("INSERT INTO jobs (kind, state) VALUES ('sync', ?)", (job_state,))
        conn.commit()
    before = _restore_state(data)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert refused.value.reason == "jobs"
    assert _restore_state(data) == before


def test_restore_refused_while_database_locked(data, tmp_path):
    _add_black_repertoire(data)
    zipped = _backup(tmp_path)
    _change_local_data()
    before = _restore_state(data)
    locker = db.connect()
    try:
        # Another connection holds the write lock for longer than the restore's busy timeout.
        locker.execute("BEGIN IMMEDIATE")

        with pytest.raises(backup.RestoreRefused) as refused:
            backup.restore(zipped)
    finally:
        locker.rollback()
        locker.close()

    assert refused.value.reason == "jobs"
    assert _restore_state(data) == before


def test_restore_check_and_replace_one_transaction(data, tmp_path, monkeypatch):
    zipped = _backup(tmp_path)
    statements = []
    real_connect = db.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "connect", traced_connect)

    backup.restore(zipped)

    upper = [statement.strip().upper() for statement in statements]
    begin = upper.index("BEGIN IMMEDIATE")
    check = next(i for i, s in enumerate(upper) if i > begin and s.startswith("SELECT") and "JOBS" in s)
    deletes = [i for i, s in enumerate(upper) if i > begin and s.startswith("DELETE FROM")]
    inserts = [i for i, s in enumerate(upper) if i > begin and s.startswith("INSERT INTO")]
    assert deletes and inserts, "the restore replaced no rows"
    commit = next(i for i, s in enumerate(upper) if i > begin and s.startswith("COMMIT"))
    assert begin < check < min(deletes) and max(deletes + inserts) < commit
    between = upper[begin + 1:commit]
    assert not any(s.startswith(("BEGIN", "COMMIT", "ROLLBACK", "END")) for s in between)


# ------------------------------------------------------------ plan 077 AC-09


def test_restore_refused_busy_when_data_lock_held_too_long(data, tmp_path, other_process_lock):
    _add_black_repertoire(data)
    zipped = _backup(tmp_path)
    _change_local_data()
    settings = Settings.load()
    settings.set("app.data_lock_seconds", 1)
    settings.save()
    other_process_lock(data)
    before = _restore_state(data)
    started = time.monotonic()

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert refused.value.reason == "busy"
    assert 0.9 <= time.monotonic() - started < 30
    assert _restore_state(data) == before


def test_restore_waits_for_data_lock_of_other_process(data, tmp_path, other_process_lock):
    zipped = _backup(tmp_path)
    _change_local_data()
    holder = other_process_lock(data)
    outcome = {}

    thread = _start("restore", lambda: backup.restore(zipped), outcome)
    thread.join(timeout=2)

    assert thread.is_alive(), f"the restore did not wait for the other process: {outcome}"
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM profiles WHERE username = 'after-backup'").fetchone()[0] == 1

    holder.release()
    thread.join(timeout=60)

    assert not thread.is_alive(), "the restore did not finish once the lock was let go"
    assert outcome["restore"][0] == "done", outcome
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM profiles WHERE username = 'after-backup'").fetchone()[0] == 0


# ------------------------------------------------------------ plan 077 AC-10


def _all_files(folder):
    return {str(path.relative_to(folder)).replace("\\", "/") for path in folder.rglob("*") if path.is_file()}


def test_restore_leaves_no_temporary_file(data, tmp_path):
    zipped = _backup(tmp_path)
    entries = _entries(zipped)
    damaged = _write_zip(tmp_path / "damaged.zip", {**entries, "coach.sqlite3": b"not a database file " * 300})
    allowed = {"settings.json", "repertoire/white.pgn", "repertoire/black.pgn", backup.DATA_LOCK,
               "coach.sqlite3-wal", "coach.sqlite3-shm"}
    before = _all_files(data)

    backup.restore(zipped)
    with pytest.raises(backup.RestoreRefused):
        backup.restore(damaged)
    with contextlib.closing(db.connect()) as conn:
        conn.execute("INSERT INTO jobs (kind, state) VALUES ('sync', 'queued')")
        conn.commit()
    with pytest.raises(backup.RestoreRefused):
        backup.restore(zipped)

    after = _all_files(data)
    assert [name for name in after if name.startswith(("restore-", "upload-"))] == []
    assert after - before <= allowed, sorted(after - before - allowed)


def test_reset_sweeps_restore_and_upload_copies(data):
    copies = ["restore-a1b2.sqlite3", "restore-a1b2.sqlite3-wal", "restore-a1b2.sqlite3-shm", "upload-c3d4.zip"]
    for name in copies:
        (data / name).write_bytes(b"a copy left by a restore")
    claimed = backup.claim_upload()
    try:
        assert claimed.name.startswith("upload-") and claimed.suffix == ".zip"

        backup.reset_all()

        assert [name for name in copies if (data / name).exists()] == []
        assert claimed.exists(), "the reset removed the upload a restore is using"
    finally:
        backup.release(claimed)


# ------------------------------------------------------------ plan 077 AC-11


def test_backup_restored_after_reset_gives_same_data(data, tmp_path):
    _add_black_repertoire(data)
    zipped = _backup(tmp_path)
    with contextlib.closing(db.connect()) as conn:
        rows = {table: _rows(conn, table) for table in RESTORED_TABLES}
    files = {colour: repertoire.path(colour).read_bytes() for colour in repertoire.COLORS}
    public = Settings.load().as_dict(public=True)

    backup.reset_all()

    with contextlib.closing(db.connect()) as conn:
        assert all(_rows(conn, table) == [] for table in RESTORED_TABLES)
    after_reset = Settings.load().as_dict(public=True)

    left = backup.restore(zipped)

    assert not left
    with contextlib.closing(db.connect()) as conn:
        assert {table: _rows(conn, table) for table in RESTORED_TABLES} == rows
    assert {colour: repertoire.path(colour).read_bytes() for colour in repertoire.COLORS} == files
    restored = Settings.load().as_dict(public=True)
    # The settings that belong to this computer keep the local value of the reset folder (AC-03).
    for key in public:
        expected = after_reset[key] if key in LOCAL_KEYS else public[key]
        assert restored[key] == expected, key


# ------------------------------------------------------------ plan 077 AC-18


def test_restore_reports_files_it_could_not_write(data, tmp_path, monkeypatch):
    zipped = _backup(tmp_path)
    expected = _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)
    _change_local_data()
    real_replace = os.replace

    def replace(source, target, *args, **kwargs):
        if Path(target).name in ("settings.json", "white.pgn"):
            raise PermissionError(13, "The file is in use", str(target))
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    left = backup.restore(zipped)

    monkeypatch.setattr(os, "replace", real_replace)
    assert left and sorted(left.files) == ["repertoire/white.pgn", "settings.json"]
    with contextlib.closing(db.connect()) as conn:
        for table in RESTORED_TABLES:
            assert _rows(conn, table) == expected[table], table


# ------------------------------------------------------------ plan 077 AC-20


def test_restore_keeps_values_saved_while_it_waits_for_the_data_lock(data, tmp_path, other_process_lock):
    zipped = _backup(tmp_path)
    new_key = "sk-ant-test-SavedWhileWaiting0123"
    holder = other_process_lock(data)
    outcome = {}

    thread = _start("restore", lambda: backup.restore(zipped), outcome)
    thread.join(timeout=2)
    assert thread.is_alive(), f"the restore did not wait for the data lock: {outcome}"
    # Saved after the restore started, before it took the data lock.
    settings = Settings.load()
    settings.set("ai.api_key", new_key)
    settings.set("engine.path", "E:/saved/while/waiting/stockfish.exe")
    settings.set("app.update_repo", "waiting-owner/waiting-repo")
    settings.save()
    holder.release()
    thread.join(timeout=60)

    assert not thread.is_alive(), "the restore did not finish once the lock was let go"
    assert outcome["restore"][0] == "done", outcome
    loaded = Settings.load()
    assert loaded.get("ai.api_key") == new_key
    assert loaded.get("engine.path") == "E:/saved/while/waiting/stockfish.exe"
    assert loaded.get("app.update_repo") == "waiting-owner/waiting-repo"


def test_restore_keeps_values_saved_while_the_rows_are_copied(data, tmp_path, monkeypatch):
    zipped = _backup(tmp_path)
    expected = _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)
    new_key = "sk-ant-test-SavedWhileCopying0123"
    real_replace_rows = backup._replace_rows
    copied = []

    def replace_rows_while_saving(temp):
        # Saved by a settings writer (which does not take the data lock) while the rows are being copied.
        settings = Settings.load()
        settings.set("ai.api_key", new_key)
        settings.set("engine.path", "F:/saved/while/copying/stockfish.exe")
        settings.set("app.update_repo", "copying-owner/copying-repo")
        settings.save()
        real_replace_rows(temp)
        copied.append(temp)

    monkeypatch.setattr(backup, "_replace_rows", replace_rows_while_saving)

    left = backup.restore(zipped)

    assert copied, "the restore never copied the rows"
    assert not left
    loaded = Settings.load()
    assert loaded.get("ai.api_key") == new_key
    assert loaded.get("engine.path") == "F:/saved/while/copying/stockfish.exe"
    assert loaded.get("app.update_repo") == "copying-owner/copying-repo"
    with contextlib.closing(db.connect()) as conn:
        for table in RESTORED_TABLES:
            assert _rows(conn, table) == expected[table], table


@pytest.mark.parametrize("second_read", ["unreadable", "unparseable", "gone"])
def test_restore_keeps_values_read_under_the_lock_when_settings_fail_after_the_rows(data, tmp_path, monkeypatch,
                                                                                     second_read):
    entries = _entries(_backup(tmp_path))
    zip_settings = json.loads(entries["settings.json"])
    zip_settings.update({"ui.language": "pl", "engine.path": "C:/zip/stockfish.exe",
                         "app.update_repo": "someone-else/their-fork"})
    entries["settings.json"] = json.dumps(zip_settings).encode("utf-8")
    zipped = _write_zip(tmp_path / "second-read.zip", entries)
    local = Settings.load()
    local.set("engine.path", "D:/local/stockfish.exe")
    local.set("app.update_repo", "local-owner/local-repo")
    local.save()
    settings_file = data / "settings.json"
    real_replace_rows = backup._replace_rows
    real_read_text = Path.read_text
    unreadable = []
    copied = []

    def read_text(self, *args, **kwargs):
        if unreadable and self == settings_file:
            unreadable.pop()
            raise PermissionError(13, "The file is in use", str(self))
        return real_read_text(self, *args, **kwargs)

    def replace_rows_then_spoil_settings(temp):
        real_replace_rows(temp)
        copied.append(temp)
        # The settings file goes wrong between the rows' commit and the second read.
        if second_read == "unreadable":
            unreadable.append(True)
        elif second_read == "unparseable":
            settings_file.write_bytes(b"{ not json")
        else:
            settings_file.unlink()

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(backup, "_replace_rows", replace_rows_then_spoil_settings)

    left = backup.restore(zipped)

    assert copied, "the restore never copied the rows"
    assert not unreadable, "the restore never read the settings again after the rows"
    assert not left
    loaded = Settings.load()
    assert loaded._unread is None
    assert loaded.get("ai.api_key") == API_KEY
    assert loaded.get("engine.path") == "D:/local/stockfish.exe"
    assert loaded.get("app.update_repo") == "local-owner/local-repo"
    assert loaded.get("ui.language") == "pl"


# ------------------------------------------------------------ plan 077 AC-21


def _failing_restore_unlink(monkeypatch):
    """Removing a restore's temporary database file fails, as when an antivirus holds it."""
    real_unlink = Path.unlink
    failed = []

    def unlink(self, *args, **kwargs):
        if self.name.startswith("restore-"):
            failed.append(self.name)
            raise PermissionError(13, "The file is in use", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    return failed


def test_restore_returns_when_its_temporary_files_cannot_be_removed(data, tmp_path, monkeypatch):
    zipped = _backup(tmp_path)
    expected = _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)
    _change_local_data()
    failed = _failing_restore_unlink(monkeypatch)

    left = backup.restore(zipped)

    assert failed, "the restore never tried to remove its temporary database"
    assert not left and left.files == []
    with contextlib.closing(db.connect()) as conn:
        for table in RESTORED_TABLES:
            assert _rows(conn, table) == expected[table], table


@pytest.mark.parametrize("refusal", ["jobs", "damaged"])
def test_restore_refusal_is_not_replaced_by_a_cleanup_error(data, tmp_path, monkeypatch, refusal):
    zipped = _backup(tmp_path)
    if refusal == "jobs":
        with contextlib.closing(db.connect()) as conn:
            conn.execute("INSERT INTO jobs (kind, state) VALUES ('sync', 'queued')")
            conn.commit()
    else:
        zipped = _write_zip(tmp_path / "damaged.zip",
                            {**_entries(zipped), "coach.sqlite3": b"not a database file " * 300})
    before = _restore_state(data)
    failed = _failing_restore_unlink(monkeypatch)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.restore(zipped)

    assert failed, "the restore never tried to remove its temporary database"
    assert refused.value.reason == refusal
    assert _restore_state(data) == before


# ------------------------------------------------------------ plan 081: the update source of a backup

DEFAULT_REPO = "etobod/chess-coach"
LOCAL_REPO = "local-owner/local-repo"
ZIP_REPO = "someone/their-fork"
MISSING = object()


@pytest.fixture
def no_waiting_upload(monkeypatch):
    """No uploaded copy waits for a choice before the test, and none is left waiting after it."""
    monkeypatch.setattr(backup, "_waiting", None)


def _set_local_repo(value):
    settings = Settings.load()
    settings.set("app.update_repo", value)
    settings.save()


def _zip_with_repo(tmp_path, value, name="repo.zip"):
    """A backup of the data folder whose settings give `value` as the update source (`MISSING`: no entry)."""
    entries = _entries(_backup(tmp_path, f"plain-{name}"))
    zip_settings = json.loads(entries["settings.json"])
    zip_settings.pop("app.update_repo", None)
    if value is not MISSING:
        zip_settings["app.update_repo"] = value
    entries["settings.json"] = json.dumps(zip_settings).encode("utf-8")
    return _write_zip(tmp_path / name, entries)


def _whole_state(data):
    return _restore_state(data), _digests(data)


# ------------------------------------------------------------ plan 081 AC-01


@pytest.mark.parametrize("local, zipped, expected", [
    (LOCAL_REPO, ZIP_REPO, (LOCAL_REPO, ZIP_REPO)),
    (DEFAULT_REPO, ZIP_REPO, (DEFAULT_REPO, ZIP_REPO)),
    (LOCAL_REPO, MISSING, (LOCAL_REPO, DEFAULT_REPO)),
    (LOCAL_REPO, "not a repository!", (LOCAL_REPO, DEFAULT_REPO)),
    (LOCAL_REPO, LOCAL_REPO, None),
    (DEFAULT_REPO, MISSING, None),
    (DEFAULT_REPO, "not a repository!", None),
], ids=["other", "other-from-default", "missing", "refused", "equal", "missing-default", "refused-default"])
def test_update_sources(data, tmp_path, local, zipped, expected):
    _add_black_repertoire(data)
    zip_path = _zip_with_repo(tmp_path, zipped)
    _set_local_repo(local)
    before = _whole_state(data)

    assert backup.update_sources(zip_path) == expected

    assert _whole_state(data) == before


@pytest.mark.parametrize("case", ["not a zip", "no manifest", "no database", "manifest not an object",
                                  "manifest of another app", "settings not an object", "newer", "too_large"])
def test_update_sources_refuses_as_restore_does(data, tmp_path, case):
    _add_black_repertoire(data)
    _set_local_repo(LOCAL_REPO)
    entries = _entries(_zip_with_repo(tmp_path, ZIP_REPO))
    if case == "not a zip":
        zipped = tmp_path / "not-a-zip.zip"
        zipped.write_bytes(b"this file is not a zip archive")
    else:
        if case == "newer":
            entries["manifest.json"] = _manifest(NEWEST + 1)
        elif case == "too_large":
            settings = Settings.load()
            settings.set("app.restore_max_mb", 1)
            settings.save()
            entries["coach.sqlite3"] = entries["coach.sqlite3"] + b"\0" * (1024 * 1024)
        else:
            REFUSED_ZIPS[case][1](entries)
        zipped = _write_zip(tmp_path / "refused.zip", entries)
    before = _whole_state(data)

    with pytest.raises(backup.RestoreRefused) as by_restore:
        backup.restore(zipped)
    with pytest.raises(backup.RestoreRefused) as by_sources:
        backup.update_sources(zipped)

    expected = {"newer": "newer", "too_large": "too_large"}.get(case, "not_backup")
    assert by_restore.value.reason == expected
    assert by_sources.value.reason == expected
    assert _whole_state(data) == before


def test_update_sources_refuses_when_local_settings_unreadable(data, tmp_path):
    _add_black_repertoire(data)
    zipped = _zip_with_repo(tmp_path, ZIP_REPO)
    settings = data / "settings.json"
    settings.unlink()
    settings.mkdir()
    assert Settings.load()._unread is not None
    before = _whole_state(data)

    with pytest.raises(backup.RestoreRefused) as refused:
        backup.update_sources(zipped)

    assert refused.value.reason == "settings"
    assert _whole_state(data) == before


# ------------------------------------------------------------ plan 081 AC-02


@pytest.mark.parametrize("zipped, taken", [(ZIP_REPO, ZIP_REPO), (MISSING, DEFAULT_REPO),
                                           ("not a repository!", DEFAULT_REPO)],
                         ids=["other", "missing", "refused"])
@pytest.mark.parametrize("call", ["default", "false", "true"])
def test_restore_takes_update_repo_only_when_asked(data, tmp_path, zipped, taken, call):
    entries = _entries(_zip_with_repo(tmp_path, zipped))
    zip_settings = json.loads(entries["settings.json"])
    zip_settings.update({"engine.path": "C:/zip/stockfish.exe", "ui.port": 9001, "app.start_with_windows": True})
    entries["settings.json"] = json.dumps(zip_settings).encode("utf-8")
    zip_path = _write_zip(tmp_path / "with-locals.zip", entries)
    local = Settings.load()
    local.set("engine.path", "D:/local/stockfish.exe")
    local.set("ui.port", 8777)
    local.set("app.start_with_windows", False)
    local.set("app.update_repo", LOCAL_REPO)
    local.save()
    local_values = {key: Settings.load().get(key) for key in LOCAL_KEYS}
    assert local_values["ai.api_key"] == API_KEY

    if call == "default":
        backup.restore(zip_path)
    else:
        backup.restore(zip_path, take_update_repo=(call == "true"))

    loaded = Settings.load()
    assert loaded.get("app.update_repo") == (taken if call == "true" else LOCAL_REPO)
    for key in ("ai.api_key", "engine.path", "app.start_with_windows", "ui.port"):
        assert loaded.get(key) == local_values[key], key


# ------------------------------------------------------------ plan 081 AC-08


def _uploads(data):
    return sorted(path.name for path in data.glob("upload-*.zip"))


def test_waiting_upload_is_one_copy(data, no_waiting_upload):
    first = backup.claim_upload()
    second = backup.claim_upload()
    # Overlapping first steps: both copies claimed before either is kept.
    backup.keep_upload(first)
    backup.keep_upload(second)

    assert _uploads(data) == [second.name]

    third = backup.claim_upload()
    backup.keep_upload(third)

    assert _uploads(data) == [third.name]
    assert backup.take_upload(second.name) is None
    taken = backup.take_upload(third.name)
    assert taken == data / third.name
    backup.release(taken)
    assert _uploads(data) == []


def test_claim_upload_deletes_copies_left_by_a_stopped_process(data, no_waiting_upload):
    (data / "upload-left0behind.zip").write_bytes(b"a copy left by a stopped process")

    claimed = backup.claim_upload()
    try:
        assert _uploads(data) == [claimed.name]
    finally:
        backup.release(claimed)


def test_reset_deletes_the_waiting_upload(data, no_waiting_upload):
    claimed = backup.claim_upload()
    backup.keep_upload(claimed)

    backup.reset_all()

    assert _uploads(data) == []
    assert backup.take_upload(claimed.name) is None


# ------------------------------------------------------------ plan 081 AC-07


def test_take_upload_only_the_waiting_name(data, no_waiting_upload):
    claimed = backup.claim_upload()
    backup.keep_upload(claimed)
    outside = data / "settings.json"
    before = _digests(data)

    for name in ("upload-unknown.zip", "../settings.json", f"{claimed.name}/../../a.zip", "", claimed.stem):
        assert backup.take_upload(name) is None, name

    assert _digests(data) == before and outside.is_file()
    taken = backup.take_upload(claimed.name)
    assert taken == data / claimed.name
    backup.release(taken)
    assert backup.take_upload(claimed.name) is None


def test_take_upload_when_the_copy_is_gone(data, no_waiting_upload):
    claimed = backup.claim_upload()
    backup.keep_upload(claimed)
    claimed.unlink()

    assert backup.take_upload(claimed.name) is None
    assert backup.take_upload(claimed.name) is None


# ------------------------------------------------------------ plan 087: drill ideas


def _add_drill_idea(text):
    with contextlib.closing(db.connect()) as conn:
        drill_id = conn.execute("SELECT id FROM drills ORDER BY id LIMIT 1").fetchone()[0]
        conn.execute(
            "INSERT INTO drill_ideas (drill_id, input_hash, language, model, prompt_version, status, text, created_at)"
            " VALUES (?, ?, 'en', 'claude-haiku-5-5', 1, 'ok', ?, '2026-12-14 10:00:00')",
            (drill_id, f"hash-{text}", text))
        conn.commit()


def _drill_ideas():
    with contextlib.closing(db.connect()) as conn:
        return [row[0] for row in conn.execute("SELECT text FROM drill_ideas ORDER BY id")]


def test_drill_ideas_backup_restore_reset(data, tmp_path):
    """Plan 087 (TEST-PLAN b, new table): a drill's idea is in the backup, comes back with a restore and goes
    with a reset."""
    _add_drill_idea("in the backup")
    zipped = _backup(tmp_path)
    assert _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)["drill_ideas"]

    _add_drill_idea("written after the backup")
    backup.restore(zipped)
    assert _drill_ideas() == ["in the backup"]

    backup.reset_all()
    assert _drill_ideas() == []


# ------------------------------------------------------------ plan 093: failed drill ideas


def _set_idea_failure(model):
    with contextlib.closing(db.connect()) as conn:
        drill_id = conn.execute("SELECT id FROM drills ORDER BY id LIMIT 1").fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO drill_idea_failures (drill_id, prompt_version, model) VALUES (?, 1, ?)",
                     (drill_id, model))
        conn.commit()


def _idea_failures():
    with contextlib.closing(db.connect()) as conn:
        return [row[0] for row in conn.execute("SELECT model FROM drill_idea_failures ORDER BY drill_id")]


def test_drill_idea_failures_backup_restore_reset(data, tmp_path):
    """Plan 093 (TEST-PLAN b, new table): a drill's failed idea call is in the backup, comes back with a restore
    and goes with a reset."""
    _set_idea_failure("claude-haiku-5-5")
    zipped = _backup(tmp_path)
    assert _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)["drill_idea_failures"]

    _set_idea_failure("written-after-the-backup")
    backup.restore(zipped)
    assert _idea_failures() == ["claude-haiku-5-5"]

    backup.reset_all()
    assert _idea_failures() == []


def _set_shared_text(text):
    """Record the first mistake as sharing a new explanation with `text`, replacing any earlier record."""
    with contextlib.closing(db.connect()) as conn:
        mistake_id, game_id, ply = conn.execute("SELECT id, game_id, ply FROM mistakes ORDER BY id LIMIT 1").fetchone()
        explanation_id = conn.execute(
            "INSERT INTO explanations (input_hash, game_id, ply, category, language, model, prompt_version, status,"
            " text) VALUES (?, ?, ?, 'hasty_move', 'en', 'claude-haiku-5-5', 1, 'ok', ?)",
            (f"shared-{text}", game_id, ply, text)).lastrowid
        conn.execute("INSERT OR REPLACE INTO mistake_shared_texts (mistake_id, explanation_id) VALUES (?, ?)",
                     (mistake_id, explanation_id))
        conn.commit()


def _shared_texts():
    with contextlib.closing(db.connect()) as conn:
        return [row[0] for row in conn.execute(
            "SELECT e.text FROM mistake_shared_texts s JOIN explanations e ON e.id = s.explanation_id"
            " ORDER BY s.mistake_id")]


def test_mistake_shared_texts_backup_restore_reset(data, tmp_path):
    """Plan 093 (TEST-PLAN b, new table): a mistake's record of a shared explanation is in the backup, comes back
    with a restore and goes with a reset."""
    _set_shared_text("in the backup")
    zipped = _backup(tmp_path)
    assert _db_rows(_entries(zipped)["coach.sqlite3"], tmp_path)["mistake_shared_texts"]

    _set_shared_text("written after the backup")
    backup.restore(zipped)
    assert _shared_texts() == ["in the backup"]

    backup.reset_all()
    assert _shared_texts() == []


# ------------------------------------------------------------ plan 099: the reset's table order with graphlib


def test_tables_children_first_real_schema(data):
    """Plan 099 AC-12: on the app's own schema every user table comes after each table that refers to it by a
    foreign key, and the order holds every user table once."""
    conn = db.connect()
    try:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
        refers = {name: {row[2] for row in conn.execute(f'PRAGMA foreign_key_list("{name}")')} - {name}
                  for name in names}
        ordered = backup._tables_children_first(conn)
    finally:
        conn.close()
    assert sorted(ordered) == sorted(names)
    position = {name: index for index, name in enumerate(ordered)}
    for child, parents in refers.items():
        for parent in parents & names:
            assert position[child] < position[parent], (child, parent, ordered)


def test_tables_children_first_cycle_raises():
    """Plan 099 AC-12: two tables that refer to each other raise `graphlib.CycleError`."""
    import graphlib

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, b_id INTEGER REFERENCES b (id))")
        conn.execute("CREATE TABLE b (id INTEGER PRIMARY KEY, a_id INTEGER REFERENCES a (id))")
        with pytest.raises(graphlib.CycleError):
            backup._tables_children_first(conn)
    finally:
        conn.close()
