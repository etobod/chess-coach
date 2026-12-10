"""Import of a player's games from the chess.com PubAPI.

The archive list names one URL per month; months go newest first. For every
month `import_state` (key `month:YYYY/MM`) records the time classes whose
games were all processed and whether the month is complete: fetched after it
ended, with every game processed (or a `304` to such a fetch). A complete month
is fetched again only for a time class it has not seen.

`import.max_games` limits how far back the import reaches per time class:
games older than the newest stored game of a class are imported only while
the profile holds fewer than that many games of the class; newer games are
always imported.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
from typing import Any
from urllib.parse import quote, unquote

from chess_coach.settings import Settings
from chess_coach.sources import common
from chess_coach.sources.common import ContactMissing, GameRow, ImportResult, StateRow
from chess_coach.sources.http import NOT_MODIFIED, PoliteClient

SOURCE = "chesscom"
API = "https://api.chess.com/pub/player"
_MONTH_URL = re.compile(r"/games/(\d{4})/(\d{2})/?$")

WIN = "win"
DRAW_CODES = {"agreed", "repetition", "stalemate", "insufficient", "50move", "timevsinsufficient"}
LOSS_CODES = {"checkmated", "resigned", "timeout", "abandoned", "lose", "kingofthehill", "threecheck", "bughousepartnerlose"}


def archives_url(username: str) -> str:
    return f"{API}/{quote(username.lower())}/games/archives"


def _month_of(url: str) -> tuple[int, int] | None:
    match = _MONTH_URL.search(url)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _iso(timestamp: Any) -> str | None:
    if not isinstance(timestamp, (int, float)):
        return None
    return dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pgn_headers(text: str) -> dict[str, str]:
    return dict(re.findall(r'^\[(\w+) "(.*)"\]\s*$', text or "", flags=re.MULTILINE))


def _opening_name(eco_url: str | None) -> str | None:
    if not eco_url:
        return None
    slug = eco_url.rstrip("/").rsplit("/", 1)[-1]
    return unquote(slug).replace("-", " ").strip() or None


def _result(code: str | None) -> str | None:
    if code == WIN:
        return "win"
    if code in DRAW_CODES:
        return "draw"
    if code in LOSS_CODES:
        return "loss"
    return None


def map_game(game: dict, username: str) -> GameRow | None:
    """The `games` row of a chess.com game, or None when the player is not in it."""
    white, black = game.get("white") or {}, game.get("black") or {}
    name = username.lower()
    if str(white.get("username", "")).lower() == name:
        color, me, other = "white", white, black
    elif str(black.get("username", "")).lower() == name:
        color, me, other = "black", black, white
    else:
        return None
    result = _result(me.get("result"))
    if result == "win":
        termination = other.get("result")
    else:
        termination = me.get("result")
    pgn_text = game.get("pgn") or ""
    headers = _pgn_headers(pgn_text)
    return GameRow(
        source_game_id=str(game.get("url") or game.get("uuid") or ""),
        url=game.get("url"),
        played_at=_iso(game.get("end_time")),
        color=color,
        result=result,
        termination=termination,
        time_class=game.get("time_class"),
        time_control=game.get("time_control") or headers.get("TimeControl"),
        rated=game.get("rated"),
        player_rating=me.get("rating"),
        opponent_name=other.get("username"),
        opponent_rating=other.get("rating"),
        eco=headers.get("ECO"),
        opening_name=_opening_name(headers.get("ECOUrl") or game.get("eco")),
        pgn=pgn_text,
    )


def _month_ended(month: tuple[int, int], today: dt.date) -> bool:
    return (today.year, today.month) > month


def import_games(
    profile: Any,
    db: sqlite3.Connection,
    client: PoliteClient,
    settings: Settings,
    today: dt.date | None = None,
) -> ImportResult:
    """Import the profile's games of the chosen time classes; see the module text."""
    if not str(settings.get("import.contact")).strip():
        raise ContactMissing(SOURCE)
    today = today or dt.datetime.now(dt.timezone.utc).date()
    pid = common.profile_id(profile)
    username = common.profile_username(profile)
    chosen = list(settings.get("import.time_classes"))
    max_games = int(settings.get("import.max_games"))
    result = ImportResult()

    archives = common.json_field(client.get(archives_url(username)), "archives", list)
    months = sorted(
        ((month, url) for url in archives if isinstance(url, str) and (month := _month_of(url)) is not None),
        reverse=True,
    )
    counts = common.class_counts(db, pid)
    # Games newer than the newest one stored before this run are new: always imported.
    newest_before = common.newest_played(db, pid)
    newest = dict(newest_before)

    def full(time_class: str) -> bool:
        return max_games > 0 and counts[time_class] >= max_games

    for month, url in months:
        key = f"month:{month[0]:04d}/{month[1]:02d}"
        state = common.read_state(db, pid, key)
        if state and state.complete and set(chosen) <= state.time_classes:
            continue
        # Stop going back once every class has reached its limit and this month is older
        # than the newest stored game of every class (nothing new can be in it).
        if all(full(c) and c in newest and _month_key(newest[c]) > month for c in chosen):
            break
        seen_all = bool(state and state.cursor.get("full") and set(chosen) <= state.time_classes)
        answer = client.get(url, conditional=seen_all)
        if answer is NOT_MODIFIED:
            if _month_ended(month, today):
                common.write_state(db, pid, key, StateRow(state.time_classes, True, state.cursor))
                db.commit()
            continue

        listed = common.json_field(answer, "games", list)
        # An entry that is not a game object cannot be parsed: counted as failed.
        games = [g for g in listed if isinstance(g, dict)]
        result.failed += len(listed) - len(games)
        games.sort(key=lambda g: g.get("end_time") or 0, reverse=True)
        cut: set[str] = set()
        for game in games:
            time_class = game.get("time_class")
            if not time_class:
                result.missing_fields["time_class"] += 1
                result.skipped += 1
                continue
            if game.get("rules", "chess") != "chess" or time_class not in chosen:
                result.skipped += 1
                continue
            row = map_game(game, username)
            if row is None:
                result.skipped += 1
                continue
            is_new = (
                row.played_at is not None
                and time_class in newest_before
                and row.played_at > newest_before[time_class]
            )
            if full(time_class) and not is_new:
                if not common.has_game(db, pid, row.source_game_id):
                    cut.add(time_class)
                result.skipped += 1
                continue
            if common.store_game(db, pid, row, result):
                counts[time_class] += 1
                if row.played_at and (time_class not in newest or row.played_at > newest[time_class]):
                    newest[time_class] = row.played_at

        if cut:
            processed = (set(chosen) | (state.time_classes if state else set())) - cut
            common.write_state(db, pid, key, StateRow(processed, False, {"full": False}))
            db.commit()
            client.forget(url)
            continue
        processed = set(chosen) | (state.time_classes if state else set())
        common.write_state(db, pid, key, StateRow(processed, _month_ended(month, today), {"full": True}))
        db.commit()
        client.remember(url, answer)
    return result


def _month_key(played_at: str) -> tuple[int, int]:
    return int(played_at[0:4]), int(played_at[5:7])
