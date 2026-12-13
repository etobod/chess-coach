"""Plan 050 M4: start at login (AC-10, AC-14); the registry and the home folder are replaced."""

import contextlib
import plistlib
import shlex
from pathlib import Path

import pytest

from chess_coach.launcher import autostart

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


class _FakeWinreg:
    """The part of `winreg` the writer uses, over a dict of (root, key) -> {name: (type, value)}."""

    HKEY_CURRENT_USER = "HKCU"
    HKEY_LOCAL_MACHINE = "HKLM"
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.keys = {}

    @contextlib.contextmanager
    def CreateKeyEx(self, root, key, reserved=0, access=0):
        yield self.keys.setdefault((root, key), {})

    def SetValueEx(self, key, name, reserved, kind, value):
        key[name] = (kind, value)

    def DeleteValue(self, key, name):
        if name not in key:
            raise FileNotFoundError(name)
        del key[name]


def test_windows_run_value(tmp_path):
    registry = _FakeWinreg()
    app = str(tmp_path / "Program Files" / "coach-app.exe")

    autostart.apply(True, platform="win32", winreg=registry, command=[app])

    assert registry.keys == {("HKCU", RUN_KEY): {"Chess Coach": (registry.REG_SZ, f'"{app}" --background')}}

    autostart.apply(False, platform="win32", winreg=registry, command=[app])

    assert registry.keys[("HKCU", RUN_KEY)] == {}
    # Off again, with no value left, is no error.
    autostart.apply(False, platform="win32", winreg=registry, command=[app])


def test_macos_launch_agent(tmp_path):
    command = ["/Users/ala/venv/bin/coach-app"]

    autostart.apply(True, platform="darwin", home=tmp_path, command=command)

    path = tmp_path / "Library" / "LaunchAgents" / "io.github.etobod.chess-coach.plist"
    record = plistlib.loads(path.read_bytes())
    assert record["ProgramArguments"] == ["/Users/ala/venv/bin/coach-app", "--background"]
    assert record["RunAtLoad"] is True
    assert record["Label"] == "io.github.etobod.chess-coach"

    autostart.apply(False, platform="darwin", home=tmp_path, command=command)

    assert not path.exists()
    autostart.apply(False, platform="darwin", home=tmp_path, command=command)


def _desktop_values(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "[Desktop Entry]"
    return dict(line.split("=", 1) for line in lines[1:] if "=" in line)


@pytest.mark.parametrize("xdg", [False, True])
def test_linux_autostart_entry(tmp_path, monkeypatch, xdg):
    if xdg:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
        path = tmp_path / "cfg" / "autostart" / "chess-coach.desktop"
    else:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        path = tmp_path / ".config" / "autostart" / "chess-coach.desktop"
    command = ["/home/ala/my venv/bin/coach-app"]

    autostart.apply(True, platform="linux", home=tmp_path, command=command)

    values = _desktop_values(path)
    assert values["Type"] == "Application"
    assert shlex.split(values["Exec"]) == ["/home/ala/my venv/bin/coach-app", "--background"]

    autostart.apply(False, platform="linux", home=tmp_path, command=command)

    assert not path.exists()


def test_apply_uses_launcher_command(tmp_path):
    autostart.apply(True, platform="darwin", home=tmp_path)

    record = plistlib.loads(autostart.launch_agent_path(tmp_path).read_bytes())
    assert record["ProgramArguments"] == autostart.launcher_command(platform="darwin") + ["--background"]


def _same(found, expected):
    return Path(found).resolve() == Path(expected).resolve()


def test_launcher_command_windows(tmp_path):
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    python = scripts / "python.exe"
    python.write_bytes(b"")
    (scripts / "pythonw.exe").write_bytes(b"")

    fallback = autostart.launcher_command(executable=str(python), platform="win32")

    assert len(fallback) == 3 and fallback[1:] == ["-m", "chess_coach.launcher"]
    assert _same(fallback[0], scripts / "pythonw.exe")

    (scripts / "coach-app.exe").write_bytes(b"")

    found = autostart.launcher_command(executable=str(python), platform="win32")

    assert len(found) == 1 and _same(found[0], scripts / "coach-app.exe")


def test_launcher_command_elsewhere(tmp_path):
    bin_dir = tmp_path / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_bytes(b"")

    fallback = autostart.launcher_command(executable=str(python), platform="linux")

    assert len(fallback) == 3 and fallback[1:] == ["-m", "chess_coach.launcher"]
    assert _same(fallback[0], python)

    (bin_dir / "coach-app").write_bytes(b"")

    found = autostart.launcher_command(executable=str(python), platform="linux")

    assert len(found) == 1 and _same(found[0], bin_dir / "coach-app")


# ------------------------------------------- plan 073 M1: the frozen Windows build (AC-03)


def test_launcher_command_frozen(tmp_path, monkeypatch):
    exe = tmp_path / "Programs" / "Chess Coach" / "Chess Coach.exe"
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(exe))
    registry = _FakeWinreg()

    assert autostart.launcher_command(platform="win32") == [str(exe)]

    autostart.apply(True, platform="win32", winreg=registry)

    assert registry.keys == {("HKCU", RUN_KEY): {"Chess Coach": (registry.REG_SZ, f'"{exe}" --background')}}
