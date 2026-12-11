"""Profiles: one account on one source (D-05)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chess_coach import db

SOURCES = ("chesscom", "lichess")


class ProfileError(ValueError):
    """A profile that cannot be added or removed as asked."""


@dataclass(frozen=True)
class Profile:
    id: int
    source: str
    username: str


def _open(conn: sqlite3.Connection | None) -> tuple[sqlite3.Connection, bool]:
    return (conn, False) if conn is not None else (db.connect(), True)


def _row(row) -> Profile:
    return Profile(int(row[0]), row[1], row[2])


def find_profile(source: str, username: str, conn: sqlite3.Connection | None = None) -> Profile | None:
    """The profile of the account, nicks compared case-insensitively."""
    conn, own = _open(conn)
    try:
        row = conn.execute(
            "SELECT id, source, username FROM profiles WHERE source = ? AND lower(username) = lower(?)",
            (source, username),
        ).fetchone()
        return _row(row) if row else None
    finally:
        if own:
            conn.close()


def get_profile(profile_id: int, conn: sqlite3.Connection | None = None) -> Profile | None:
    conn, own = _open(conn)
    try:
        row = conn.execute("SELECT id, source, username FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return _row(row) if row else None
    finally:
        if own:
            conn.close()


def add_profile(source: str, username: str, conn: sqlite3.Connection | None = None) -> Profile:
    """Add the account; refuse an unknown source, an empty nick or a duplicate on the source."""
    if source not in SOURCES:
        raise ProfileError(f"unknown source {source!r}; expected one of {', '.join(SOURCES)}")
    username = username.strip()
    if not username:
        raise ProfileError("the nick is empty")
    conn, own = _open(conn)
    try:
        if find_profile(source, username, conn) is not None:
            raise ProfileError(f"{source}:{username} is already a profile")
        cursor = conn.execute("INSERT INTO profiles (source, username) VALUES (?, ?)", (source, username))
        conn.commit()
        return Profile(int(cursor.lastrowid), source, username)
    finally:
        if own:
            conn.close()


def list_profiles(conn: sqlite3.Connection | None = None) -> list[Profile]:
    conn, own = _open(conn)
    try:
        rows = conn.execute("SELECT id, source, username FROM profiles ORDER BY id").fetchall()
        return [_row(row) for row in rows]
    finally:
        if own:
            conn.close()


def remove_profile(profile_id: int, delete_games: bool, conn: sqlite3.Connection | None = None) -> None:
    """Remove the profile; its games and moves go too only with `delete_games`, else it is refused."""
    conn, own = _open(conn)
    try:
        if get_profile(profile_id, conn) is None:
            raise ProfileError(f"no profile with id {profile_id}")
        games = conn.execute("SELECT COUNT(*) FROM games WHERE profile_id = ?", (profile_id,)).fetchone()[0]
        if games and not delete_games:
            raise ProfileError(f"profile {profile_id} has {games} games; remove them too or keep the profile")
        # Games, moves and import state go with the profile (ON DELETE CASCADE).
        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        conn.commit()
    finally:
        if own:
            conn.close()


def key(profile: Profile) -> str:
    """The value of the `profiles.current` setting for a profile."""
    return f"{profile.source}:{profile.username}"


def current(chosen: str, known: list[Profile]) -> Profile | None:
    """The account the user works with: the one named by `chosen` (`profiles.current`), else the first, else None."""
    for profile in known:
        if key(profile) == chosen:
            return profile
    return known[0] if known else None
