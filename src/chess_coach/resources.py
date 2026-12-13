"""Where the package's own files live, in a normal install and in the frozen Windows build.

PyInstaller unpacks the package data under `sys._MEIPASS/chess_coach`; everywhere
else the data sits beside the package's modules. Every lookup of the migrations,
locales, templates, static files, icons and `ai_models.json` goes through
`package_dir()`, called at each use, so a test can point it elsewhere.
"""

from __future__ import annotations

import sys
from pathlib import Path


def frozen() -> bool:
    """True inside a PyInstaller build (`Chess Coach.exe`)."""
    return bool(getattr(sys, "frozen", False))


def package_dir() -> Path:
    """The folder holding the `chess_coach` package data."""
    bundle = getattr(sys, "_MEIPASS", None)
    if frozen() and bundle:
        return Path(bundle) / "chess_coach"
    return Path(__file__).resolve().parent
