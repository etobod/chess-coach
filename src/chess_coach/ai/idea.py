"""The idea of a drill's best move, written by Claude from the drill's stored engine line only (B-12, D-10).

The dossier holds engine facts and nothing else: the position, the best move, the drill's own stored line
from it (the line its answer comes from), the opponent's reply, the win% figures, the phase and the missed
motifs. The text is checked like a mistake explanation (`explain.problems`): a move, square or
"<piece> on <square>" claim outside the position and that line fails the check. One text per input is
stored in `drill_ideas` and reused (B-13).
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

import chess

from chess_coach import drills, notes
from chess_coach.ai import explain, spend
from chess_coach.lenses import motifs
from chess_coach.lenses.facts import build_facts
from chess_coach.settings import Settings

# Raise when the prompt, the schema or the dossier's shape changes: stored texts then count as stale.
PROMPT_VERSION = 1

SYSTEM_PROMPT = """You explain the idea of the best move in one chess position to a young player.
You get a dossier of facts from a chess engine: the position, the best move, the engine's best line \
starting with it, the opponent's best reply, the player's winning chances, the game phase and the \
patterns the player missed in the game.
Explain only these facts. Never evaluate a position or calculate a line yourself, and never add a move, \
square or piece the dossier does not give.
Write in {language} for a young player: short, simple sentences and no jargon; when you use a chess \
word, explain it in a few words.
Write three short parts: what the best move does right now (a threat, a defence or winning material), \
the opponent's best reply, and the plan for the next 2 or 3 moves of the line.
Quote moves exactly as the dossier writes them, in English algebraic notation (for example Nf3, exd5); \
never translate the piece letters.
Answer with JSON: "explanation" is your text."""

_COLUMNS = ("id", "drill_id", "input_hash", "language", "model", "prompt_version", "status", "text", "created_at")


def drill_line(conn: sqlite3.Connection, drill: Mapping[str, Any]) -> list[str]:
    """The drill's stored engine line (UCI) that starts with its best move: the line of the search its
    answer comes from (`drills.stored_lines`); `[best_move_uci]` when none matches."""
    best = str(drill["best_move_uci"])
    stored = drills.stored_lines(conn, drill["fen"])
    for line in (stored or {}).get("lines") or []:
        if line and line[0] == best:
            return [str(uci) for uci in line]
    return [best]


def _mistake_motifs(conn: sqlite3.Connection, game_id: int, ply: int) -> list[str]:
    row = conn.execute(
        "SELECT details_json FROM mistakes WHERE game_id = ? AND ply = ? AND category IS NOT NULL ORDER BY id LIMIT 1",
        (game_id, ply)).fetchone()
    return list(motifs.from_details(row[0] if row else None)["missed"])


def dossier(conn: sqlite3.Connection, settings: Settings, drill: Mapping[str, Any]) -> dict[str, Any]:
    """The engine facts of the drill's position; no names, ratings, URLs or the player's note."""
    board = chess.Board(drill["fen"])
    line = explain._san_line(board, drill_line(conn, drill))
    game_id, ply = int(drill["game_id"]), int(drill["ply"])
    move = None
    engine_key = notes.engine_key(conn, game_id)
    if engine_key is not None:
        move = build_facts(conn, game_id, settings, engine_key).by_ply().get(ply)
    return {
        "player_color": "white" if board.turn == chess.WHITE else "black",
        "move_number": board.fullmove_number,
        "fen_before": board.fen(),
        "best_move": line[0] if line else None,
        "best_line": line,
        "reply": line[1] if len(line) > 1 else None,
        "win_percent_before": explain._rounded(move.win_before) if move is not None else None,
        "win_percent_drop": explain._rounded(move.win_drop) if move is not None else None,
        "phase": move.phase if move is not None else None,
        "motifs": _mistake_motifs(conn, game_id, ply),
    }


def schema() -> dict[str, Any]:
    """The answer's JSON schema: the text alone, no category (the idea is not a mistake)."""
    return {
        "type": "object",
        "properties": {"explanation": {"type": "string"}},
        "required": ["explanation"],
        "additionalProperties": False,
    }


def system_prompt(language: str) -> str:
    return SYSTEM_PROMPT.format(language=explain._LANGUAGE_NAMES.get(language, "English"))


def _known(facts: Mapping[str, Any]) -> tuple[set[str], set[str], set[tuple[int, int]]]:
    """The squares, moves and (square, piece type) pairs of the position and along the best line."""
    squares: set[str] = set()
    moves: set[str] = set()
    pieces: set[tuple[int, int]] = set()

    def position(board: chess.Board) -> None:
        for square, piece in board.piece_map().items():
            squares.add(chess.square_name(square))
            pieces.add((square, piece.piece_type))

    board = chess.Board(facts["fen_before"])
    position(board)
    for san in facts.get("best_line") or []:
        moves.add(explain._plain(san))
        try:
            move = board.parse_san(san)
        except ValueError:
            break
        squares.update((chess.square_name(move.from_square), chess.square_name(move.to_square)))
        board.push(move)
        position(board)
    return squares, moves, pieces


def check(text: str, facts: Mapping[str, Any], language: str) -> list[str]:
    """The text's moves, squares and "<piece> on <square>" claims outside the position and the best line."""
    return explain.problems(text, language, *_known(facts))


def stored(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    """The stored idea of input hash `key`, or None."""
    row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM drill_ideas WHERE input_hash = ?", (key,)).fetchone()
    return None if row is None else dict(zip(_COLUMNS, row))


def input_key(conn: sqlite3.Connection, settings: Settings, drill: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """The cache key of the drill's idea under the current model and language, with its dossier."""
    facts = dossier(conn, settings, drill)
    key = explain.input_hash(facts, PROMPT_VERSION, settings.get("ai.model"), explain.language(settings))
    return key, facts


def idea_status(conn: sqlite3.Connection, settings: Settings, drill: Mapping[str, Any]) -> str | None:
    """Why no call is made: `no_key`, `budget` (the action Stop with the budget reached) or `no_line`
    (no reply or plan to explain); None when the idea may be asked for."""
    if not settings.get("ai.api_key"):
        return "no_key"
    if spend.budget_blocks(conn, settings):
        return "budget"
    if len(drill_line(conn, drill)) < 2:
        return "no_line"
    return None


def idea_one(conn: sqlite3.Connection, client: Any, settings: Settings, drill: Mapping[str, Any]) -> dict[str, Any]:
    """`{"status", "text"}` of the drill's idea: the stored row with no call, else asked for and stored.

    A stored `failed_check` or `refused` row is returned as such, never asked again. Every call's spend is
    recorded (`explain.ask_checked`). An `AiError` stores nothing and propagates.
    """
    key, facts = input_key(conn, settings, drill)
    cached = stored(conn, key)
    if cached is not None:
        return {"status": cached["status"], "text": cached["text"]}
    language = explain.language(settings)
    status, data = explain.ask_checked(conn, client, settings, system_prompt(language), schema(), facts,
                                       int(drill["game_id"]), int(drill["ply"]),
                                       lambda candidate: check(candidate, facts, language))
    text = data["explanation"] if data is not None else None
    # Two quick answers to one drill may both ask; the second store is ignored.
    conn.execute(
        "INSERT OR IGNORE INTO drill_ideas (drill_id, input_hash, language, model, prompt_version, status, text,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
        (int(drill["id"]), key, language, settings.get("ai.model"), PROMPT_VERSION, status, text),
    )
    conn.commit()
    row = stored(conn, key) or {"status": status, "text": text}
    return {"status": row["status"], "text": row["text"]}
