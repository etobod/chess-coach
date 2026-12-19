import datetime as dt
import zipfile
from pathlib import Path

from typer.testing import CliRunner

import chess_coach
from chess_coach import db, exports
from chess_coach.cli import app
from chess_coach.settings import Settings

runner = CliRunner()


def _stored(key):
    """The value as the settings store reads it back from the data folder."""
    return Settings.load().as_dict()[key]


def test_set_then_get(data_dir):
    set_result = runner.invoke(app, ["settings", "set", "thresholds.blunder_pp", "25"])

    assert set_result.exit_code == 0, set_result.output

    get_result = runner.invoke(app, ["settings", "get", "thresholds.blunder_pp"])

    assert get_result.exit_code == 0, get_result.output
    assert get_result.stdout.strip() == "25"


def test_invalid_value_exit_code(data_dir):
    # A saved non-default value, so "unchanged" cannot be confused with "reset".
    settings = Settings.load()
    settings.set("thresholds.blunder_pp", 25)
    settings.save()

    result = runner.invoke(app, ["settings", "set", "thresholds.blunder_pp", "abc"])

    assert result.exit_code == 1, result.output
    assert _stored("thresholds.blunder_pp") == 25


def test_multichoice_from_text(data_dir):
    set_result = runner.invoke(
        app, ["settings", "set", "import.time_classes", "rapid,blitz"]
    )

    assert set_result.exit_code == 0, set_result.output

    get_result = runner.invoke(app, ["settings", "get", "import.time_classes"])

    assert get_result.exit_code == 0, get_result.output
    assert get_result.stdout.strip() == "rapid,blitz"


def test_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == chess_coach.__version__
    assert result.stdout.strip() == "0.1.3"


# ------------------------------------------- plan 050 M4: start at login (AC-10, AC-11)


def _record_autostart(monkeypatch, error=None):
    from chess_coach.launcher import autostart

    calls = []

    def fake_apply(enabled, **kwargs):
        calls.append(enabled)
        if error is not None:
            raise error

    monkeypatch.setattr(autostart, "apply", fake_apply)
    return calls


def test_set_start_at_login_applies(data_dir, monkeypatch):
    calls = _record_autostart(monkeypatch)

    on = runner.invoke(app, ["settings", "set", "app.start_with_windows", "true"])

    assert on.exit_code == 0, on.output
    assert calls == [True]
    assert _stored("app.start_with_windows") is True

    off = runner.invoke(app, ["settings", "set", "app.start_with_windows", "false"])

    assert off.exit_code == 0, off.output
    assert calls == [True, False]
    assert _stored("app.start_with_windows") is False


def test_set_start_at_login_error(data_dir, monkeypatch):
    calls = _record_autostart(monkeypatch, OSError("registry locked 3391"))

    result = runner.invoke(app, ["settings", "set", "app.start_with_windows", "true"])

    assert result.exit_code == 1
    assert calls == [True]
    assert "registry locked 3391" in result.output
    assert _stored("app.start_with_windows") is False


# ------------------------------------------- plan 054 M4: backup and export commands (AC-19, AC-20)
FIXTURES = Path(__file__).parent / "fixtures"


def _account(source, username, pgn_file):
    """One account with one analysed game read from `pgn_file`; returns the profile id."""
    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES (?, ?)",
                                  (source, username)).lastrowid
        conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, pgn,"
            " analyzed_at, analysis_engine_key) VALUES (?, ?, '2026-12-01T12:00:00Z', 'white', 'loss', 'rapid',"
            " ?, '2026-12-02T00:00:00Z', 'e')",
            (profile_id, f"{username}-1", (FIXTURES / pgn_file).read_text(encoding="utf-8")))
        conn.commit()
        return profile_id
    finally:
        conn.close()


def _render(kind, profile_id):
    conn = db.connect()
    try:
        return exports.KINDS[kind].render(conn, profile_id, Settings.load())
    finally:
        conn.close()


def test_backup_command(data_dir, tmp_path, monkeypatch):
    _account("lichess", "alice", "blunder_game.pgn")
    target = tmp_path / "out" / "my-backup.zip"
    target.parent.mkdir()

    result = runner.invoke(app, ["backup", "--out", str(target)])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == str(target)
    with zipfile.ZipFile(target) as archive:
        assert sorted(archive.namelist()) == ["coach.sqlite3", "manifest.json", "settings.json"]

    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)

    default = runner.invoke(app, ["backup"])

    assert default.exit_code == 0, default.output
    name = f"chess-coach-backup-{dt.date.today().isoformat()}.zip"
    assert [path.name for path in here.iterdir()] == [name]
    assert zipfile.is_zipfile(here / name)


def test_export_command(data_dir, tmp_path, monkeypatch):
    alice = _account("lichess", "alice", "blunder_game.pgn")
    bob = _account("chesscom", "bob", "daily.pgn")
    settings = Settings.load()
    settings.set("profiles.current", "lichess:alice")
    settings.save()
    target = tmp_path / "alice.pgn"

    result = runner.invoke(app, ["export", "pgn", "--out", str(target)])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == str(target)
    assert target.read_bytes() == _render("pgn", alice).encode("utf-8")

    other = tmp_path / "bob.pgn"
    picked = runner.invoke(app, ["export", "pgn", "--out", str(other), "--profile", "chesscom:bob"])

    assert picked.exit_code == 0, picked.output
    assert other.read_bytes() == _render("pgn", bob).encode("utf-8")
    assert other.read_bytes() != target.read_bytes()

    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)

    default = runner.invoke(app, ["export", "csv"])

    assert default.exit_code == 0, default.output
    name = f"chess-coach-csv-lichess-alice-{dt.date.today().isoformat()}.csv"
    assert [path.name for path in here.iterdir()] == [name]
    assert (here / name).read_bytes() == _render("csv", alice).encode("utf-8")
    assert (here / name).read_bytes().startswith(b"\xef\xbb\xbf")


def test_export_command_errors(data_dir, tmp_path):
    target = tmp_path / "out.txt"

    none = runner.invoke(app, ["export", "anki", "--out", str(target)])

    assert none.exit_code == 1
    assert none.output.strip().startswith("error:")
    assert not target.exists()

    _account("lichess", "alice", "blunder_game.pgn")
    unknown_kind = runner.invoke(app, ["export", "docx", "--out", str(target)])

    assert unknown_kind.exit_code == 2
    assert not target.exists()

    unknown_profile = runner.invoke(app, ["export", "anki", "--out", str(target), "--profile", "lichess:nobody"])

    assert unknown_profile.exit_code == 1
    assert unknown_profile.output.strip().startswith("error:")
    assert not target.exists()


# ------------------------------------------- plan 058 M3: the data lock held by another process (AC-04)


def test_backup_command_busy(data_dir, tmp_path, other_process_lock):
    _account("lichess", "alice", "blunder_game.pgn")
    settings = Settings.load()
    settings.set("app.data_lock_seconds", 1)
    settings.save()
    other_process_lock(data_dir)
    target = tmp_path / "busy.zip"

    result = runner.invoke(app, ["backup", "--out", str(target)])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert [line for line in result.output.splitlines() if line.startswith("error: ")], result.output
    assert not target.exists()


# ------------------------------------------------------------ plan 073 M8: coach doctor (AC-16)

DOCTOR_CHECKS = ("version", "python", "data", "settings", "database", "engine")


class _FakeEngine:
    def __init__(self):
        self.closed = False

    def quit(self):
        self.closed = True


def _doctor_engine(monkeypatch, found, answers=True):
    """`find_engine` returns `found`; the engine answers `uci` when `answers`, else times out."""
    import chess.engine

    from chess_coach import cli

    started = []

    def popen_uci(command, timeout=None, **kwargs):
        started.append((command, timeout))
        if not answers:
            raise TimeoutError("no answer")
        return _FakeEngine()

    monkeypatch.setattr(cli, "find_engine", lambda settings: found)
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", popen_uci)
    return started


def _doctor_lines(output, language="en"):
    """{check: line} for every check label found in the output."""
    from chess_coach import i18n

    t = i18n.translator(language)
    lines = output.splitlines()
    found = {}
    for check in DOCTOR_CHECKS:
        label = t(f"doctor.check.{check}")
        matching = [line for line in lines if label in line]
        assert len(matching) == 1, (check, output)
        found[check] = matching[0]
    return found, t


def _passed(line, t):
    marks = (t("doctor.ok").strip(), t("doctor.failed").strip())
    assert marks[0] != marks[1]
    assert (marks[0] in line) != (marks[1] in line), line
    return marks[0] in line


def test_doctor_all_pass(data_dir, tmp_path, monkeypatch):
    engine = tmp_path / "stockfish.exe"
    engine.write_bytes(b"")
    started = _doctor_engine(monkeypatch, engine)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    lines, t = _doctor_lines(result.output)
    assert all(_passed(line, t) for line in lines.values()), result.output
    assert chess_coach.__version__ in lines["version"]
    import platform

    assert platform.python_version() in lines["python"]
    assert str(data_dir) in lines["data"]
    assert started == [(str(engine), 10.0)]


def test_doctor_without_stockfish(data_dir, monkeypatch):
    started = _doctor_engine(monkeypatch, None)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    lines, t = _doctor_lines(result.output)
    assert not _passed(lines["engine"], t)
    assert "coach setup" in lines["engine"]
    assert all(_passed(lines[check], t) for check in DOCTOR_CHECKS if check != "engine")
    assert started == []


def test_doctor_engine_time_limit(data_dir, tmp_path, monkeypatch):
    engine = tmp_path / "stockfish.exe"
    engine.write_bytes(b"")
    settings = Settings.load()
    settings.set("app.doctor_engine_seconds", 3)
    settings.save()
    started = _doctor_engine(monkeypatch, engine, answers=False)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    lines, t = _doctor_lines(result.output)
    assert not _passed(lines["engine"], t)
    assert started == [(str(engine), 3.0)]


def test_doctor_unreadable_settings(data_dir, tmp_path, monkeypatch):
    from chess_coach.settings import SettingsError

    engine = tmp_path / "stockfish.exe"
    engine.write_bytes(b"")
    _doctor_engine(monkeypatch, engine)

    def broken(*args, **kwargs):
        raise SettingsError("unreadable")

    monkeypatch.setattr(Settings, "load", classmethod(broken))

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    lines, t = _doctor_lines(result.output)
    assert not _passed(lines["settings"], t)
    assert _passed(lines["database"], t) and _passed(lines["data"], t)


def test_doctor_polish(data_dir, tmp_path, monkeypatch):
    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()
    _doctor_engine(monkeypatch, None)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    lines, t = _doctor_lines(result.output, "pl")
    from chess_coach import i18n

    english = i18n.translator("en")
    for check in DOCTOR_CHECKS:
        assert t(f"doctor.check.{check}") != english(f"doctor.check.{check}"), check
        assert english(f"doctor.check.{check}") not in result.output, check
    assert "coach setup" in lines["engine"]


# ------------------------------------------------------------ plan 077 M3: coach restore (AC-17, AC-18)


def _profiles():
    conn = db.connect()
    try:
        return sorted(tuple(row) for row in conn.execute("SELECT source, username FROM profiles"))
    finally:
        conn.close()


def _restore_backup(tmp_path):
    """A backup zip holding the account lichess:alice; the data folder then gains chesscom:bob."""
    from chess_coach import backup

    _account("lichess", "alice", "blunder_game.pgn")
    target = tmp_path / "out" / "my-backup.zip"
    target.parent.mkdir()
    backup.write_backup(target)
    _account("chesscom", "bob", "daily.pgn")
    assert _profiles() == [("chesscom", "bob"), ("lichess", "alice")]
    return target


def test_restore_command(data_dir, tmp_path):
    target = _restore_backup(tmp_path)

    result = runner.invoke(app, ["restore", str(target), "--yes"])

    assert result.exit_code == 0, result.output
    assert [line for line in result.stdout.splitlines() if str(target) in line], result.output
    assert _profiles() == [("lichess", "alice")]


def test_restore_command_asks_first(data_dir, tmp_path):
    target = _restore_backup(tmp_path)

    for answer in ("n\n", "\n", "maybe\nn\n"):
        result = runner.invoke(app, ["restore", str(target)], input=answer)

        assert result.exit_code == 1, (answer, result.output)
        assert _profiles() == [("chesscom", "bob"), ("lichess", "alice")], answer

    confirmed = runner.invoke(app, ["restore", str(target)], input="y\n")

    assert confirmed.exit_code == 0, confirmed.output
    assert _profiles() == [("lichess", "alice")]


def test_restore_command_errors(data_dir, tmp_path):
    _account("lichess", "alice", "blunder_game.pgn")
    not_backup = tmp_path / "notes.zip"
    not_backup.write_bytes(b"this file is not a zip archive")

    refused = runner.invoke(app, ["restore", str(not_backup), "--yes"])

    assert refused.exit_code == 1, refused.output
    assert [line for line in refused.output.splitlines() if line.startswith("error: ")], refused.output

    missing = runner.invoke(app, ["restore", str(tmp_path / "missing.zip"), "--yes"])

    assert missing.exit_code == 1, missing.output
    assert [line for line in missing.output.splitlines() if line.startswith("error: ")], missing.output
    assert _profiles() == [("lichess", "alice")]


def test_restore_command_reports_files_left(data_dir, tmp_path, monkeypatch):
    import os

    target = _restore_backup(tmp_path)
    real_replace = os.replace

    def replace(source, destination, *args, **kwargs):
        if Path(destination).name == "settings.json":
            raise PermissionError(13, "The file is in use", str(destination))
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    result = runner.invoke(app, ["restore", str(target), "--yes"])

    monkeypatch.setattr(os, "replace", real_replace)
    assert result.exit_code == 1, result.output
    assert [line for line in result.output.splitlines() if line.startswith("error: ") and "settings.json" in line]
    assert _profiles() == [("lichess", "alice")]


# ------------------------------------------------------------ plan 081 M2: coach restore asks about the update source (AC-03)

LOCAL_REPO = "local-owner/local-repo"
ZIP_REPO = "someone/their-fork"


def _set_repo(value):
    settings = Settings.load()
    settings.set("app.update_repo", value)
    settings.save()


def _restore_backup_with_repo(tmp_path, zip_repo, local_repo):
    """A backup zip whose update source is `zip_repo`; the data folder then uses `local_repo`."""
    _set_repo(zip_repo)
    target = _restore_backup(tmp_path)
    _set_repo(local_repo)
    return target


def _question_lines(output):
    return [line for line in output.splitlines() if LOCAL_REPO in line and ZIP_REPO in line]


def test_restore_command_asks_about_the_update_source(data_dir, tmp_path):
    target = _restore_backup_with_repo(tmp_path, ZIP_REPO, LOCAL_REPO)
    for second, expected in (("n\n", LOCAL_REPO), ("\n", LOCAL_REPO), ("y\n", ZIP_REPO)):
        if _profiles() == [("lichess", "alice")]:
            _account("chesscom", "bob", "daily.pgn")
        _set_repo(LOCAL_REPO)

        result = runner.invoke(app, ["restore", str(target)], input="y\n" + second)

        assert result.exit_code == 0, (second, result.output)
        assert len(_question_lines(result.output)) == 1, (second, result.output)
        assert _profiles() == [("lichess", "alice")], second
        assert Settings.load().get("app.update_repo") == expected, second


def test_restore_command_equal_sources_asks_once(data_dir, tmp_path):
    target = _restore_backup_with_repo(tmp_path, LOCAL_REPO, LOCAL_REPO)

    result = runner.invoke(app, ["restore", str(target)], input="y\n")

    assert result.exit_code == 0, result.output
    assert result.output.count("[y/N]") == 1, result.output
    assert _profiles() == [("lichess", "alice")]
    assert Settings.load().get("app.update_repo") == LOCAL_REPO


def test_restore_command_yes_keeps_the_local_source(data_dir, tmp_path):
    target = _restore_backup_with_repo(tmp_path, ZIP_REPO, LOCAL_REPO)

    result = runner.invoke(app, ["restore", str(target), "--yes"])

    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output and _question_lines(result.output) == []
    assert _profiles() == [("lichess", "alice")]
    assert Settings.load().get("app.update_repo") == LOCAL_REPO
