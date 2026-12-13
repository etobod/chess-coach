"""Plan 050 M5: `coach shortcut` (AC-13); PowerShell and the home folder are replaced."""

import os
import plistlib
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chess_coach.cli import app
from chess_coach.launcher import shortcut

IMG_DIR = Path(__file__).resolve().parents[1] / "src" / "chess_coach" / "web" / "static" / "img"
runner = CliRunner()


class _PowerShell:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.calls = []
        self.result = (returncode, stdout, stderr)

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        code, out, err = self.result
        return subprocess.CompletedProcess(args, code, out, err)


def test_windows_one_powershell_call(tmp_path):
    target = r"C:\Users\Zażółć O'Brien\venv\Scripts\coach-app.exe"
    desktop = r"C:\Users\Zażółć O'Brien\Desktop\Chess Coach.lnk"
    programs = r"C:\Users\Zażółć O'Brien\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Chess Coach.lnk"
    powershell = _PowerShell(stdout=f"{desktop}\r\n{programs}\r\n".encode("utf-8"))

    made = shortcut.create(platform="win32", command=[target], runner=powershell, environ={"PATH": "x"})

    assert made == [Path(desktop), Path(programs)]
    assert len(powershell.calls) == 1
    args, kwargs = powershell.calls[0]
    assert args[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
    script = args[4]
    env = kwargs["env"]
    assert env["CC_TARGET"] == target
    assert env["CC_ARGS"] == ""
    assert Path(env["CC_ICON"]).name == "logo.ico" and Path(env["CC_ICON"]).is_file()
    assert env["CC_NAME"] == "Chess Coach"
    # The paths reach PowerShell only through the environment.
    assert target not in script and "Zażółć" not in script and env["CC_ICON"] not in script
    for name in ("CC_TARGET", "CC_ARGS", "CC_ICON", "CC_NAME"):
        assert f"$env:{name}" in script
    assert "GetFolderPath('Desktop')" in script and "GetFolderPath('Programs')" in script
    assert ".lnk" in script and "WScript.Shell" in script


def test_windows_fallback_arguments():
    powershell = _PowerShell(stdout=b"a.lnk\r\n")

    shortcut.create(platform="win32", command=[r"C:\venv\Scripts\pythonw.exe", "-m", "chess_coach.launcher"],
                    runner=powershell, environ={})

    env = powershell.calls[0][1]["env"]
    assert env["CC_TARGET"] == r"C:\venv\Scripts\pythonw.exe"
    assert env["CC_ARGS"] == "-m chess_coach.launcher"


def test_windows_error():
    powershell = _PowerShell(returncode=1, stderr="Access denied 4417".encode("utf-8"))

    with pytest.raises(shortcut.ShortcutError) as failed:
        shortcut.create(platform="win32", command=["coach-app.exe"], runner=powershell, environ={})

    assert "Access denied 4417" in str(failed.value)


def _desktop_values(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "[Desktop Entry]"
    return dict(line.split("=", 1) for line in lines[1:] if "=" in line)


def test_linux_entries(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    command = ["/home/ala/venv/bin/coach-app"]
    environ = {"PATH": str(tmp_path / "no-tools")}

    made = shortcut.create(platform="linux", home=home, command=command, environ=environ)

    menu = home / ".local" / "share" / "applications" / "chess-coach.desktop"
    desk = home / "Desktop" / "chess-coach.desktop"
    assert made == [menu, desk]
    for path in made:
        values = _desktop_values(path)
        assert values["Type"] == "Application"
        assert values["Name"] == "Chess Coach"
        assert shlex.split(values["Exec"]) == command
        icon = Path(values["Icon"])
        assert icon.is_absolute() and icon.name == "logo-256.png" and icon.is_file()
    if sys.platform != "win32":
        assert desk.stat().st_mode & stat.S_IXUSR

    # A second run replaces them.
    menu.write_text("old", encoding="utf-8")
    again = shortcut.create(platform="linux", home=home, command=command, environ=environ)
    assert again == made
    assert _desktop_values(menu)["Name"] == "Chess Coach"


def test_linux_xdg_data_home_no_desktop(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    environ = {"PATH": str(tmp_path / "no-tools"), "XDG_DATA_HOME": str(tmp_path / "data")}

    made = shortcut.create(platform="linux", home=home, command=["coach-app"], environ=environ)

    assert made == [tmp_path / "data" / "applications" / "chess-coach.desktop"]


def test_macos_app(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    command = ["/Users/ala/venv/bin/coach-app"]

    made = shortcut.create(platform="darwin", home=home, command=command)

    bundle = home / "Applications" / "Chess Coach.app"
    assert made == [bundle]
    info = plistlib.loads((bundle / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == "chess-coach"
    assert info["CFBundleIconFile"] == "logo"
    stub = bundle / "Contents" / "MacOS" / "chess-coach"
    lines = stub.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#!/bin/sh"
    assert lines[1].startswith("exec ") and command[0] in lines[1]
    if sys.platform != "win32":
        assert stub.stat().st_mode & stat.S_IXUSR
    icns = bundle / "Contents" / "Resources" / "logo.icns"
    assert icns.read_bytes() == (IMG_DIR / "logo.icns").read_bytes()

    (bundle / "Contents" / "left-over").write_text("x", encoding="utf-8")
    assert shortcut.create(platform="darwin", home=home, command=command) == [bundle]
    assert not (bundle / "Contents" / "left-over").exists()


def test_cli_prints_paths(data_dir, tmp_path, monkeypatch):
    home = tmp_path / "Użytkownik"
    (home / "Desktop").mkdir(parents=True)
    real = shortcut.create

    def on_temp_home():
        return real(platform="linux", home=home, command=["coach-app"], environ={"PATH": str(tmp_path / "x")})

    monkeypatch.setattr(shortcut, "create", on_temp_home)

    result = runner.invoke(app, ["shortcut"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == [
        str(home / ".local" / "share" / "applications" / "chess-coach.desktop"),
        str(home / "Desktop" / "chess-coach.desktop"),
    ]


def test_cli_error_exit(data_dir, monkeypatch):
    def failing():
        raise shortcut.ShortcutError("PowerShell said no 5521")

    monkeypatch.setattr(shortcut, "create", failing)

    result = runner.invoke(app, ["shortcut"])

    assert result.exit_code == 1
    assert "PowerShell said no 5521" in result.output
