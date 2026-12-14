"""Evaluating positions with the engine, each position once.

A result is cached in `positions` under the position's FEN without the move
counters and the engine key (engine name and version, depth, multipv), so a
position reaches the engine only the first time, across restarts too.
Scores are from White's point of view.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import chess
import chess.engine

from chess_coach import proc, winpct
from chess_coach.engine import tablebase
from chess_coach.engine.setup import find_engine
from chess_coach.settings import Settings


class EngineMissing(RuntimeError):
    """No engine is configured or installed."""

    def __init__(self) -> None:
        super().__init__("no chess engine found; run: coach setup")


class EngineFailed(RuntimeError):
    """The engine could not be started or stopped answering."""


@dataclass
class Evaluation:
    """One position's evaluation, White's view. `mated` is the mated colour when `mate == 0`."""

    cp: int | None = None
    mate: int | None = None
    mated: chess.Color | None = None
    best_move: str | None = None
    lines: list[list[str]] = field(default_factory=list)
    # One `[cp, mate]` pair per engine line, White's view; None when not known (a row stored before 0011).
    line_scores: list | None = None
    # Where the result came from: `engine`, `cache`, `tablebase` or `game_over`.
    source: str = "engine"

    def win_pct(self) -> float:
        """White's win% (D-03)."""
        if self.mate is not None:
            mated = None if self.mated is None else ("white" if self.mated == chess.WHITE else "black")
            return winpct.win_pct(mate=self.mate, mated=mated)
        return winpct.win_pct(cp=self.cp)


def fen_key(board: chess.Board) -> str:
    """The FEN without the half-move clock and the move number."""
    return " ".join(board.fen().split()[:4])


class Evaluator:
    def __init__(
        self,
        settings: Settings,
        db: sqlite3.Connection,
        client=None,
        engine_path: Path | str | None = None,
        multipv: int | None = None,
    ):
        self.settings = settings
        self.conn = db
        self.client = client
        self._engine_path = engine_path
        self._engine: chess.engine.SimpleEngine | None = None
        self._engine_key: str | None = None
        self.depth = int(settings.get("engine.depth"))
        # `multipv` overrides `engine.multipv` (the drills job asks for at least two lines).
        self.multipv = int(settings.get("engine.multipv")) if multipv is None else int(multipv)
        # Positions the engine itself evaluated in this evaluator's life, and the seconds it took.
        self.engine_positions = 0
        self.engine_seconds = 0.0

    def __enter__(self) -> "Evaluator":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _start(self) -> chess.engine.SimpleEngine:
        if self._engine is not None:
            return self._engine
        path = self._engine_path or find_engine(self.settings)
        if path is None:
            raise EngineMissing()
        try:
            engine = chess.engine.SimpleEngine.popen_uci(str(path), **proc.hidden())
        except (OSError, chess.engine.EngineError, chess.engine.EngineTerminatedError, TimeoutError) as error:
            raise EngineFailed(f"the engine {path} could not be started: {error}") from None
        try:
            options = {}
            if "Threads" in engine.options:
                options["Threads"] = int(self.settings.get("engine.threads"))
            if "Hash" in engine.options:
                options["Hash"] = int(self.settings.get("engine.hash_mb"))
            if options:
                engine.configure(options)
        except (chess.engine.EngineError, chess.engine.EngineTerminatedError) as error:
            engine.close()
            raise EngineFailed(f"the engine {path} refused its options: {error}") from None
        self._engine = engine
        return engine

    @property
    def engine_key(self) -> str:
        """`<engine name and version>|depth <n>|multipv <n>`; starts the engine to read its name."""
        if self._engine_key is None:
            name = self._start().id.get("name", "unknown engine")
            self._engine_key = f"{name}|depth {self.depth}|multipv {self.multipv}"
        return self._engine_key

    def close(self) -> None:
        if self._engine is not None:
            try:
                self._engine.quit()
            except (chess.engine.EngineError, chess.engine.EngineTerminatedError, TimeoutError):
                self._engine.close()
            self._engine = None

    def _cached(self, key: str, engine_key: str) -> Evaluation | None:
        row = self.conn.execute(
            "SELECT score_cp, score_mate, best_move_uci, pv_uci, line_scores_json FROM positions"
            " WHERE fen_key = ? AND engine_key = ?",
            (key, engine_key),
        ).fetchone()
        if row is None:
            return None
        lines = json.loads(row[3]) if row[3] else []
        line_scores = json.loads(row[4]) if row[4] is not None else None
        return Evaluation(cp=row[0], mate=row[1], best_move=row[2], lines=lines, line_scores=line_scores,
                          source="cache")

    def _store(self, key: str, engine_key: str, depth: int, result: Evaluation) -> None:
        # OR IGNORE: another process may have stored the same position meanwhile.
        scores = None if result.line_scores is None else json.dumps(result.line_scores)
        self.conn.execute(
            "INSERT OR IGNORE INTO positions (fen_key, engine_key, depth, score_cp, score_mate, best_move_uci, pv_uci,"
            " line_scores_json, line_multipv) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, engine_key, depth, result.cp, result.mate, result.best_move, json.dumps(result.lines),
             scores, None if scores is None else self.multipv),
        )
        self.conn.commit()

    def _analyse(self, board: chess.Board) -> Evaluation:
        engine = self._start()
        started = time.perf_counter()
        try:
            infos = engine.analyse(board, chess.engine.Limit(depth=self.depth), multipv=self.multipv)
        except (chess.engine.EngineError, chess.engine.EngineTerminatedError, TimeoutError) as error:
            # Drop the engine, so the next position starts a fresh one instead of the dead one.
            self.close()
            raise EngineFailed(f"the engine failed on {board.fen()}: {error}") from None
        self.engine_seconds += time.perf_counter() - started
        self.engine_positions += 1
        if isinstance(infos, dict):
            infos = [infos]
        lines = [[move.uci() for move in info.get("pv", [])] for info in infos]
        line_scores = []
        for info in infos:
            line_score = info.get("score")
            if line_score is None:
                # A partial answer: no line scores at all, so no drill is judged on fewer lines than asked for.
                line_scores = None
                break
            line_white = line_score.white()
            line_mate = line_white.mate()
            line_scores.append([None if line_mate is not None else line_white.score(), line_mate])
        score = infos[0].get("score") if infos else None
        if score is None:
            raise EngineFailed(f"the engine gave no score for {board.fen()}")
        white = score.white()
        mate = white.mate()
        return Evaluation(
            cp=None if mate is not None else white.score(),
            mate=mate,
            best_move=lines[0][0] if lines and lines[0] else None,
            lines=lines,
            line_scores=line_scores,
            source="engine",
        )

    def evaluate_lines(self, board: chess.Board) -> Evaluation:
        """As `evaluate`, but with every line's score: a cached row without them is analysed again.

        Used only to build drills; the row's other columns stay as they were.
        """
        if board.outcome() is not None:
            return self.evaluate(board)
        key = fen_key(board)
        engine_key = self.engine_key
        cached = self._cached(key, engine_key)
        if cached is not None and cached.line_scores is not None:
            return cached
        result = self._analyse(chess.Board(board.fen()))
        if cached is None:
            self._store(key, engine_key, self.depth, result)
        elif result.line_scores is not None:
            self.conn.execute(
                "UPDATE positions SET line_scores_json = ?, line_multipv = ?"
                " WHERE fen_key = ? AND engine_key = ? AND line_scores_json IS NULL",
                (json.dumps(result.line_scores), self.multipv, key, engine_key),
            )
            self.conn.commit()
        return result

    def evaluate(self, board: chess.Board) -> Evaluation:
        """The position's score (White's view), best move and lines; each position reaches the engine once."""
        outcome = board.outcome()
        if outcome is not None:
            if outcome.termination == chess.Termination.CHECKMATE:
                return Evaluation(mate=0, mated=board.turn, source="game_over")
            return Evaluation(cp=0, source="game_over")
        key = fen_key(board)
        if self.client is not None and tablebase.wanted(board, self.settings):
            # The tablebase verdict depends on the half-move clock (50-move rule), so it is part of the key.
            tb_key = f"{key} {board.halfmove_clock}"
            cached = self._cached(tb_key, tablebase.ENGINE_KEY)
            if cached is not None:
                return cached
            found = tablebase.probe(board, self.client, self.settings)
            if found is not None:
                self._store(tb_key, tablebase.ENGINE_KEY, 0, found)
                return found
        engine_key = self.engine_key
        cached = self._cached(key, engine_key)
        if cached is not None:
            return cached
        # Only the position matters for the cache, so the engine gets it without the game's history.
        result = self._analyse(chess.Board(board.fen()))
        self._store(key, engine_key, self.depth, result)
        return result
