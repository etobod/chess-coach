"""The SQLite database in the data folder, migrated on connect.

Migrations are SQL files named `<number>_<name>.sql`. Every file whose number
is above the stored `PRAGMA user_version` is applied in order, each in one
transaction that also sets `user_version` to its number.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from chess_coach import paths, resources

DB_FILE = "coach.sqlite3"
_MIGRATION_NAME = re.compile(r"^(\d+)_[^/\\]*\.sql$")


def migrations_dir() -> Path:
    """The shipped migrations folder."""
    return resources.package_dir() / "migrations"


_shipped_migrations = migrations_dir  # the parameter of the same name below hides it


class MigrationError(RuntimeError):
    """The migrations folder is not usable (e.g. two files with one number)."""


def migrations(migrations_dir: Path | None = None) -> list[tuple[int, Path]]:
    """The migration files of the folder, sorted by number."""
    folder = Path(migrations_dir) if migrations_dir is not None else _shipped_migrations()
    found: dict[int, Path] = {}
    for file in folder.iterdir():
        match = _MIGRATION_NAME.match(file.name)
        if not match or not file.is_file():
            continue
        number = int(match.group(1))
        if number in found:
            raise MigrationError(f"two migrations numbered {number}: {found[number].name}, {file.name}")
        found[number] = file
    return sorted(found.items())


def newest_version(migrations_dir: Path | None = None) -> int:
    """The highest migration number of the folder, 0 when there is none."""
    return max((number for number, _ in migrations(migrations_dir)), default=0)


def _apply(conn: sqlite3.Connection, number: int, file: Path) -> None:
    script = file.read_text(encoding="utf-8")
    # executescript commits any open transaction first, so BEGIN and the
    # version change are part of the script: one transaction per file.
    try:
        conn.executescript(f"BEGIN;\n{script}\n;PRAGMA user_version = {number};\nCOMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def connect(path: Path | str | None = None, migrations_dir: Path | None = None) -> sqlite3.Connection:
    """Open the database (default: `coach.sqlite3` in the data folder) and migrate it."""
    target = Path(path) if path is not None else paths.data_dir() / DB_FILE
    conn = sqlite3.connect(target)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for number, file in migrations(migrations_dir):
            if number > version:
                _apply(conn, number, file)
                version = number
    except BaseException:
        conn.close()
        raise
    return conn
