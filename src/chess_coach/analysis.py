"""Game analysis: every position of a game evaluated once, every ply judged.

Ply n's position after the move is ply n+1's position before it, so a game of
N plies needs N+1 evaluations, the final position included. Each ply's row is
written and committed as soon as its "after" position is known, and the
evaluator caches every position, so an analysis cut short resumes where it
stopped.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Callable

import chess

from chess_coach import db as db_module
from chess_coach import winpct
from chess_coach.engine.evaluate import EngineFailed, Evaluation, Evaluator
from chess_coach.lenses.run import run_lenses
from chess_coach.settings import Settings
from chess_coach.sync import make_client

# progress(done, total, message): `done` games of `total` finished; called before each position too.
Progress = Callable[[int, int, str], None]

QUALITIES = ("blunder", "mistake", "inaccuracy")


@dataclass
class AnalysisResult:
    games: int = 0
    blunders: int = 0
    mistakes: int = 0
    inaccuracies: int = 0
    # Ids of the games that could not be analysed; they stay pending for the next run.
    failed: list[int] = field(default_factory=list)


def _color(turn: chess.Color) -> str:
    return "white" if turn == chess.WHITE else "black"


def _mover_win(white_win: float, color: str) -> float:
    return white_win if color == "white" else 100.0 - white_win


def analyze_game(
    game_id: int,
    evaluator: Evaluator,
    settings: Settings,
    db: sqlite3.Connection,
    on_position: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Evaluate every position of the game and fill its plies; returns the count of each quality."""
    rows = db.execute(
        "SELECT ply, uci, fen_before FROM moves WHERE game_id = ? ORDER BY ply", (game_id,)
    ).fetchall()
    counts = {quality: 0 for quality in QUALITIES}
    if rows:
        # Until every ply is rewritten the game is not analysed, so a cut re-analysis never
        # leaves plies of two engines under the old key.
        db.execute("UPDATE games SET analyzed_at = NULL, analysis_engine_key = NULL WHERE id = ?", (game_id,))
        db.commit()
        # Replayed from the first position, so the board keeps the game's history.
        board = chess.Board(rows[0][2])
        if on_position is not None:
            on_position()
        before: Evaluation = evaluator.evaluate(board)
        for ply, uci, _ in rows:
            color = _color(board.turn)
            board.push_uci(uci)
            if on_position is not None:
                on_position()
            after = evaluator.evaluate(board)
            win_before = _mover_win(before.win_pct(), color)
            win_after = _mover_win(after.win_pct(), color)
            drop = winpct.mover_drop(before.win_pct(), after.win_pct(), color)
            quality = winpct.quality(drop, win_before, settings)
            db.execute(
                "UPDATE moves SET eval_before_cp = ?, eval_before_mate = ?, eval_after_cp = ?,"
                " eval_after_mate = ?, best_move_uci = ?, win_before = ?, win_after = ?,"
                " win_drop = ?, quality = ? WHERE game_id = ? AND ply = ?",
                (
                    before.cp, before.mate, after.cp, after.mate, before.best_move,
                    win_before, win_after, drop, quality, game_id, ply,
                ),
            )
            db.commit()
            if quality is not None:
                counts[quality] += 1
            before = after
    # Categories before `analyzed_at`, so a game is never marked analysed without them.
    run_lenses(db, game_id, settings, evaluator.engine_key)
    db.execute(
        "UPDATE games SET analyzed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), analysis_engine_key = ?"
        " WHERE id = ?",
        (evaluator.engine_key, game_id),
    )
    db.commit()
    return counts


def pending_games(profile_id: int, engine_key: str, db: sqlite3.Connection, last: int | None = None) -> list[int]:
    """Games of the profile not analysed yet with `engine_key`, newest first, at most `last`."""
    sql = (
        "SELECT id FROM games WHERE profile_id = ?"
        " AND (analyzed_at IS NULL OR analysis_engine_key IS NOT ?)"
        " ORDER BY played_at DESC, id DESC"
    )
    params: tuple = (profile_id, engine_key)
    if last is not None:
        sql += " LIMIT ?"
        params += (last,)
    return [row[0] for row in db.execute(sql, params).fetchall()]


def analyze_pending(
    profile_id: int,
    last: int | None = None,
    evaluator: Evaluator | None = None,
    settings: Settings | None = None,
    db: sqlite3.Connection | None = None,
    progress: Progress | None = None,
) -> AnalysisResult:
    """Analyse the profile's games that lack an analysis with the current engine key, newest first."""
    own_conn = db is None
    conn = db if db is not None else db_module.connect()
    own_client = None
    own_evaluator = evaluator is None
    try:
        settings = settings if settings is not None else Settings.load()
        if evaluator is None:
            own_client = make_client(settings, conn)
            evaluator = Evaluator(settings, conn, client=own_client)
        games = pending_games(profile_id, evaluator.engine_key, conn, last)
        result = AnalysisResult()
        total = len(games)

        for index, game_id in enumerate(games):
            def on_position(done: int = index) -> None:
                if progress is not None:
                    progress(done, total, f"game {done + 1} of {total}")

            try:
                counts = analyze_game(game_id, evaluator, settings, conn, on_position=on_position)
            except (EngineFailed, ValueError) as error:
                # One game the engine or its moves cannot get through must not block the older ones.
                result.failed.append(game_id)
                if progress is not None:
                    progress(index + 1, total, f"game {index + 1} of {total} failed: {error}")
                continue
            result.games += 1
            result.blunders += counts["blunder"]
            result.mistakes += counts["mistake"]
            result.inaccuracies += counts["inaccuracy"]
            if progress is not None:
                progress(index + 1, total, f"game {index + 1} of {total} analysed")
        return result
    finally:
        if own_evaluator and evaluator is not None:
            evaluator.close()
        if own_client is not None:
            own_client.close()
        if own_conn:
            conn.close()
