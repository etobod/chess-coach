"""Helpers shared by test modules: a bare profile row and a data folder seeded with the UI fixture games."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

from chess_coach import db

SEED_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"


def add_profile(source: str, username: str) -> int:
    """Insert one profile row into the current data folder, filling every other required column; returns its id."""
    conn = db.connect()
    try:
        columns = {"source": source, "username": username}
        for _cid, name, col_type, notnull, default, pk in conn.execute("PRAGMA table_info(profiles)").fetchall():
            if name in columns or pk or not notnull or default is not None:
                continue
            kind = (col_type or "").upper()
            if "INT" in kind:
                columns[name] = 0
            elif "REAL" in kind or "FLOA" in kind or "DOUB" in kind:
                columns[name] = 0.0
            else:
                columns[name] = "x"
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cursor = conn.execute(f"INSERT INTO profiles ({names}) VALUES ({marks})", list(columns.values()))
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def seed_ui_folder(data_dir: Path) -> tuple[str, str]:
    """Run `tools/seed_ui_data.py` into `data_dir` (created when missing); returns the seeded profile's
    `(source, username)`. The seed script itself makes that profile current in the folder's settings."""
    data_dir.mkdir(parents=True, exist_ok=True)
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(data_dir)],
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        source, username = conn.execute("SELECT source, username FROM profiles").fetchone()
    finally:
        conn.close()
    return source, username
