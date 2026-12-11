"""Import the games of one profile: the one function the CLI and the job queue call."""

from __future__ import annotations

import datetime as dt
import sqlite3

import httpx

from chess_coach import db, profiles
from chess_coach.settings import Settings
from chess_coach.sources import chesscom, common, lichess
from chess_coach.sources.common import ImportResult
from chess_coach.sources.http import HttpError, PoliteClient

IMPORTERS = {"chesscom": chesscom.import_games, "lichess": lichess.import_games}


class AccountNotFound(LookupError):
    """The source does not know the account."""

    def __init__(self, source: str, username: str):
        super().__init__(f"{source} has no account {username!r}")
        self.source = source
        self.username = username


def make_client(settings: Settings, conn: sqlite3.Connection | None,
                transport: httpx.BaseTransport | None = None,
                host_wait: float | None = None) -> PoliteClient:
    """The client every import uses; tests replace `transport`."""
    return PoliteClient(settings, conn, transport=transport, host_wait=host_wait)


def confirm_account(source: str, username: str, client: PoliteClient) -> str:
    """The nick as the source spells it, or `AccountNotFound` when the source answers 404."""
    try:
        if source == "chesscom":
            client.get(chesscom.archives_url(username))
            return username
        return str(common.json_field(client.get(lichess.user_url(username)), "username", str) or username)
    except HttpError as error:
        if error.status == 404:
            raise AccountNotFound(source, username) from None
        raise


def sync_profile(
    profile_id: int,
    conn: sqlite3.Connection | None = None,
    client: PoliteClient | None = None,
    settings: Settings | None = None,
    today: dt.date | None = None,
) -> ImportResult:
    """Import the new games of the profile from its source."""
    own_conn = conn is None
    conn = conn if conn is not None else db.connect()
    try:
        settings = settings if settings is not None else Settings.load()
        profile = profiles.get_profile(profile_id, conn)
        if profile is None:
            raise profiles.ProfileError(f"no profile with id {profile_id}")
        own_client = client is None
        client = client if client is not None else make_client(settings, conn)
        try:
            return IMPORTERS[profile.source](profile, conn, client, settings, today=today)
        finally:
            if own_client:
                client.close()
    finally:
        if own_conn:
            conn.close()
