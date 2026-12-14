"""Build the Windows program folder and, when Inno Setup is present, its installer.

Usage: python tools/build_installer.py [--iscc <ISCC.exe>] [--skip-installer]

1. PyInstaller builds `dist/Chess Coach/` from `packaging/chess-coach.spec`
   (needs the `build` extra: `pip install -e ".[build]"`).
2. The Inno Setup compiler (`--iscc`, `ISCC` on PATH, or the default Inno Setup 6
   folders) turns it into `dist/ChessCoach-Setup-<version>.exe`, copied to the fixed name
   `dist/ChessCoach-Setup.exe` (the README's latest-download link), and `dist/SHA256SUMS.txt` gets one `<sha256>  <file name>` line per installer.
   Without Inno Setup the installer is skipped and the script still exits 0.

It runs from any working directory: every path is relative to the repository root.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "packaging" / "chess-coach.spec"
ISS = ROOT / "packaging" / "chess-coach.iss"
DIST = ROOT / "dist"
WORK = ROOT / "build" / "pyinstaller"
APP_FOLDER = "Chess Coach"
INSTALLER_PREFIX = "ChessCoach-Setup-"
# The copy under a fixed name, so `releases/latest/download/<this>` always gives the newest installer.
LATEST_INSTALLER = "ChessCoach-Setup.exe"
CHECKSUMS = "SHA256SUMS.txt"
INNO_FOLDER = "Inno Setup 6"
ISCC_NAME = "ISCC.exe"
CHUNK = 1 << 20


def version() -> str:
    """`chess_coach.__version__`, read from the source tree (no install needed)."""
    sys.path.insert(0, str(ROOT / "src"))
    try:
        import chess_coach
    finally:
        sys.path.pop(0)
    return chess_coach.__version__


def find_iscc(env: Mapping[str, str] | None = None, which: Callable[[str], str | None] = shutil.which,
              given: str | None = None) -> Path | None:
    """The Inno Setup compiler: `given`, then `ISCC` on PATH, then the default Inno Setup 6 folders."""
    env = os.environ if env is None else env
    if given:
        path = Path(given)
        return path if path.is_file() else None
    found = which("ISCC")
    if found:
        return Path(found)
    candidates = []
    for variable, parts in (("ProgramFiles(x86)", ()), ("ProgramFiles", ()), ("LOCALAPPDATA", ("Programs",))):
        base = env.get(variable)
        if base:
            candidates.append(Path(base, *parts, INNO_FOLDER, ISCC_NAME))
    return next((path for path in candidates if path.is_file()), None)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_checksums(folder: Path) -> Path:
    """Write `<folder>/SHA256SUMS.txt`: one `<sha256>  <file name>` line per installer in the folder."""
    folder = Path(folder)
    # The versioned installers and the fixed-name copy (`ChessCoach-Setup*.exe`).
    installers = sorted(folder.glob(f"{INSTALLER_PREFIX.rstrip('-')}*.exe"))
    lines = [f"{sha256(path)}  {path.name}\n" for path in installers]
    target = folder / CHECKSUMS
    target.write_text("".join(lines), encoding="utf-8", newline="\n")
    return target


def build_folder() -> Path:
    """Run PyInstaller on the spec; return the program folder."""
    subprocess.run([sys.executable, "-m", "PyInstaller", str(SPEC), "--noconfirm",
                    "--distpath", str(DIST), "--workpath", str(WORK)], check=True, cwd=ROOT)
    return DIST / APP_FOLDER


def build_installer(iscc: Path, source: Path, app_version: str) -> Path:
    """Run the Inno Setup compiler; return the installer."""
    subprocess.run([str(iscc), f"/DAppVersion={app_version}", f"/DSourceDir={source}", f"/O{DIST}", str(ISS)],
                   check=True, cwd=ROOT)
    return DIST / f"{INSTALLER_PREFIX}{app_version}.exe"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Chess Coach program folder and installer.")
    parser.add_argument("--iscc", default=None, help="Path of ISCC.exe (default: PATH, then Inno Setup 6 folders).")
    parser.add_argument("--skip-installer", action="store_true", help="Build only the program folder.")
    args = parser.parse_args(argv)

    app_version = version()
    source = build_folder()
    print(f"Built {source}")
    if args.skip_installer:
        print("Installer skipped (--skip-installer).")
        return 0
    iscc = find_iscc(given=args.iscc)
    if iscc is None and args.iscc:
        print(f"{args.iscc} is not a file.", file=sys.stderr)
        return 1
    if iscc is None:
        print("Installer skipped: Inno Setup 6 (ISCC.exe) was not found; give its path with --iscc.")
        return 0
    installer = build_installer(iscc, source, app_version)
    latest = shutil.copyfile(installer, DIST / LATEST_INSTALLER)
    print(f"Copied it to {latest}")
    checksums = write_checksums(DIST)
    print(f"Built {installer}")
    print(f"Wrote {checksums}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
