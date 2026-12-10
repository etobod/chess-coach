"""Import of a player's games from the Lichess game export (NDJSON).

Per `perfType` `import_state` (key `perf:<perfType>`) keeps a cursor: the
newest and the oldest `createdAt` fetched and whether the history back to the
account's first game is done. Each run asks for games newer than the newest
cursor (`since`, no `max`), then, while the profile holds fewer than
`import.max_games` games of the class (0 = all) and the history is not done,
for older ones (`until` = oldest - 1, `max` = the games still missing).
Every request also lists the games still being played (`ongoing=true`); the
oldest one's `createdAt` (`open`) lowers the next run's `since`, so a game
that finishes after a newer one was fetched is not lost.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import Any
from urllib.parse import quote

from chess_coach.settings import Settings
from chess_coach.sources import common
from chess_coach.sources.common import GameRow, ImportResult, StateRow
from chess_coach.sources.http import PoliteClient

SOURCE = "lichess"
API = "https://lichess.org/api"

# Setting name -> Lichess perfType.
PERF_TYPES = {
    "bullet": "bullet",
    "blitz": "blitz",
    "rapid": "rapid",
    "classical": "classical",
    "daily": "correspondence",
}
# Lichess speed -> setting name.
TIME_CLASS_OF = {perf: name for name, perf in PERF_TYPES.items()}

TERMINATIONS = {
    "mate": "checkmated",
    "resign": "resigned",
    "outoftime": "timeout",
    "timeout": "abandoned",
    "draw": "draw",
    "insufficientMaterialClaim": "insufficient",
    "stalemate": "stalemate",
    "cheat": "cheat",
    "unknownFinish": "unknown",
}
SKIPPED_STATUSES = {"aborted", "noStart", "variantEnd", "created", "started"}
# Statuses of games still being played (the export's `ongoing=true`).
ONGOING_STATUSES = {"created", "started"}


def export_url(username: str) -> str:
    return f"{API}/games/user/{quote(username)}"


def user_url(username: str) -> str:
    return f"{API}/user/{quote(username)}"


def _iso(ms: Any) -> str | None:
    if not isinstance(ms, (int, float)):
        return None
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _player_name(side: dict) -> str:
    user = side.get("user") or {}
    return str(user.get("name") or user.get("id") or "")


def map_game(game: dict, username: str) -> GameRow | None:
    """The `games` row of a Lichess game, or None when it is skipped."""
    if game.get("variant", "standard") != "standard":
        return None
    status = game.get("status")
    if status in SKIPPED_STATUSES or status not in TERMINATIONS:
        return None
    players = game.get("players") or {}
    white, black = players.get("white") or {}, players.get("black") or {}
    name = username.lower()
    if _player_name(white).lower() == name:
        color, me, other = "white", white, black
    elif _player_name(black).lower() == name:
        color, me, other = "black", black, white
    else:
        return None
    winner = game.get("winner")
    result = "draw" if winner is None else ("win" if winner == color else "loss")
    time_class = TIME_CLASS_OF.get(game.get("speed") or game.get("perf"))
    clock = game.get("clock")
    if clock:
        time_control = f"{clock.get('initial')}+{clock.get('increment')}"
    else:
        time_control = "-"
    opening = game.get("opening") or {}
    game_id = str(game.get("id") or "")
    return GameRow(
        source_game_id=game_id,
        url=f"https://lichess.org/{game_id}" if game_id else None,
        played_at=_iso(game.get("lastMoveAt")),
        color=color,
        result=result,
        termination=TERMINATIONS[status],
        time_class=time_class,
        time_control=time_control,
        rated=game.get("rated"),
        player_rating=me.get("rating"),
        opponent_name=_player_name(other) or None,
        opponent_rating=other.get("rating"),
        eco=opening.get("eco"),
        opening_name=opening.get("name"),
        pgn=game.get("pgn") or "",
    )


def _stream(client: PoliteClient, username: str, params: dict) -> list[dict]:
    response = client.get(
        export_url(username),
        params={"clocks": "true", "opening": "true", "pgnInJson": "true", "ongoing": "true", **params},
        headers={"Accept": "application/x-ndjson"},
    )
    games = []
    for line in response.text.splitlines():
        line = line.strip()
        if line:
            games.append(json.loads(line))
    return games


def import_games(
    profile: Any,
    db: sqlite3.Connection,
    client: PoliteClient,
    settings: Settings,
    today: dt.date | None = None,
) -> ImportResult:
    """Import the profile's games of the chosen time classes; see the module text."""
    pid = common.profile_id(profile)
    username = common.profile_username(profile)
    max_games = int(settings.get("import.max_games"))
    result = ImportResult()

    for time_class in settings.get("import.time_classes"):
        perf = PERF_TYPES[time_class]
        key = f"perf:{perf}"
        state = common.read_state(db, pid, key)
        cursor = dict(state.cursor) if state else {}

        playing: list[int | float] = []

        def store(games: list[dict]) -> None:
            for game in games:
                if not isinstance(game, dict):
                    # A line that is not a game object cannot be parsed.
                    result.failed += 1
                    continue
                created = game.get("createdAt")
                if isinstance(created, (int, float)):
                    cursor["newest"] = max(cursor.get("newest", created), created)
                    cursor["oldest"] = min(cursor.get("oldest", created), created)
                    if game.get("status") in ONGOING_STATUSES:
                        playing.append(created)
                row = map_game(game, username)
                if row is None or row.time_class != time_class:
                    result.skipped += 1
                    continue
                common.store_game(db, pid, row, result)
            if playing:
                # Saved with every batch: a later failed request must not leave
                # `newest` past a game still being played without `open`.
                cursor["open"] = min(cursor.get("open", min(playing)), min(playing))
            common.write_state(db, pid, key, StateRow({time_class}, bool(cursor.get("done")), cursor))
            db.commit()

        # Newer games: after the newest one fetched, or all of them when the
        # history was done before the class had any game; from the oldest game
        # still being played at the last run, which may have finished since.
        since = cursor["newest"] + 1 if "newest" in cursor else (0 if cursor.get("done") else None)
        if since is not None and "open" in cursor:
            since = min(since, cursor["open"])
        if since is not None:
            params_new: dict[str, Any] = {"perfType": perf}
            if since:
                params_new["since"] = since
            store(_stream(client, username, params_new))
        while not cursor.get("done"):
            held = common.class_counts(db, pid)[time_class]
            if max_games and held >= max_games:
                break
            params: dict[str, Any] = {"perfType": perf}
            if "oldest" in cursor:
                params["until"] = cursor["oldest"] - 1
            wanted = max_games - held if max_games else None
            if wanted is not None:
                params["max"] = wanted
            games = _stream(client, username, params)
            if wanted is None or len(games) < wanted:
                cursor["done"] = True
            store(games)
            if not games:
                break
        # The oldest game still being played: the next run fetches from it.
        if playing:
            cursor["open"] = min(playing)
        else:
            cursor.pop("open", None)
        common.write_state(db, pid, key, StateRow({time_class}, bool(cursor.get("done")), cursor))
        db.commit()
    return result
