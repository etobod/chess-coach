"""`coach shortcut`: a Chess Coach icon on the desktop and in the Start menu (or its equivalent).

- Windows: `Chess Coach.lnk` on the desktop and in the Start-menu Programs folder, made by one
  PowerShell command. The paths reach PowerShell as environment variables, never inside the
  script text, so a folder name with quotes or Polish letters cannot break the script.
- Linux: `chess-coach.desktop` in `$XDG_DATA_HOME/applications` and on the desktop.
- macOS: `~/Applications/Chess Coach.app`, a minimal bundle whose stub runs `coach-app`.

Each run replaces what an earlier one made.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable

from chess_coach import proc
from chess_coach.launcher import autostart

APP_NAME = autostart.APP_NAME
BUNDLE_ID = autostart.LAUNCH_AGENT_LABEL
BUNDLE_EXECUTABLE = "chess-coach"
EXECUTABLE_MODE = stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH

# Fixed text: every value comes from $env:CC_*.
SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$shell = New-Object -ComObject WScript.Shell
foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
  $path = Join-Path $folder ($env:CC_NAME + '.lnk')
  $link = $shell.CreateShortcut($path)
  $link.TargetPath = $env:CC_TARGET
  $link.Arguments = $env:CC_ARGS
  $link.IconLocation = $env:CC_ICON + ',0'
  $link.WorkingDirectory = Split-Path -Parent $env:CC_TARGET
  $link.Description = $env:CC_NAME
  $link.Save()
  [Console]::Out.WriteLine($path)
}
"""


class ShortcutError(RuntimeError):
    """The system tool that makes the shortcut failed."""


def create_windows(command: list[str], runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                   environ: dict[str, str] | None = None) -> list[Path]:
    env = dict(os.environ if environ is None else environ)
    env.update({
        "CC_TARGET": command[0],
        "CC_ARGS": subprocess.list2cmdline(command[1:]),
        "CC_ICON": str(autostart.icon_dir() / "logo.ico"),
        "CC_NAME": APP_NAME,
    })
    # The real PowerShell run opens no console window (D-15); an injected runner gets the same arguments as before.
    extra = proc.hidden() if runner is subprocess.run else {}
    result = runner(["powershell", "-NoProfile", "-NonInteractive", "-Command", SCRIPT], env=env,
                    capture_output=True, **extra)
    out = _text(result.stdout)
    if result.returncode != 0:
        raise ShortcutError(_text(result.stderr).strip() or out.strip() or f"PowerShell exited {result.returncode}")
    return [Path(line.strip()) for line in out.splitlines() if line.strip()]


def _text(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(sys.getfilesystemencoding() or "utf-8", errors="replace")


def _desktop_dir(home: Path, environ: dict[str, str],
                 runner: Callable[..., subprocess.CompletedProcess]) -> Path | None:
    """`xdg-user-dir DESKTOP` when that command exists, else `~/Desktop` when it exists."""
    tool = shutil.which("xdg-user-dir", path=environ.get("PATH"))
    if tool:
        try:
            result = runner([tool, "DESKTOP"], capture_output=True, env=environ)
        except OSError:
            result = None
        if result is not None and result.returncode == 0:
            folder = _text(result.stdout).strip()
            if folder and Path(folder).is_dir() and Path(folder) != home:
                return Path(folder)
    fallback = home / "Desktop"
    return fallback if fallback.is_dir() else None


def create_linux(command: list[str], home: Path, environ: dict[str, str] | None = None,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[Path]:
    environ = dict(os.environ if environ is None else environ)
    text = autostart.desktop_entry(command, autostart.icon_dir() / "logo-256.png", {"Categories": "Game;BoardGame;"})
    data_home = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    menu = data_home / "applications" / autostart.DESKTOP_FILE
    menu.parent.mkdir(parents=True, exist_ok=True)
    menu.write_text(text, encoding="utf-8")
    made = [menu]
    desktop = _desktop_dir(home, environ, runner)
    if desktop is not None:
        copy = desktop / autostart.DESKTOP_FILE
        copy.write_text(text, encoding="utf-8")
        copy.chmod(EXECUTABLE_MODE)
        made.append(copy)
    return made


def create_macos(command: list[str], home: Path) -> list[Path]:
    bundle = home / "Applications" / f"{APP_NAME}.app"
    if bundle.exists():
        shutil.rmtree(bundle)
    contents = bundle / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir()
    info = {
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleExecutable": BUNDLE_EXECUTABLE,
        "CFBundleIconFile": "logo",
        "CFBundlePackageType": "APPL",
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    stub = contents / "MacOS" / BUNDLE_EXECUTABLE
    stub.write_text(f"#!/bin/sh\nexec {shlex.join(command)} \"$@\"\n", encoding="utf-8")
    stub.chmod(EXECUTABLE_MODE)
    shutil.copyfile(autostart.icon_dir() / "logo.icns", contents / "Resources" / "logo.icns")
    return [bundle]


def create(platform: str | None = None, home: Path | None = None, command: list[str] | None = None,
           runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
           environ: dict[str, str] | None = None) -> list[Path]:
    """Make the shortcuts for this system; return their paths."""
    platform = platform or sys.platform
    command = command or autostart.launcher_command(platform=platform)
    if platform == "win32":
        return create_windows(command, runner, environ)
    home = Path(home) if home is not None else Path.home()
    if platform == "darwin":
        return create_macos(command, home)
    return create_linux(command, home, environ, runner)
