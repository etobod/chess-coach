"""The coach review of one plan note, written by Claude from the engine's facts and the note only (D-10).

The answer gives a plan category (`aimless_plan`, `ignoring_opponent_plan`, or `none` for a sound
plan), whether the plan agrees with the engine, and a short text. The text is checked like an
explanation (`explain.check`); the note's own squares and moves also count as known, but a
"<piece> on <square>" claim must match a position of the dossier, never the note.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

import chess

from chess_coach.ai import explain
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.lenses.key_moments import key_moments
from chess_coach.settings import Settings

# Raise when the prompt, the schema or the dossier's shape changes: stored reviews then count as stale.
PROMPT_VERSION = 1

CATEGORIES = ("aimless_plan", "ignoring_opponent_plan", "none")

SYSTEM_PROMPT = """You review the plan a chess player wrote down at one key moment of their game.
You get a dossier of facts from a chess engine: the move played, the engine's best move and line, \
the opponent's reply line, the player's winning chances before and after, and how the chances went \
over the last moves (the trend). You also get the player's note with their plan.
Compare the plan with the engine's facts only. Never evaluate a position or calculate a line yourself, \
and never add a move, square or piece that neither the dossier nor the note gives.
Choose "category":
- "ignoring_opponent_plan" when the opponent's reply line or a falling trend shows a threat the plan did not address;
- "aimless_plan" when the plan names no goal that the engine's best line supports;
- "none" otherwise.
Set "agrees" to true when the plan points the same way as the engine's best line, else false.
Write 2 to 4 short sentences in {language}, addressed to the player, in "explanation".
Quote moves exactly as the dossier writes them, in English algebraic notation (for example Nf3, exd5); \
never translate the piece letters."""

_COLUMNS = ("id", "input_hash", "game_id", "ply", "category", "agrees", "language", "model", "prompt_version",
            "status", "text", "created_at")


def _player_win(move: PlyFacts) -> float | None:
    """The player's win% after the move, whoever made it."""
    if move.win_after is None:
        return None
    return explain._rounded(move.win_after if move.is_player else 100.0 - move.win_after)


def dossier(facts: GameFacts, ply: int, note: str, settings: Settings) -> dict[str, Any]:
    """The facts of the player's move `ply`, the trend up to it and the note; no URL, names or ratings."""
    move = facts.by_ply()[ply]
    before = move.board_before()
    after = move.board_after()
    best = explain._san_line(before, [move.best_move_uci]) if move.best_move_uci else []
    kinds = {moment["ply"]: moment["kind"] for moment in key_moments(facts, settings)}
    earlier = [entry for entry in facts.plies if entry.ply <= ply]
    trend = [{
        "ply": entry.ply,
        "color": entry.color,
        "fen_before": entry.fen_before,
        "move": entry.board_before().san(chess.Move.from_uci(entry.uci)),
        "player_win_percent_after": _player_win(entry),
    } for entry in earlier[-int(settings.get("notes.trend_plies")):]]
    return {
        "player_color": move.color,
        "move_number": move.move_number,
        "fen_before": before.fen(),
        "fen_after": after.fen(),
        "played_move": before.san(chess.Move.from_uci(move.uci)),
        "best_move": best[0] if best else None,
        "best_line": explain._san_line(before, move.best_line),
        "reply_line": explain._san_line(after, move.reply_line),
        "win_percent_before": explain._rounded(move.win_before),
        "win_percent_after": explain._rounded(move.win_after),
        "win_percent_drop": explain._rounded(move.win_drop),
        "phase": move.phase,
        "quality": move.quality,
        "key_moment": kinds.get(ply),
        "trend": trend,
        "note": note,
    }


def _known(facts_of_note: Mapping[str, Any], language: str) -> tuple[set[str], set[str], set[tuple[int, int]]]:
    """The squares, moves and (square, piece type) pairs the review may name.

    The dossier's own (`explain._known`), the trend's moves, squares and positions, and the note's
    squares and moves; the note adds no pieces.
    """
    squares, moves, pieces = explain._known(facts_of_note)
    for entry in facts_of_note.get("trend") or []:
        board = chess.Board(entry["fen_before"])
        boards = [board.copy()]
        moves.add(explain._plain(entry["move"]))
        try:
            played = board.parse_san(entry["move"])
        except ValueError:
            played = None
        if played is not None:
            squares.update((chess.square_name(played.from_square), chess.square_name(played.to_square)))
            board.push(played)
            boards.append(board)
        for position in boards:
            for square, piece in position.piece_map().items():
                squares.add(chess.square_name(square))
                pieces.add((square, piece.piece_type))
    note = str(facts_of_note.get("note") or "")
    squares.update(match.group(1) for match in explain._SQUARE.finditer(note))
    pattern = explain._SAN.get(language, explain._SAN["en"])
    moves.update(explain._plain(match.group(0)) for match in pattern.finditer(note))
    return squares, moves, pieces


def check(text: str, facts_of_note: Mapping[str, Any], language: str) -> list[str]:
    """The text's squares, moves and "<piece> on <square>" claims that neither the dossier nor the note holds."""
    return explain.problems(text, language, *_known(facts_of_note, language))


def schema() -> dict[str, Any]:
    """The answer's JSON schema: the category is one of the two plan categories or `none` (D-10)."""
    return {
        "type": "object",
        "properties": {
            "category": {"type": "string", "enum": list(CATEGORIES)},
            "agrees": {"type": "boolean"},
            "explanation": {"type": "string"},
        },
        "required": ["category", "agrees", "explanation"],
        "additionalProperties": False,
    }


def system_prompt(language: str) -> str:
    return SYSTEM_PROMPT.format(language=explain._LANGUAGE_NAMES.get(language, "English"))


def stored(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    """The stored review of input hash `key`, or None."""
    row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM note_reviews WHERE input_hash = ?", (key,)).fetchone()
    return None if row is None else dict(zip(_COLUMNS, row))


def review_one(conn: sqlite3.Connection, client: Any, settings: Settings, facts: GameFacts, ply: int, note: str,
               language: str) -> dict[str, Any]:
    """The stored review of the note on ply `ply`: from the cache, or asked for and stored.

    Every call's spend is recorded, re-asks included. An `AiError` stores nothing and propagates.
    """
    facts_of_note = dossier(facts, ply, note, settings)
    model = settings.get("ai.model")
    key = explain.input_hash(facts_of_note, PROMPT_VERSION, model, language)
    cached = stored(conn, key)
    if cached is not None:
        return cached

    status, data = explain.ask_checked(conn, client, settings, system_prompt(language), schema(), facts_of_note,
                                       facts.game_id, ply, lambda candidate: check(candidate, facts_of_note, language))
    category = agrees = text = None
    if data is not None:
        category = data.get("category") if data.get("category") in CATEGORIES else None
        agrees = int(data["agrees"]) if isinstance(data.get("agrees"), bool) else None
        text = data["explanation"]
    conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model, prompt_version,"
        " status, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, facts.game_id, ply, category, agrees, language, model, PROMPT_VERSION, status, text),
    )
    conn.commit()
    return stored(conn, key) or {}
