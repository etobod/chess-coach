"""One explanation of a player's mistake, written by Claude from the engine's facts only (B-35 item 6).

The dossier holds facts and nothing else; the text that comes back is checked against it
(`check`), asked for again when it names a square, move or piece the dossier lacks, and
stored under a hash of everything that shaped it, so the same input is never paid for twice.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any, Callable, Mapping

import chess

from chess_coach import i18n
from chess_coach.ai import spend
from chess_coach.ai.client import Answer
from chess_coach.lenses.facts import GameFacts
from chess_coach.settings import Settings

# Raise when the prompt, the schema or the dossier's shape changes: stored texts then count as stale.
# `motifs` is kept out of the dossier on purpose (`_GENERIC_DETAILS`): putting it in would re-request
# every stored explanation.
PROMPT_VERSION = 1

# Keys of a mistakes row's details the dossier gives elsewhere, or must not give (the players' ratings,
# the motif tags).
_GENERIC_DETAILS = ("win_drop", "phase", "player_rating", "opponent_rating", "best_line", "reply_line", "motifs")

SYSTEM_PROMPT = """You explain one chess mistake to the player who made it.
You get a dossier of facts from a chess engine and the mistake's category from fixed rules.
Explain only these facts. Never evaluate a position or calculate a line yourself, and never add a move, \
square or piece the dossier does not give.
Write 2 to 4 short sentences in {language}, addressed to the player.
Quote moves exactly as the dossier writes them, in English algebraic notation (for example Nf3, exd5); \
never translate the piece letters.
Answer with JSON: "category" is the category key you were given, "explanation" is your text."""

_LANGUAGE_NAMES = {"en": "English", "pl": "Polish"}

_FOLLOW_UP_PROBLEMS = ("Your explanation names facts that are not in the dossier:\n{problems}\n"
                       "Write it again using only the dossier's facts.")
_FOLLOW_UP_SHORTER = "Your answer was cut off. Write a shorter explanation, 2 to 4 sentences."
_FOLLOW_UP_INVALID = "Your answer was not the requested JSON. Answer again with the JSON object only."

# Piece names of the "<piece> on <square>" claims, by language; Polish with its case forms.
PIECE_WORDS: dict[str, dict[int, str]] = {
    "en": {chess.KING: r"kings?", chess.QUEEN: r"queens?", chess.ROOK: r"rooks?", chess.BISHOP: r"bishops?",
           chess.KNIGHT: r"knights?", chess.PAWN: r"pawns?"},
    "pl": {chess.KING: r"kr[óo]l(?:a|em|owi|u)?", chess.QUEEN: r"hetman(?:a|em|owi|ie)?",
           chess.ROOK: r"wie[żz](?:a|y|ę|ą|e|om|ami)?", chess.BISHOP: r"go(?:niec|ńc(?:a|em|owi|u|e|ów|ami))",
           chess.KNIGHT: r"skocz(?:ek|ka|kiem|kowi|ku|ki|ków|kami)", chess.PAWN: r"pion(?:a|em|owi|ie|y|ów|ek|ka|kiem|ki)?"},
}
_ON = {"en": r"on", "pl": r"na"}
# The piece letters a move may be written with: English SAN, and for Polish also the translated letters,
# so a translated move counts as a move and fails the check.
_PIECE_LETTERS = {"en": "KQRBN", "pl": "KQRBNHWGS"}
_SQUARE = re.compile(r"(?<![A-Za-z0-9])([a-h][1-8])(?![0-9A-Za-z])")


def _san_pattern(letters: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![\w-])(?:O-O-O|O-O|"
        rf"[{letters}][a-h]?[1-8]?x?[a-h][1-8](?:=[{letters}])?|"
        rf"[a-h]x[a-h][1-8](?:=[{letters}])?|[a-h][1-8]=[{letters}])[+#]?(?![\w-])"
    )


_SAN = {language: _san_pattern(letters) for language, letters in _PIECE_LETTERS.items()}


def _san_line(board: chess.Board, ucis: list[str]) -> list[str]:
    """`ucis` played from `board` (a copy), in SAN; stops at the first move that is not legal there."""
    board = board.copy()
    line = []
    for uci in ucis:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            break
        if move not in board.legal_moves:
            break
        line.append(board.san(move))
        board.push(move)
    return line


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(float(value), 1)


def _lens_details(details: Mapping[str, Any], after: chess.Board) -> dict[str, Any]:
    """The lens's own details, with its UCI moves (all played from the position after the move) in SAN."""
    kept: dict[str, Any] = {}
    for key, value in details.items():
        if key in _GENERIC_DETAILS:
            continue
        if key == "recapture" and isinstance(value, str):
            line = _san_line(after, [value])
            kept[key] = line[0] if line else None
        elif key == "line" and isinstance(value, list):
            kept[key] = _san_line(after, [str(uci) for uci in value])
        else:
            kept[key] = value
    return kept


# The columns of `SELECT * FROM mistakes`.
MISTAKE_COLUMNS = ("id", "game_id", "ply", "lens", "category", "severity", "details_json")


def mistake(row: Mapping[str, Any] | tuple) -> dict[str, Any]:
    """A mistakes row as a dict with parsed `details`: from `SELECT * FROM mistakes`, or a dict as `choose` gives."""
    data = dict(row) if isinstance(row, Mapping) else dict(zip(MISTAKE_COLUMNS, row))
    details = data.get("details", data.get("details_json")) or {}
    data["details"] = json.loads(details) if isinstance(details, str) else dict(details)
    return data


def dossier(facts: GameFacts, ply: int, mistake_row: Mapping[str, Any] | tuple) -> dict[str, Any]:
    """The facts of the player's move `ply` and its mistakes row; no URL, no names, no ratings."""
    move = facts.by_ply()[ply]
    before = move.board_before()
    after = move.board_after()
    mistake_row = mistake(mistake_row)
    details = mistake_row["details"]
    best = _san_line(before, [move.best_move_uci]) if move.best_move_uci else []
    category = mistake_row["category"]
    return {
        "player_color": move.color,
        "move_number": move.move_number,
        "fen_before": before.fen(),
        "fen_after": after.fen(),
        "played_move": before.san(chess.Move.from_uci(move.uci)),
        "best_move": best[0] if best else None,
        "best_line": _san_line(before, move.best_line),
        "reply_line": _san_line(after, move.reply_line),
        "win_percent_before": _rounded(move.win_before),
        "win_percent_after": _rounded(move.win_after),
        "win_percent_drop": _rounded(move.win_drop),
        "time_spent_seconds": move.time_spent,
        "phase": move.phase,
        "quality": move.quality,
        "category": category,
        "category_name": i18n.t(f"category.{category}", "en"),
        "lens_details": _lens_details(details, after),
    }


def language(settings: Settings) -> str:
    """The language explanations are written in: `ui` follows the interface language."""
    chosen = settings.get("ai.explanation_language")
    return settings.get("ui.language") if chosen == "ui" else chosen


def input_hash(dossier: Mapping[str, Any], prompt_version: int, model: str, language: str) -> str:
    """SHA-256 of the canonical JSON of everything that shapes an explanation."""
    payload = {"dossier": dossier, "prompt_version": prompt_version, "model": model, "language": language}
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def schema(category: str) -> dict[str, Any]:
    """The answer's JSON schema; the category is fixed to the rule's (D-10)."""
    return {
        "type": "object",
        "properties": {"category": {"type": "string", "enum": [category]}, "explanation": {"type": "string"}},
        "required": ["category", "explanation"],
        "additionalProperties": False,
    }


def system_prompt(language: str) -> str:
    return SYSTEM_PROMPT.format(language=_LANGUAGE_NAMES.get(language, "English"))


def user_message(dossier: Mapping[str, Any]) -> str:
    return "Dossier:\n" + json.dumps(dossier, ensure_ascii=False, indent=2)


def _plain(san: str) -> str:
    return san.rstrip("+#")


def _moves(dossier: Mapping[str, Any]) -> list[tuple[chess.Board, list[str]]]:
    """Each SAN line of the dossier with the position it is played from."""
    before = chess.Board(dossier["fen_before"])
    after = chess.Board(dossier["fen_after"])
    lines = [(before, [dossier["played_move"]]), (before, list(dossier.get("best_line") or [])),
             (after, list(dossier.get("reply_line") or []))]
    if dossier.get("best_move"):
        lines.append((before, [dossier["best_move"]]))
    details = dossier.get("lens_details") or {}
    if isinstance(details.get("line"), list):
        lines.append((after, list(details["line"])))
    if isinstance(details.get("recapture"), str):
        lines.append((after, [details["recapture"]]))
    # The repertoire's moves in the position of the played move, each a line of its own.
    for san in details.get("repertoire_moves") or []:
        if isinstance(san, str):
            lines.append((before, [san]))
    return lines


def _known(dossier: Mapping[str, Any]) -> tuple[set[str], set[str], set[tuple[int, int]]]:
    """The squares, the moves (SAN without check marks) and the (square, piece type) pairs the dossier names.

    The pieces are those of every position it gives: before and after the move, and along each line.
    """
    squares: set[str] = set()
    moves: set[str] = set()
    pieces: set[tuple[int, int]] = set()

    def position(board: chess.Board) -> None:
        for square, piece in board.piece_map().items():
            squares.add(chess.square_name(square))
            pieces.add((square, piece.piece_type))

    position(chess.Board(dossier["fen_before"]))
    position(chess.Board(dossier["fen_after"]))
    for start, line in _moves(dossier):
        board = start.copy()
        for san in line:
            moves.add(_plain(san))
            try:
                move = board.parse_san(san)
            except ValueError:
                break
            squares.update((chess.square_name(move.from_square), chess.square_name(move.to_square)))
            board.push(move)
            position(board)
    return squares, moves, pieces


def check(text: str, dossier: Mapping[str, Any], language: str) -> list[str]:
    """The text's problems: squares, moves and "<piece> on <square>" claims the dossier does not hold."""
    return problems(text, language, *_known(dossier))


def problems(text: str, language: str, squares: set[str], moves: set[str],
             pieces: set[tuple[int, int]]) -> list[str]:
    """The text's squares, moves and "<piece> on <square>" claims missing from the known ones."""
    language = language if language in PIECE_WORDS else "en"
    found: list[str] = []
    for match in _SAN[language].finditer(text):
        token = match.group(0)
        if _plain(token) not in moves:
            found.append(f"move {token} is not in the dossier")
    for match in _SQUARE.finditer(text):
        square = match.group(1)
        if square not in squares:
            found.append(f"square {square} is not in the dossier")
    for piece_type, word in PIECE_WORDS[language].items():
        claim = re.compile(rf"\b({word})\s+{_ON[language]}\s+([a-h][1-8])\b", re.IGNORECASE)
        for match in claim.finditer(text):
            if (chess.parse_square(match.group(2)), piece_type) not in pieces:
                found.append(f"{match.group(1)} on {match.group(2)} does not match the position")
    return list(dict.fromkeys(found))


# The tables of stored texts, with their columns and the columns that name a text's owner.
_TABLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "explanations": (("id", "input_hash", "game_id", "ply", "category", "language", "model", "prompt_version",
                      "status", "text", "created_at"), ("game_id", "ply")),
    "note_reviews": (("id", "input_hash", "game_id", "ply", "category", "agrees", "language", "model",
                      "prompt_version", "status", "text", "created_at"), ("game_id", "ply")),
    "drill_ideas": (("id", "drill_id", "input_hash", "language", "model", "prompt_version", "status", "text",
                     "created_at"), ("drill_id",)),
}


def stored_any(conn: sqlite3.Connection, table: str, owner: Mapping[str, Any], dossier: Mapping[str, Any],
               prompt_version: int, model: str, language: str) -> dict[str, Any] | None:
    """The stored text of this input under any model and language (D-16), as a dict, or None.

    The lookup ignores the model and the language: a text written under another one still counts, so a
    change of either buys nothing again. It still matches the dossier and the prompt version. The lookup is by
    input whoever owns the row: `input_hash` is unique across owners, and two owners with the same dossier (a
    repeated opening mistake, games without clocks) share one text. The pairs are tried in order: the current
    pair, then the pairs the owner (`{"game_id": .., "ply": ..}` or `{"drill_id": ..}`) has rows under, then
    every other pair of the table; within each, the current language first, then newest first. The row keeps
    the model and language it was written under.
    """
    columns, owner_columns = _TABLES[table]
    if set(owner) != set(owner_columns):
        raise ValueError(f"{table} is owned by {owner_columns}, not {tuple(owner)}")
    select = f"SELECT {', '.join(columns)} FROM {table} WHERE input_hash = ?"
    row = conn.execute(select, (input_hash(dossier, prompt_version, model, language),)).fetchone()
    if row is not None:
        return dict(zip(columns, row))
    where = " AND ".join(f"{column} = ?" for column in owner_columns)
    values = tuple(owner[column] for column in owner_columns)
    pairs = conn.execute(
        f"SELECT model, language, MAX(created_at), MAX(CASE WHEN {where} THEN 1 ELSE 0 END) FROM {table}"
        " WHERE prompt_version = ? GROUP BY model, language", (*values, prompt_version)).fetchall()
    pairs.sort(key=lambda pair: pair[2] or "", reverse=True)
    pairs.sort(key=lambda pair: (0 if pair[3] else 1, 0 if pair[1] == language else 1))
    for pair_model, pair_language, _, _ in pairs:
        if (pair_model, pair_language) == (model, language):
            continue
        row = conn.execute(select, (input_hash(dossier, prompt_version, pair_model, pair_language),)).fetchone()
        if row is not None:
            return dict(zip(columns, row))
    return None


def _stored(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, input_hash, game_id, ply, category, language, model, prompt_version, status, text, created_at"
        " FROM explanations WHERE input_hash = ?", (key,)).fetchone()
    if row is None:
        return None
    names = ("id", "input_hash", "game_id", "ply", "category", "language", "model", "prompt_version", "status",
             "text", "created_at")
    return dict(zip(names, row))


def _follow_up(answer: Answer, found: list[str]) -> str:
    if answer.status == "truncated":
        return _FOLLOW_UP_SHORTER
    if found:
        return _FOLLOW_UP_PROBLEMS.format(problems="\n".join(f"- {problem}" for problem in found))
    return _FOLLOW_UP_INVALID


def ask_checked(conn: sqlite3.Connection, client: Any, settings: Settings, system: str,
                answer_schema: dict[str, Any], facts_of_move: Mapping[str, Any], game_id: int, ply: int,
                problems_of: Callable[[str], list[str]]) -> tuple[str, dict[str, Any] | None]:
    """Ask for an answer whose "explanation" `problems_of` finds no problem in, re-asking up to `ai.reask_count`.

    Gives `("ok", data)` with the trimmed explanation, `("failed_check", None)` or `("refused", None)`.
    Every call's spend is recorded, re-asks included. An `AiError` records nothing and propagates.
    """
    messages: list[dict[str, Any]] = [{"role": "user", "content": user_message(facts_of_move)}]
    for _ in range(int(settings.get("ai.reask_count")) + 1):
        answer = client.ask(system, list(messages), answer_schema)
        spend.record(conn, answer.usage, answer.cost_usd, answer.model, game_id, ply)
        conn.commit()
        if answer.status == "refused":
            return "refused", None
        found: list[str] = []
        if answer.status == "ok" and answer.data is not None:
            candidate = answer.data.get("explanation")
            if isinstance(candidate, str) and candidate.strip():
                found = problems_of(candidate)
                if not found:
                    return "ok", {**answer.data, "explanation": candidate.strip()}
            else:
                found = ["the explanation is empty"]
        messages.append({"role": "assistant", "content": answer.text or "(no answer)"})
        messages.append({"role": "user", "content": _follow_up(answer, found)})
    return "failed_check", None


def explain_one(conn: sqlite3.Connection, client: Any, settings: Settings, facts: GameFacts,
                row: Mapping[str, Any] | tuple, language: str) -> dict[str, Any]:
    """The stored explanation of a mistakes row: from the cache, or asked for and stored.

    The cache lookup ignores the model and the language (`stored_any`, D-16); a new text is stored under the
    current ones. Every call's spend is recorded, re-asks included. An `AiError` stores nothing and propagates.
    """
    row = mistake(row)
    ply = int(row["ply"])
    facts_of_move = dossier(facts, ply, row)
    model = settings.get("ai.model")
    key = input_hash(facts_of_move, PROMPT_VERSION, model, language)
    cached = stored_any(conn, "explanations", {"game_id": facts.game_id, "ply": ply}, facts_of_move, PROMPT_VERSION,
                        model, language)
    if cached is not None:
        return cached

    status, data = ask_checked(conn, client, settings, system_prompt(language), schema(row["category"]),
                               facts_of_move, facts.game_id, ply,
                               lambda candidate: check(candidate, facts_of_move, language))
    text = data["explanation"] if data is not None else None
    conn.execute(
        "INSERT INTO explanations (input_hash, game_id, ply, category, language, model, prompt_version, status, text)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, facts.game_id, ply, row["category"], language, model, PROMPT_VERSION, status, text),
    )
    conn.commit()
    return _stored(conn, key) or {}
