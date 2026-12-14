"""Games and moves read for display: the games list and one game's view.

No web code here: the pages turn these rows into HTML. Win% values are on
0..100; `win_after` is White's view, `win_drop` the mover's (as stored).
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import Any

import chess

from chess_coach import annotations, notes, winpct
from chess_coach.ai import explain, review, spend
from chess_coach.engine import tablebase
from chess_coach.lenses import motifs
from chess_coach.lenses.facts import GameFacts, build_facts
from chess_coach.lenses.key_moments import key_moments
from chess_coach.settings import Settings

QUALITIES = ("inaccuracy", "mistake", "blunder")
STRENGTHS = ("weaker", "similar", "stronger")
RESULTS = ("win", "draw", "loss")

# The player's own flagged moves per game, one row per game.
_ERRORS = (
    "SELECT m.game_id AS game_id,"
    " SUM(m.quality = 'inaccuracy') AS inaccuracies,"
    " SUM(m.quality = 'mistake') AS mistakes,"
    " SUM(m.quality = 'blunder') AS blunders"
    " FROM moves m JOIN games g ON g.id = m.game_id"
    " WHERE g.profile_id = ? AND m.color = g.color"
    " GROUP BY m.game_id"
)


def _where(profile_id: int, filters: dict[str, Any], band: int) -> tuple[str, list[Any]]:
    clauses = ["g.profile_id = ?"]
    params: list[Any] = [profile_id]
    if filters.get("time_class"):
        clauses.append("g.time_class = ?")
        params.append(filters["time_class"])
    if filters.get("result"):
        clauses.append("g.result = ?")
        params.append(filters["result"])
    if filters.get("opening"):
        clauses.append("g.opening_name = ?")
        params.append(filters["opening"])
    if filters.get("since"):
        clauses.append("g.played_at >= ?")
        params.append(str(filters["since"]))
    strength = filters.get("strength")
    if strength in STRENGTHS:
        clauses.append("g.opponent_rating IS NOT NULL AND g.player_rating IS NOT NULL")
        if strength == "weaker":
            clauses.append("g.opponent_rating < g.player_rating - ?")
        elif strength == "stronger":
            clauses.append("g.opponent_rating > g.player_rating + ?")
        else:
            clauses.append("ABS(g.opponent_rating - g.player_rating) <= ?")
        params.append(band)
    return " AND ".join(clauses), params


def list_games(conn: sqlite3.Connection, profile_id: int, filters: dict[str, Any] | None, page: int,
               page_size: int, band: int | None = None) -> tuple[list[dict[str, Any]], int]:
    """One page of the profile's games, newest first, and the count of all games the filters keep.

    `filters` may hold `time_class`, `result`, `opening` (exact name), `since`
    (an ISO date) and `strength` (`weaker`, `similar`, `stronger`, against
    `band` rating points; default `games.opponent_band`).
    """
    if band is None:
        band = int(Settings.load().get("games.opponent_band"))
    where, params = _where(profile_id, filters or {}, band)
    total = conn.execute(f"SELECT COUNT(*) FROM games g WHERE {where}", params).fetchone()[0]
    page = max(1, int(page))
    rows = conn.execute(
        "SELECT g.id, g.result, g.color, g.opponent_name, g.opponent_rating, g.player_rating,"
        " g.eco, g.opening_name, g.time_class, g.time_control, g.played_at, g.analyzed_at,"
        " (SELECT COUNT(*) FROM moves WHERE game_id = g.id),"
        " COALESCE(e.inaccuracies, 0), COALESCE(e.mistakes, 0), COALESCE(e.blunders, 0)"
        f" FROM games g LEFT JOIN ({_ERRORS}) e ON e.game_id = g.id"
        f" WHERE {where} ORDER BY g.played_at DESC, g.id DESC LIMIT ? OFFSET ?",
        [profile_id, *params, page_size, (page - 1) * page_size],
    ).fetchall()
    games = []
    for row in rows:
        analysed = row[11] is not None
        games.append({
            "id": row[0], "result": row[1], "color": row[2], "opponent_name": row[3],
            "opponent_rating": row[4], "player_rating": row[5], "eco": row[6], "opening_name": row[7],
            "time_class": row[8], "time_control": row[9], "played_at": row[10], "analysed": analysed,
            "moves": (row[12] + 1) // 2,
            "inaccuracies": row[13] if analysed else 0,
            "mistakes": row[14] if analysed else 0,
            "blunders": row[15] if analysed else 0,
        })
    return games, total


def opening_names(conn: sqlite3.Connection, profile_id: int) -> list[str]:
    """The profile's opening names, for the opening filter."""
    rows = conn.execute(
        "SELECT DISTINCT opening_name FROM games WHERE profile_id = ? AND opening_name IS NOT NULL"
        " AND opening_name != '' ORDER BY opening_name",
        (profile_id,),
    ).fetchall()
    return [row[0] for row in rows]


def _fen_key(fen: str) -> str:
    return " ".join(fen.split()[:4])


def _san(board: chess.Board, uci: str | None) -> str | None:
    if not uci:
        return None
    try:
        move = chess.Move.from_uci(uci)
    except ValueError:
        return None
    return board.san(move) if move in board.legal_moves else None


def _line(fen: str, ucis: list[str]) -> dict[str, list[str]] | None:
    """An engine line from `fen`: its moves in SAN and UCI and the FEN after each move."""
    board = chess.Board(fen)
    san, fens, kept = [], [], []
    for uci in ucis:
        text = _san(board, uci)
        if text is None:
            break
        board.push_uci(uci)
        san.append(text)
        kept.append(uci)
        fens.append(board.fen())
    return {"san": san, "uci": kept, "fens": fens} if san else None


def _eval_text(cp: int | None, mate: int | None, board_after: chess.Board, decided: bool = False) -> str | None:
    """`+1.2`, `#3`, `#-2` (White's view); mate 0 (the game is over) from the side that mated.

    `decided`: the tablebase scored the position, so a mate score is only the result, `1-0` or `0-1`.
    """
    if decided and mate:
        return "1-0" if mate > 0 else "0-1"
    if mate is not None:
        if mate == 0:
            if not board_after.is_checkmate():
                return None
            # The side to move is mated, so the other side delivered it.
            return "#" if board_after.turn == chess.BLACK else "#-"
        return f"#{mate}"
    if cp is None:
        return None
    return f"{cp / 100:+.1f}"


def _white_win(cp: int | None, mate: int | None, board_after: chess.Board) -> float | None:
    if mate is not None:
        if mate == 0:
            if not board_after.is_checkmate():
                return None
            return winpct.win_pct(mate=0, mated="white" if board_after.turn == chess.WHITE else "black")
        return winpct.win_pct(mate=mate)
    if cp is None:
        return None
    return winpct.win_pct(cp=cp)


def _positions(conn: sqlite3.Connection, fens: list[str], engine_key: str) -> dict[str, tuple]:
    """The stored engine rows of these positions: fen_key -> (depth, pv lines)."""
    found: dict[str, tuple] = {}
    keys = sorted({_fen_key(fen) for fen in fens})
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        marks = ", ".join("?" for _ in chunk)
        for key, depth, pv in conn.execute(
            f"SELECT fen_key, depth, pv_uci FROM positions WHERE engine_key = ? AND fen_key IN ({marks})",
            [engine_key, *chunk],
        ).fetchall():
            found[key] = (depth, json.loads(pv) if pv else [])
    return found


def _tablebase_won(conn: sqlite3.Connection, boards: list[chess.Board]) -> set[str]:
    """The FENs among `boards` whose evaluation is a tablebase win or loss.

    The tablebase stores mate +-1 only to mark the winner, so such a score is not a mate distance.
    """
    keys = {f"{_fen_key(board.fen())} {board.halfmove_clock}": board.fen() for board in boards}
    found: set[str] = set()
    names = sorted(keys)
    for start in range(0, len(names), 500):
        chunk = names[start:start + 500]
        marks = ", ".join("?" for _ in chunk)
        for (key,) in conn.execute(
            f"SELECT fen_key FROM positions WHERE engine_key = ? AND score_mate IS NOT NULL AND fen_key IN ({marks})",
            [tablebase.ENGINE_KEY, *chunk],
        ).fetchall():
            found.add(keys[key])
    return found


def _profile_name(conn: sqlite3.Connection, profile_id: int) -> tuple[str | None, str | None]:
    row = conn.execute("SELECT username, source FROM profiles WHERE id = ?", (profile_id,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def game_view(conn: sqlite3.Connection, game_id: int, settings: Settings) -> dict[str, Any] | None:
    """The game's header and one entry per ply, from the stored analysis; None for an unknown id."""
    row = conn.execute(
        "SELECT id, profile_id, url, played_at, color, result, termination, time_class, time_control,"
        " rated, player_rating, opponent_name, opponent_rating, eco, opening_name, analyzed_at,"
        " analysis_engine_key FROM games WHERE id = ?",
        (game_id,),
    ).fetchone()
    if row is None:
        return None
    username, source = _profile_name(conn, row[1])
    engine_key = row[16]
    analysed = row[15] is not None and engine_key is not None
    game = {
        "id": row[0], "url": row[2], "played_at": row[3], "color": row[4], "result": row[5],
        "termination": row[6], "time_class": row[7], "time_control": row[8],
        "rated": None if row[9] is None else bool(row[9]), "player_name": username, "source": source,
        "player_rating": row[10], "opponent_name": row[11], "opponent_rating": row[12], "eco": row[13],
        "opening_name": row[14], "analysed": analysed,
        "engine": engine_key.split("|")[0] if analysed else None,
    }
    moves = conn.execute(
        "SELECT ply, color, san, uci, fen_before, time_spent, eval_after_cp, eval_after_mate,"
        " best_move_uci, win_drop, quality FROM moves WHERE game_id = ? ORDER BY ply",
        (game_id,),
    ).fetchall()
    multipv = int(settings.get("engine.multipv"))
    fast_seconds = settings.get("thresholds.fast_move_seconds")
    afters: list[str] = []
    boards: list[chess.Board] = []
    for move in moves:
        board = chess.Board(move[4])
        board.push_uci(move[3])
        boards.append(board)
        afters.append(board.fen())
    decided = _tablebase_won(conn, boards) if analysed else set()
    plies: list[dict[str, Any]] = []
    for (ply, color, san, uci, fen_before, spent, cp, mate, best_uci, drop, quality), board in zip(moves, boards):
        entry: dict[str, Any] = {
            "ply": ply, "color": color, "san": san, "uci": uci, "fen_before": fen_before,
            "fen_after": board.fen(), "capture": "x" in san, "time_spent": spent,
            "fast": spent is not None and spent < fast_seconds,
            "quality": None, "win_drop": None, "win_after": None, "eval": None,
            "best_san": None, "best_uci": None, "lines": [], "depth": None, "explanation": None,
            "key_moment": None, "note": None, "note_review": None,
        }
        if analysed:
            entry.update({
                "quality": quality, "win_drop": drop, "win_after": _white_win(cp, mate, board),
                "eval": _eval_text(cp, mate, board, board.fen() in decided), "best_san": _san(chess.Board(fen_before), best_uci),
                "best_uci": best_uci if _san(chess.Board(fen_before), best_uci) else None,
            })
        plies.append(entry)
    if analysed and plies:
        stored = _positions(conn, [p["fen_before"] for p in plies] + afters, engine_key)
        for entry in plies:
            before = stored.get(_fen_key(entry["fen_before"]))
            if before is not None:
                lines = [_line(entry["fen_before"], pv) for pv in before[1][:multipv]]
                entry["lines"] = [line for line in lines if line is not None]
            after = stored.get(_fen_key(entry["fen_after"]))
            if after is not None:
                entry["depth"] = after[0]
    errors = {quality: 0 for quality in QUALITIES}
    if analysed:
        for entry in plies:
            if entry["color"] == game["color"] and entry["quality"] in errors:
                errors[entry["quality"]] += 1
    game["errors"] = errors
    key_moments: list[dict[str, Any]] = []
    if analysed:
        _explanations(conn, game_id, settings, engine_key, plies, game["color"])
        key_moments = _key_moments(conn, game_id, settings, engine_key, plies)
    return {"game": game, "plies": plies, "key_moments": key_moments,
            "annotations": annotations.marks_of(conn, game_id)}


def _key_moments(conn: sqlite3.Connection, game_id: int, settings: Settings, engine_key: str,
                 plies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The game's key moments in ply order, with each one's stored note; set `key_moment`, `note` and
    `note_review` on its ply.

    A ply with a stored note stays a key moment even when the rule no longer picks it (kind: its quality,
    or `note`), so no note the player wrote is hidden.
    """
    by_ply = {entry["ply"]: entry for entry in plies}
    facts = build_facts(conn, game_id, settings, engine_key)
    current = {moment["ply"]: dict(moment) for moment in key_moments(facts, settings)}
    moments = dict(current)
    stored = notes.notes_of(conn, game_id)
    for ply in stored:
        if ply not in moments and ply in by_ply:
            entry = by_ply[ply]
            moments[ply] = {"ply": ply, "kind": entry["quality"] or "note", "win_drop": entry["win_drop"]}
    why = waiting(conn, settings)
    listed = []
    for ply in sorted(moments):
        if ply not in by_ply:
            continue
        moment = {**moments[ply], "note": stored.get(ply, "")}
        by_ply[ply]["key_moment"] = moment["kind"]
        by_ply[ply]["note"] = moment["note"]
        if moment["note"]:
            by_ply[ply]["note_review"] = _note_review(conn, settings, facts, ply, moment["note"], ply in current,
                                                      why)
        listed.append(moment)
    return listed


def waiting(conn: sqlite3.Connection, settings: Settings) -> str:
    """Why nothing is stored yet for a current input: `no_key`, `budget` or `pending`."""
    if not settings.get("ai.api_key"):
        return "no_key"
    if spend.budget_blocks(conn, settings, dt.datetime.now(dt.timezone.utc)):
        return "budget"
    return "pending"


def _note_review(conn: sqlite3.Connection, settings: Settings, facts: GameFacts, ply: int, text: str,
                 on_key_moment: bool, waiting: str) -> dict[str, Any]:
    """The coach review of a note: the stored `ok` review's category, agreement and text, or a status.

    The status is `not_key_moment` (never reviewed, D-10), the stored row's (`failed_check`, `refused`),
    or, with none stored for the current hash, `waiting`.
    """
    if not on_key_moment:
        return {"status": "not_key_moment"}
    key = explain.input_hash(review.dossier(facts, ply, text, settings), review.PROMPT_VERSION,
                             settings.get("ai.model"), explain.language(settings))
    row = review.stored(conn, key)
    if row is None:
        return {"status": waiting}
    if row["status"] != "ok":
        return {"status": row["status"]}
    return {"status": "ok", "category": row["category"], "agrees": bool(row["agrees"]), "text": row["text"]}


def note_review(conn: sqlite3.Connection, game_id: int, ply: int, text: str,
                settings: Settings) -> dict[str, Any] | None:
    """The review of the note `text` on ply `ply` (`_note_review`); None for an empty note or an unanalysed game."""
    engine_key = notes.engine_key(conn, game_id)
    if not text or engine_key is None:
        return None
    facts = build_facts(conn, game_id, settings, engine_key)
    on_key_moment = ply in {moment["ply"] for moment in key_moments(facts, settings)}
    return _note_review(conn, settings, facts, ply, text, on_key_moment, waiting(conn, settings))


def _explanations(conn: sqlite3.Connection, game_id: int, settings: Settings, engine_key: str,
                  plies: list[dict[str, Any]], player_color: str) -> None:
    """Add `explanation` to each badged player ply with a mistakes row: its category and the stored text or a status;
    and `motifs`, the chips of the row's motif tags.

    The status is the stored row's (`ok`, `failed_check`, `refused`), or, with none stored for the current
    hash, why not yet: `no_key`, `budget` or `pending`.
    """
    flagged = {entry["ply"]: entry for entry in plies
               if entry["color"] == player_color and entry["quality"] in QUALITIES}
    rows = {}
    for row in conn.execute(
        "SELECT id, game_id, ply, lens, category, severity, details_json FROM mistakes"
        " WHERE game_id = ? AND category IS NOT NULL ORDER BY ply, id", (game_id,)
    ).fetchall():
        if row[2] in flagged:
            rows.setdefault(row[2], row)
    if not rows:
        return
    facts = build_facts(conn, game_id, settings, engine_key)
    why = waiting(conn, settings)
    for ply, row in rows.items():
        flagged[ply]["explanation"] = explanation(conn, settings, facts, ply, row, why)
        flagged[ply]["motifs"] = motifs.chips(motifs.from_details(row[6]))


def explanation(conn: sqlite3.Connection, settings: Settings, facts: GameFacts, ply: int, row: tuple,
                why: str) -> dict[str, Any]:
    """`{category, status, text}` of one ply's mistakes row (`SELECT * FROM mistakes` order), from the game's
    facts built once: the stored row's status and text under the current hash, or `why` (`waiting`) without one."""
    mistake = explain.mistake(row)
    key = explain.input_hash(explain.dossier(facts, ply, mistake), explain.PROMPT_VERSION, settings.get("ai.model"),
                             explain.language(settings))
    stored = conn.execute("SELECT status, text FROM explanations WHERE input_hash = ?", (key,)).fetchone()
    status, text = (stored[0], stored[1]) if stored is not None else (why, None)
    return {"category": mistake["category"], "status": status, "text": text if status == "ok" else None}


def stored_explanation(conn: sqlite3.Connection, settings: Settings, game_id: int, ply: int) -> str | None:
    """The stored `ok` explanation text of the game's mistake at `ply` under the current hash, else None;
    never calls Claude (Training shows it in a fold, B-16)."""
    row = conn.execute(
        "SELECT id, game_id, ply, lens, category, severity, details_json FROM mistakes"
        " WHERE game_id = ? AND ply = ? AND category IS NOT NULL ORDER BY id LIMIT 1", (game_id, ply)
    ).fetchone()
    engine_key = notes.engine_key(conn, game_id)
    if row is None or engine_key is None:
        return None
    facts = build_facts(conn, game_id, settings, engine_key)
    if ply not in facts.by_ply():
        return None
    found = explanation(conn, settings, facts, ply, row, "waiting")
    return found["text"] if found["status"] == "ok" else None


def _edge(eval_text: str | None) -> float | None:
    """100 or 0 for a mate or a decided result (White's view), None for a plain score."""
    if not eval_text:
        return None
    if eval_text.startswith("#-") or eval_text == "0-1":
        return 0.0
    if eval_text.startswith("#") or eval_text == "1-0":
        return 100.0
    return None


def graph_points(plies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The win-chance graph: one point per ply, White's win% on 0..100 (None without analysis).

    A mate is drawn at the edge, 100 when White mates and 0 when Black does, since the
    win% formula stops short of it. Flagged plies carry their quality.
    """
    points = []
    for entry in plies:
        win = entry.get("win_after")
        if win is not None:
            edge = _edge(entry.get("eval"))
            win = edge if edge is not None else max(0.0, min(100.0, float(win)))
        points.append({"ply": entry["ply"], "win": win, "quality": entry.get("quality")})
    return points
