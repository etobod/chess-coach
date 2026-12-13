"""Drills: positions from the player's own mistakes, trained on a Leitner schedule."""

from __future__ import annotations

import json
from datetime import date, timedelta

import chess

from chess_coach import winpct


def _mover_win(score, turn: chess.Color) -> float:
    """The mover's win% of one `[cp, mate]` line score from White's view."""
    cp, mate = score[0], score[1]
    if mate is not None:
        mated = None
        if mate == 0:
            mated = "white" if turn == chess.WHITE else "black"
        white = winpct.win_pct(mate=mate, mated=mated)
    else:
        white = winpct.win_pct(cp=cp)
    return white if turn == chess.WHITE else 100 - white


def unique_solution(line_scores, turn: chess.Color, legal_moves: int, margin: float) -> bool:
    """Whether the position has one clear solution.

    True with one legal move or one engine line, or when the mover's win% of line 1
    is more than `margin` above that of line 2.
    """
    if legal_moves == 1 or len(line_scores) <= 1:
        return True
    return _mover_win(line_scores[0], turn) - _mover_win(line_scores[1], turn) > margin



def next_box(box: int, correct: bool, hints: int, boxes_count: int, cap_some: int, cap_all: int) -> int:
    """The Leitner box after an answer: a wrong one goes back to box 1, a right one up a box,
    capped at `cap_some` after 1-2 hints and at `cap_all` after 3."""
    if not correct:
        return 1
    new = min(box + 1, boxes_count)
    if hints >= 3:
        new = min(new, cap_all)
    elif hints >= 1:
        new = min(new, cap_some)
    return max(new, 1)


def interval_days(box: int, boxes: list[int]) -> int:
    """The days until a drill in `box` (1-based, clamped to the list) comes back."""
    index = min(max(box, 1), len(boxes)) - 1
    return boxes[index]


def add_drill(conn, game_id: int, ply: int, source: str, best_move_uci: str, today: date) -> int:
    """Add the move's position as a drill due `today` in box 1; a drill already there keeps its row."""
    row = conn.execute("SELECT id FROM drills WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone()
    if row is not None:
        return row[0]
    move = conn.execute("SELECT fen_before FROM moves WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone()
    if move is None:
        raise ValueError(f"no move {ply} in game {game_id}")
    # The drills job and an Add to training click may add the same move at once: the second insert is a no-op.
    conn.execute(
        "INSERT INTO drills (game_id, ply, fen, best_move_uci, box, due_on, source) VALUES (?, ?, ?, ?, 1, ?, ?)"
        " ON CONFLICT (game_id, ply) DO NOTHING",
        (game_id, ply, move[0], best_move_uci, today.isoformat(), source),
    )
    conn.commit()
    return conn.execute("SELECT id FROM drills WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone()[0]


_PROFILE_DRILLS = "FROM drills d JOIN games g ON g.id = d.game_id WHERE g.profile_id = ?"


def due(conn, profile_id: int, today: date, limit: int) -> list:
    """The profile's drills due by `today`, the longest due first."""
    return conn.execute(
        "SELECT d.id, d.game_id, d.ply, d.fen, d.best_move_uci, d.box, d.due_on, d.reviews, d.last_reviewed_on"
        f" {_PROFILE_DRILLS} AND d.due_on <= ? ORDER BY d.due_on, d.id LIMIT ?",
        (profile_id, today.isoformat(), limit),
    ).fetchall()


def counts(conn, profile_id: int, today: date, boxes_count: int) -> dict[str, int]:
    """The profile's drills due by `today`, never reviewed, and learned (in the last box or above)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(d.due_on <= ?), 0), COALESCE(SUM(d.reviews = 0), 0), COALESCE(SUM(d.box >= ?), 0)"
        f" {_PROFILE_DRILLS}",
        (today.isoformat(), boxes_count, profile_id),
    ).fetchone()
    return {"due": row[0], "new": row[1], "learned": row[2]}


def record_answer(conn, drill_id: int, correct: bool, hints: int, settings, today: date) -> dict:
    """Store the answer in `drill_answers` and schedule a due drill: its next box and due day.

    A drill not due (a Try again after an answer today) is left as it is, with `scheduled` false;
    its answer is stored all the same.
    """
    row = conn.execute("SELECT box, due_on FROM drills WHERE id = ?", (drill_id,)).fetchone()
    if row is None:
        raise KeyError(drill_id)
    box, due_on = row
    conn.execute(
        "INSERT INTO drill_answers (drill_id, answered_on, correct, hints) VALUES (?, ?, ?, ?)",
        (drill_id, today.isoformat(), 1 if correct else 0, int(hints)),
    )
    boxes = settings.get("training.boxes")
    if due_on > today.isoformat():
        conn.commit()
        return {"scheduled": False, "box": box, "interval_days": None}
    new = next_box(box, correct, hints, len(boxes), settings.get("training.hint_cap_some"),
                   settings.get("training.hint_cap_all"))
    days = interval_days(new, boxes)
    conn.execute(
        "UPDATE drills SET box = ?, due_on = ?, reviews = reviews + 1, last_reviewed_on = ? WHERE id = ?",
        (new, (today + timedelta(days=days)).isoformat(), today.isoformat(), drill_id),
    )
    conn.commit()
    return {"scheduled": True, "box": new, "interval_days": days}


def answers(conn, profile_id: int, start: date, end: date) -> tuple[int, int]:
    """The profile's drill answers dated in `[start, end)`: how many, and on how many distinct days."""
    row = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT a.answered_on) FROM drill_answers a"
        " JOIN drills d ON d.id = a.drill_id JOIN games g ON g.id = d.game_id"
        " WHERE g.profile_id = ? AND a.answered_on >= ? AND a.answered_on < ?",
        (profile_id, start.isoformat(), end.isoformat()),
    ).fetchone()
    return row[0], row[1]


def training_start(conn, profile_id: int) -> date | None:
    """The day the profile started training: the earlier of its first stored drill answer and the
    earliest `last_reviewed_on` of its drills (answers given before answers were stored); None without either."""
    row = conn.execute(
        "SELECT MIN(a.answered_on) FROM drill_answers a JOIN drills d ON d.id = a.drill_id"
        " JOIN games g ON g.id = d.game_id WHERE g.profile_id = ?",
        (profile_id,),
    ).fetchone()
    reviewed = conn.execute(f"SELECT MIN(d.last_reviewed_on) {_PROFILE_DRILLS}", (profile_id,)).fetchone()
    found = [value for value in (row[0], reviewed[0]) if value]
    if not found:
        return None
    return date.fromisoformat(min(found)[:10])


def check_key(settings, engine_path) -> str:
    """What decides a candidate's outcome and is known without starting the engine: the unique margin,
    the drills job's MultiPV, the engine depth and the engine's path. A changed key checks again."""
    return json.dumps({
        "unique_margin": float(settings.get("training.unique_margin")),
        "drill_multipv": int(settings.get("training.drill_multipv")),
        "depth": int(settings.get("engine.depth")),
        "engine": str(engine_path),
    }, sort_keys=True)


def stored_lines(conn, fen: str) -> dict | None:
    """The stored engine lines of the position, from a `positions` row evaluated with MultiPV 2 or more.

    With several such rows, the deepest, then the newest. None without one; never starts the engine.
    Returns `{"lines": [[uci, ...], ...], "line_scores": [[cp, mate], ...]}` (scores from White's view).
    """
    key = " ".join(fen.split()[:4])
    row = conn.execute(
        "SELECT pv_uci, line_scores_json FROM positions"
        " WHERE fen_key = ? AND line_multipv >= 2 AND line_scores_json IS NOT NULL"
        " ORDER BY depth DESC, created_at DESC, rowid DESC LIMIT 1",
        (key,),
    ).fetchone()
    if row is None:
        return None
    try:
        lines = json.loads(row[0]) if row[0] else []
        scores = json.loads(row[1])
    except ValueError:
        return None
    return {"lines": lines, "line_scores": scores}


def parse_move(board: chess.Board, text: str) -> chess.Move:
    """The legal move `text` names on `board`, as UCI or SAN; ValueError when it is neither."""
    text = (text or "").strip()
    if not text:
        raise ValueError("no move")
    try:
        move = chess.Move.from_uci(text)
    except ValueError:
        move = None
    if move is not None:
        if move not in board.legal_moves:
            raise ValueError(f"illegal move {text}")
        return move
    try:
        return board.parse_san(text)
    except ValueError as error:
        raise ValueError(f"unreadable move {text}") from error


def _san(board: chess.Board, uci: str | None) -> str | None:
    if not uci:
        return None
    try:
        move = chess.Move.from_uci(uci)
    except ValueError:
        return None
    return board.san(move) if move in board.legal_moves else None


def _eval_win(evaluation, mover: chess.Color) -> float:
    """The mover's win% of an evaluation (White's view)."""
    white = evaluation.win_pct()
    return white if mover == chess.WHITE else 100 - white


def _result(board: chess.Board, move: chess.Move, correct: bool, best_uci: str, reply_uci: str | None,
            with_engine: bool) -> dict:
    after = board.copy()
    after.push(move)
    return {
        "fen_after": after.fen(),
        "played_uci": move.uci(),
        "played_san": board.san(move),
        "correct": correct,
        "best_uci": best_uci,
        "best_san": _san(board, best_uci),
        "reply_uci": reply_uci if _san(after, reply_uci) else None,
        "reply_san": _san(after, reply_uci),
        "checked_with_engine": with_engine,
    }


def _check_with_engine(board: chess.Board, move: chess.Move, best_uci: str, tolerance: float, evaluator) -> dict:
    played = move.uci()
    if played == best_uci:
        return _result(board, move, True, best_uci, None, True)
    root = evaluator.evaluate_lines(board)
    if root.lines and root.lines[0] and root.lines[0][0] == played:
        return _result(board, move, True, best_uci, root.lines[0][1] if len(root.lines[0]) > 1 else None, True)
    mover = board.turn
    after_best = board.copy()
    after_best.push(chess.Move.from_uci(best_uci))
    after_played = board.copy()
    after_played.push(move)
    best_eval = evaluator.evaluate(after_best)
    played_eval = evaluator.evaluate(after_played)
    correct = _eval_win(best_eval, mover) - _eval_win(played_eval, mover) <= tolerance
    return _result(board, move, correct, best_uci, played_eval.best_move, True)


def _check_stored(conn, board: chess.Board, move: chess.Move, best_uci: str, tolerance: float) -> dict:
    played = move.uci()
    stored = stored_lines(conn, board.fen())
    line = None
    if stored is not None:
        line = next((candidate for candidate in stored["lines"] if candidate and candidate[0] == played), None)
    reply = line[1] if line is not None and len(line) > 1 else None
    if played == best_uci:
        return _result(board, move, True, best_uci, reply, False)
    correct = False
    if line is not None:
        index = stored["lines"].index(line)
        scores = stored["line_scores"]
        if index < len(scores) and scores:
            correct = _mover_win(scores[0], board.turn) - _mover_win(scores[index], board.turn) <= tolerance
    return _result(board, move, correct, best_uci, reply, False)


def check_answer(conn, drill, move: str, settings, evaluator) -> dict:
    """Whether `move` (UCI or SAN) solves the drill: the best move, or a move losing at most
    `training.answer_tolerance` win% against it. ValueError for an illegal or unreadable move.

    `drill` is a mapping or row with `fen` and `best_move_uci`. With an evaluator both after-positions are
    searched; without one (or when the engine is missing or fails) only the stored lines count.
    Returns `fen_after`, `correct`, `best_uci`, `best_san`, `reply_uci`, `reply_san` and `checked_with_engine`.
    """
    from chess_coach.engine.evaluate import EngineFailed, EngineMissing

    fen, best_uci = _drill_fields(drill)
    board = chess.Board(fen)
    played = parse_move(board, move)
    tolerance = float(settings.get("training.answer_tolerance"))
    if evaluator is not None:
        try:
            return _check_with_engine(board, played, best_uci, tolerance, evaluator)
        except (EngineMissing, EngineFailed):
            pass
    return _check_stored(conn, board, played, best_uci, tolerance)


def _drill_fields(drill) -> tuple[str, str]:
    if isinstance(drill, dict):
        return drill["fen"], drill["best_move_uci"]
    try:
        return drill["fen"], drill["best_move_uci"]
    except (TypeError, IndexError, KeyError):
        return drill.fen, drill.best_move_uci


def get_drill(conn, drill_id: int, profile_id: int) -> dict | None:
    """The profile's drill `drill_id` as a dict; None when there is none."""
    row = conn.execute(
        "SELECT d.id, d.game_id, d.ply, d.fen, d.best_move_uci, d.box, d.due_on, d.reviews, d.last_reviewed_on"
        f" {_PROFILE_DRILLS} AND d.id = ?",
        (profile_id, drill_id),
    ).fetchone()
    if row is None:
        return None
    names = ("id", "game_id", "ply", "fen", "best_move_uci", "box", "due_on", "reviews", "last_reviewed_on")
    return dict(zip(names, row))


def hints(conn, drill, t) -> list[str]:
    """The three hint levels of a drill: the move's category with its lens (or a forcing-move or
    generic text without a `mistakes` row), the best move's from-square, and the best move's UCI."""
    from chess_coach.lenses import dictionary

    fen, best_uci = _drill_fields(drill)
    game_id, ply = (drill["game_id"], drill["ply"])
    # The first category the mistakes explorer shows as a chip: the ply's first `mistakes` row.
    row = conn.execute(
        "SELECT category FROM mistakes WHERE game_id = ? AND ply = ? AND category IS NOT NULL ORDER BY id",
        (game_id, ply),
    ).fetchall()
    category = next((found[0] for found in row if found[0] in dictionary.CATEGORIES), None)
    if category is not None:
        lens = dictionary.CATEGORIES[category]
        first = f"{t('category.' + category)}: {t('train.hint.lens.' + lens)}"
    else:
        board = chess.Board(fen)
        best = chess.Move.from_uci(best_uci)
        forcing = board.is_capture(best) or board.gives_check(best)
        first = t("train.hint.forcing" if forcing else "train.hint.generic")
    return [first, best_uci[:2], best_uci]


def eligibility(conn, game_id: int, ply: int, settings) -> str:
    """Whether the move's position can be added as a drill, from the stored data only (never the engine).

    `already` with a drill for the move; `nothing_to_drill` when the move lost at most
    `training.answer_tolerance` win%; `unknown` without stored lines of MultiPV 2 or more; `not_unique`
    when they show no clear solution (`training.unique_margin`); otherwise `ok`.
    """
    if conn.execute("SELECT 1 FROM drills WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone():
        return "already"
    move = conn.execute("SELECT fen_before, win_drop FROM moves WHERE game_id = ? AND ply = ?",
                        (game_id, ply)).fetchone()
    if move is None:
        raise ValueError(f"no move {ply} in game {game_id}")
    fen, drop = move
    if drop is None or drop <= float(settings.get("training.answer_tolerance")):
        return "nothing_to_drill"
    stored = stored_lines(conn, fen)
    if stored is None:
        return "unknown"
    return decide(fen, stored["lines"], stored["line_scores"], settings)


def decide(fen: str, lines, line_scores, settings) -> str:
    """`ok` or `not_unique` for a position's engine lines; `unknown` when they hold no first move
    or no line scores."""
    if not lines or not lines[0] or line_scores is None:
        return "unknown"
    board = chess.Board(fen)
    margin = float(settings.get("training.unique_margin"))
    if unique_solution(line_scores, board.turn, board.legal_moves.count(), margin):
        return "ok"
    return "not_unique"
