"""Accounts on the site: check a nick with its source, add it and queue its first jobs.

The welcome screen and the Accounts section of the settings page share this,
so both refuse the same things with the same messages (catalogue keys
`accounts.error.*`).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import httpx

from chess_coach import jobs, profiles, sync
from chess_coach.engine import setup as engine_setup
from chess_coach.settings import Settings
from chess_coach.sources.http import HttpError, RateLimited, SourceBusy

# The jobs a new account starts with: its games, then their analysis.
FIRST_JOBS = ("sync", "analyze")


@dataclass
class AccountError(Exception):
    """A nick that was not added; `key` is the catalogue key of the message."""

    key: str
    source: str
    nick: str


def check(settings: Settings, source: str, nick: str, conn: sqlite3.Connection) -> str:
    """The nick as the source spells it; `AccountError` when it cannot be added."""
    nick = nick.strip()
    if source not in profiles.SOURCES:
        raise AccountError("accounts.error.source", source, nick)
    if not nick:
        raise AccountError("accounts.error.empty", source, nick)
    if profiles.find_profile(source, nick, conn) is not None:
        raise AccountError("accounts.error.duplicate", source, nick)
    if source == "chesscom" and not str(settings.get("import.contact")).strip():
        raise AccountError("accounts.error.contact", source, nick)
    try:
        # A sync of the same source may hold its host (a 429 wait, a long export): wait only a while.
        with sync.make_client(settings, conn, host_wait=settings.get("import.check_wait_seconds")) as client:
            return sync.confirm_account(source, nick, client)
    except sync.AccountNotFound:
        raise AccountError("accounts.error.not_found", source, nick) from None
    except SourceBusy:
        raise AccountError("accounts.error.source_busy", source, nick) from None
    except (HttpError, RateLimited, httpx.HTTPError, ValueError):
        raise AccountError("accounts.error.unreachable", source, nick) from None


def add(source: str, name: str, conn: sqlite3.Connection) -> tuple[profiles.Profile, list[int]]:
    """Add a checked account and queue its first jobs; the profile and the job ids.

    `AccountError` when the account was added meanwhile (a second click while the check ran).
    """
    try:
        profile = profiles.add_profile(source, name, conn)
    except profiles.ProfileError:
        raise AccountError("accounts.error.duplicate", source, name) from None
    return profile, queue_profile_jobs(profile.id, conn)


def queue_profile_jobs(profile_id: int, conn: sqlite3.Connection | None = None) -> list[int]:
    """Queue a sync, then an analysis, of one account; the job ids (existing ones are reused)."""
    return [jobs.queue_new(kind, {"profile_id": profile_id}, conn)[0] for kind in FIRST_JOBS]


def engine_found(settings: Settings) -> bool:
    return engine_setup.find_engine(settings) is not None


def queue_engine(settings: Settings) -> int | None:
    """Queue the engine download when no engine is found; its job id, or None."""
    if engine_found(settings):
        return None
    return jobs.queue_new("setup_engine", {})[0]


def game_counts(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute("SELECT profile_id, COUNT(*) FROM games GROUP BY profile_id").fetchall()
    return {int(profile_id): int(count) for profile_id, count in rows}
