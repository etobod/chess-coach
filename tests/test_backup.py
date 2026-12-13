"""Plan 054 M2, M3: the backup zip and the reset of all local data (AC-01 to AC-05, AC-22, AC-26, AC-28, AC-31).
Plan 058: a failed backup keeps the target, a lock-free release, one data lock across processes (AC-01 to AC-04)."""

import contextlib
import datetime as dt
import hashlib
import json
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
