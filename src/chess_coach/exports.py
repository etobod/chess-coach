"""Files the player takes away for one account: an Anki deck, a PGN with arrows, a mistakes CSV and a JSON
of the account's data (plan 054).

Every function only reads the database and returns text: none starts the engine or calls the Claude API.
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable

import chess
import chess.pgn

import chess_coach
from chess_coach import annotations, games
from chess_coach.i18n import t
from chess_coach.lenses import dictionary, mistakes
from chess_coach.lenses.facts import build_facts
from chess_coach.profiles import Profile
from chess_coach.settings import Settings

CSV_COLUMNS = ("date", "opponent", "time_class", "color", "move", "played", "best", "win_drop", "time_spent",
               "quality", "categories", "phase", "fen_before", "game_url")
ANKI_DECK = "Chess Coach"
LICHESS_ANALYSIS = "https://lichess.org/analysis/standard/"
# The NAG of each move quality: ?! (6), ? (2) and ?? (4).
NAGS = {"inaccuracy": chess.pgn.NAG_DUBIOUS_MOVE, "mistake": chess.pgn.NAG_MISTAKE,
        "blunder": chess.pgn.NAG_BLUNDER}
_UNSAFE_NICK = re.compile(r"[^A-Za-z0-9_-]")


def items(conn: sqlite3.Connection, profile_id: int) -> list[dict[str, Any]]:
    """The explorer's unfiltered all-time items (`mistakes._items`), each with `fen_before`, the played `uci`,
    the `best_uci` and the game's `url` added by one query per game."""
    found = mistakes._items(conn, profile_id, None, None)
    per_game: dict[int, tuple[str | None, dict[int, tuple]]] = {}
    for item in found:
        game_id = item["game_id"]
        if game_id not in per_game:
            url = conn.execute("SELECT url FROM games WHERE id = ?", (game_id,)).fetchone()[0]
            moves = {row[0]: row[1:] for row in conn.execute(
                "SELECT ply, fen_before, uci, best_move_uci FROM moves WHERE game_id = ?", (game_id,)).fetchall()}
            per_game[game_id] = (url, moves)
        url, moves = per_game[game_id]
        fen, uci, best_uci = moves.get(item["ply"], (None, None, None))
        item.update({"fen_before": fen, "uci": uci, "best_uci": best_uci, "url": url})
    return found


def _one_line(text: Any) -> str:
    """HTML-escaped text for one Anki field: tabs become spaces, line breaks `<br>`."""
    escaped = html.escape(str(text))
    escaped = escaped.replace("\t", " ").replace("\r\n", "\n").replace("\r", "\n")
    return escaped.replace("\n", "<br>")


def _drop(value: float | None) -> str:
    return "" if value is None else f"{value:.1f}"


def _explanations(conn: sqlite3.Connection, settings: Settings, game_id: int,
                  plies: set[int]) -> dict[int, str]:
    """The stored `ok` explanation text of each of `plies` of the game; the game's facts are built once."""
    engine_key = conn.execute("SELECT analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()[0]
    if engine_key is None:
        return {}
    rows = {}
    for row in conn.execute(
            "SELECT id, game_id, ply, lens, category, severity, details_json FROM mistakes"
            " WHERE game_id = ? AND category IS NOT NULL ORDER BY ply, id", (game_id,)).fetchall():
        if row[2] in plies and row[4] in dictionary.CATEGORIES:
            rows.setdefault(row[2], row)
    if not rows:
        return {}
    facts = build_facts(conn, game_id, settings, engine_key)
    texts = {}
    for ply, row in rows.items():
        found = games.explanation(conn, settings, facts, ply, row, "missing")
        if found["status"] == "ok" and found["text"]:
            texts[ply] = found["text"]
    return texts


def anki(conn: sqlite3.Connection, profile_id: int, settings: Settings, language: str) -> str:
    """A tab-separated Anki import file: one Basic card per mistake item whose best move differs from the played
    one. The front holds the position, the side to move and a Lichess analysis link; the back the answer."""
    cards = [item for item in items(conn, profile_id)
             if item["best_uci"] and item["best_san"] and item["fen_before"] and item["best_uci"] != item["uci"]]
    wanted: dict[int, set[int]] = {}
    for item in cards:
        if item["quality"] in dictionary.QUALITY_ORDER:
            wanted.setdefault(item["game_id"], set()).add(item["ply"])
    explained = {game_id: _explanations(conn, settings, game_id, plies) for game_id, plies in wanted.items()}
    lines = ["#separator:tab", "#html:true", "#notetype:Basic", f"#deck:{ANKI_DECK}", "#columns:Front\tBack"]
    for item in cards:
        fen = item["fen_before"]
        side = "white" if fen.split()[1] == "w" else "black"
        link = LICHESS_ANALYSIS + fen.replace(" ", "_")
        front = "<br>".join([
            _one_line(fen),
            _one_line(t(f"export.anki.to_move.{side}", language)),
            f'<a href="{html.escape(link)}">{_one_line(link)}</a>',
            _one_line(t("export.anki.prompt", language)),
        ])
        back_parts = [
            f"{_one_line(t('export.anki.best', language))}: {_one_line(item['best_san'])}",
            f"{_one_line(t('export.anki.played', language))}: {_one_line(item['san'] or '')}",
            f"{_one_line(t('export.anki.drop', language))}: {_one_line(_drop(item['win_drop']))}",
            _one_line(", ".join(t(f"category.{c['key']}", language) for c in item["categories"])),
        ]
        if item["url"]:
            back_parts.append(f'<a href="{html.escape(item["url"])}">{_one_line(item["url"])}</a>')
        text = explained.get(item["game_id"], {}).get(item["ply"])
        if text:
            back_parts.append(_one_line(text))
        lines.append(f"{front}\t{'<br>'.join(back_parts)}")
    return "\n".join(lines) + "\n"


# The PGN colour letter of each colour of the player's own board marks.
MARK_LETTERS = {"primary": "Y", "alert": "R", "info": "B", "extra": "G"}


def _add_user_marks(node: chess.pgn.GameNode, marks: list[dict[str, str]],
                    engine: set[tuple[str, str, str]]) -> None:
    """Append the player's marks of the node's position to its comment as `[%cal …]` and `[%csl …]`, after the
    engine's; a mark equal to one of the engine's `(letter, orig, dest)` is not written again."""
    arrows, circles = [], []
    for mark in marks:
        letter = MARK_LETTERS[mark["colour"]]
        if (letter, mark["orig"], mark["dest"]) in engine:
            continue
        if mark["kind"] == "arrow":
            arrows.append(f"{letter}{mark['orig']}{mark['dest']}")
        else:
            circles.append(f"{letter}{mark['orig']}")
    added = " ".join(([f"[%cal {','.join(arrows)}]"] if arrows else []) +
                     ([f"[%csl {','.join(circles)}]"] if circles else []))
    if added:
        node.comment = f"{node.comment} {added}" if node.comment else added


def pgn(conn: sqlite3.Connection, profile_id: int, settings: Settings) -> str:
    """Every analysed game of the profile, oldest first, with its original headers and comments; each player move
    with a quality gets its NAG, a comment with the quality and the win% drop and, when the best move differs,
    a green arrow for it and a red square on the played move's target. The player's own board marks of each
    position follow as their own `[%cal]`/`[%csl]` group (position 0 in the game's first comment)."""
    language = settings.get("ui.language")
    texts = []
    for game_id, color, stored in conn.execute(
            "SELECT id, color, pgn FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL"
            " ORDER BY played_at, id", (profile_id,)).fetchall():
        game = chess.pgn.read_game(io.StringIO(stored or ""))
        if game is None:
            continue
        rated = {row[0]: row[1:] for row in conn.execute(
            "SELECT ply, color, uci, best_move_uci, win_drop, quality FROM moves WHERE game_id = ?",
            (game_id,)).fetchall()}
        marks = annotations.marks_of(conn, game_id)
        _add_user_marks(game, marks.get(0, []), set())
        for ply, node in enumerate(game.mainline(), start=1):
            engine: set[tuple[str, str, str]] = set()
            row = rated.get(ply)
            if row is not None and row[0] == color and row[4] in NAGS:
                _, uci, best_uci, drop, quality = row
                node.nags.add(NAGS[quality])
                added = t(f"game.quality.{quality}", language)
                if drop is not None:
                    added += f" −{drop:.1f} win%"
                if best_uci and best_uci != uci and len(best_uci) >= 4:
                    target = node.move.uci()[2:4]
                    added += f" [%cal G{best_uci[:4]}] [%csl R{target}]"
                    engine = {("G", best_uci[:2], best_uci[2:4]), ("R", target, target)}
                node.comment = f"{node.comment} {added}" if node.comment else added
            _add_user_marks(node, marks.get(ply, []), engine)
        exporter = chess.pgn.StringExporter(headers=True, variations=True, comments=True)
        texts.append(game.accept(exporter))
    return "\n\n".join(texts) + ("\n" if texts else "")


def mistakes_csv(conn: sqlite3.Connection, profile_id: int, settings: Settings) -> str:
    """The explorer's unfiltered all-time items as UTF-8 CSV with a byte-order mark."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for item in items(conn, profile_id):
        writer.writerow([
            item["played_at"] or "", item["opponent_name"] or "", item["time_class"] or "", item["color"] or "",
            item["move"] or "", item["san"] or "", item["best_san"] or "", _drop(item["win_drop"]),
            _drop(item["time_spent"]), item["quality"] or "", ";".join(c["key"] for c in item["categories"]),
            item["phase"] or "", item["fen_before"] or "", item["url"] or "",
        ])
    return "﻿" + out.getvalue()


def _rows(conn: sqlite3.Connection, sql: str, params: tuple) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _decoded(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return text


def profile_json(conn: sqlite3.Connection, profile_id: int, settings: Settings) -> str:
    """The account's games (columns, PGN, moves, mistakes, notes, board marks) and drills as JSON; no setting is
    included."""
    source, username = conn.execute("SELECT source, username FROM profiles WHERE id = ?", (profile_id,)).fetchone()
    exported = []
    for game in _rows(conn, "SELECT * FROM games WHERE profile_id = ? ORDER BY played_at, id", (profile_id,)):
        game_id = game["id"]
        game["moves"] = _rows(conn, "SELECT * FROM moves WHERE game_id = ? ORDER BY ply", (game_id,))
        found = _rows(conn, "SELECT * FROM mistakes WHERE game_id = ? ORDER BY ply, id", (game_id,))
        for mistake in found:
            mistake["details"] = _decoded(mistake.pop("details_json"))
        game["mistakes"] = found
        game["notes"] = _rows(conn, "SELECT * FROM notes WHERE game_id = ? ORDER BY ply", (game_id,))
        game["annotations"] = _rows(conn, "SELECT * FROM annotations WHERE game_id = ?"
                                          " ORDER BY ply, kind, orig, dest", (game_id,))
        exported.append(game)
    drills = _rows(conn, "SELECT d.* FROM drills d JOIN games g ON g.id = d.game_id WHERE g.profile_id = ?"
                         " ORDER BY d.id", (profile_id,))
    data = {
        "format": "chess-coach-profile", "version": 1, "app_version": chess_coach.__version__,
        "exported_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "profile": {"source": source, "username": username}, "games": exported, "drills": drills,
    }
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


@dataclass(frozen=True)
class Kind:
    render: Callable[[sqlite3.Connection, int, Settings], str]
    extension: str
    media_type: str


KINDS: dict[str, Kind] = {
    "anki": Kind(lambda conn, profile_id, settings: anki(conn, profile_id, settings, settings.get("ui.language")),
                 "txt", "text/plain"),
    "pgn": Kind(pgn, "pgn", "application/x-chess-pgn"),
    "csv": Kind(mistakes_csv, "csv", "text/csv"),
    "json": Kind(profile_json, "json", "application/json"),
}


def file_name(kind: str, profile: Profile, today: dt.date) -> str:
    """`chess-coach-<kind>-<source>-<nick>-<YYYY-MM-DD>.<ext>`, the nick reduced to letters, digits, _ and -."""
    nick = _UNSAFE_NICK.sub("_", profile.username)
    return f"chess-coach-{kind}-{profile.source}-{nick}-{today.isoformat()}.{KINDS[kind].extension}"
