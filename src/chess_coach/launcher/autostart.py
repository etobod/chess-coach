"""Start at login: one writer per system, each running `coach-app --background`.

- Windows: the value `Chess Coach` under `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`.
- macOS: `~/Library/LaunchAgents/io.github.etobod.chess-coach.plist`.
- Linux: `$XDG_CONFIG_HOME/autostart/chess-coach.desktop` (default `~/.config`).

The command is fixed when the setting is saved: if the install moves, the entry
points at the old path until the toggle is saved again.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from chess_coach import resources

APP_NAME = "Chess Coach"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = APP_NAME
LAUNCH_AGENT_LABEL = "io.github.etobod.chess-coach"
DESKTOP_FILE = "chess-coach.desktop"
BACKGROUND = "--background"
MODULE = "chess_coach.launcher"


def icon_dir() -> Path:
    """The folder of the app icons (logo.ico, logo-256.png, logo.icns)."""
    return resources.package_dir() / "web" / "static" / "img"


def launcher_command(executable: str | None = None, platform: str | None = None) -> list[str]:
    """The `coach-app` beside the running Python, else `pythonw`/`python -m chess_coach.launcher`.

    In the frozen Windows build the running `Chess Coach.exe` is the launcher itself.
    """
    if resources.frozen():
        return [sys.executable]
    platform = platform or sys.platform
    python = Path(executable or sys.executable)
    # The folder is resolved (the project path may be a junction); the interpreter itself is not,
    # because a venv's python on Linux and macOS is a symlink to the system one.
    folder = python.parent.resolve()
    name = "coach-app.exe" if platform == "win32" else "coach-app"
    app = folder / name
    if app.is_file():
        return [str(app)]
    if platform == "win32":
        pythonw = folder / "pythonw.exe"
        interpreter = str(pythonw) if pythonw.is_file() else str(folder / python.name)
        return [interpreter, "-m", MODULE]
    return [str(folder / python.name), "-m", MODULE]


def windows_command_line(args: list[str]) -> str:
    """A command line for the Run key: the program always quoted, the rest as Windows quotes them."""
    first, rest = args[0], args[1:]
    line = f'"{first}"'
    if rest:
        line += " " + subprocess.list2cmdline(rest)
    return line


def desktop_exec(args: list[str]) -> str:
    """The `Exec` value of a .desktop file, quoted as the Desktop Entry spec says."""
    out = []
    for arg in args:
        if arg and not any(ch in arg for ch in ' \t\n"\'\\><~|&;$*?#()`='):
            out.append(arg.replace("%", "%%"))
            continue
        escaped = "".join("\\" + ch if ch in '"`$\\' else ch for ch in arg).replace("%", "%%")
        out.append(f'"{escaped}"')
    return " ".join(out)


def desktop_entry(args: list[str], icon: Path, extra: dict[str, str] | None = None) -> str:
    lines = ["[Desktop Entry]", "Type=Application", f"Name={APP_NAME}", f"Exec={desktop_exec(args)}",
             f"Icon={icon}", "Terminal=false"]
    lines += [f"{key}={value}" for key, value in (extra or {}).items()]
    return "\n".join(lines) + "\n"


def apply_windows(enabled: bool, command: list[str], winreg: Any | None = None) -> None:
    """Set or delete the Run value; a missing value on delete is no error."""
    if winreg is None:
        import winreg  # noqa: F811 - Windows only
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, windows_command_line(command + [BACKGROUND]))
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def launch_agent_path(home: Path) -> Path:
    return Path(home) / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def apply_macos(enabled: bool, command: list[str], home: Path) -> Path:
    """Write or remove the LaunchAgent; return its path."""
    path = launch_agent_path(home)
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"Label": LAUNCH_AGENT_LABEL, "ProgramArguments": command + [BACKGROUND], "RunAtLoad": True}
        path.write_bytes(plistlib.dumps(record))
    else:
        path.unlink(missing_ok=True)
    return path


def autostart_path(home: Path, environ: dict[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    config = environ.get("XDG_CONFIG_HOME") or str(Path(home) / ".config")
    return Path(config) / "autostart" / DESKTOP_FILE


def apply_linux(enabled: bool, command: list[str], home: Path, environ: dict[str, str] | None = None) -> Path:
    """Write or remove the XDG autostart entry; return its path."""
    path = autostart_path(home, environ)
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = desktop_entry(command + [BACKGROUND], icon_dir() / "logo-256.png",
                             {"X-GNOME-Autostart-enabled": "true"})
        path.write_text(text, encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    return path


def apply(enabled: bool, *, platform: str | None = None, home: Path | None = None, winreg: Any | None = None,
          command: list[str] | None = None) -> None:
    """Turn start at login on or off for this system; raises `OSError` when the writer fails."""
    platform = platform or sys.platform
    command = command or launcher_command(platform=platform)
    if platform == "win32":
        apply_windows(enabled, command, winreg)
    elif platform == "darwin":
        apply_macos(enabled, command, home or Path.home())
    else:
        apply_linux(enabled, command, home or Path.home())
