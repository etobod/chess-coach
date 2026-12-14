"""Starting console programs without a window (D-15).

On Windows a console program started from the app (Stockfish, PowerShell) would open a black
console window over the browser; every such start passes `**hidden()`.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any


def hidden() -> dict[str, Any]:
    """The `subprocess` keyword arguments that start a console program with no window (D-15)."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}
