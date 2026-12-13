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
    assert result.stdout.strip() == "0.1.0"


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
