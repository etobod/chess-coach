"""The facts of one game the lenses read: the game row and one `PlyFacts` per ply.

Everything comes from the database: the move columns the analysis filled, and the
engine lines cached in `positions` under the engine key of the analysis. No engine
is started.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from typing import Any

import chess

from chess_coach import pgn
from chess_coach.engine import tablebase
from chess_coach.engine.evaluate import fen_key
from chess_coach.see import PIECE_VALUES
from chess_coach.settings import Settings

MOVE_COLUMNS = (
    "ply", "color", "san", "uci", "fen_before", "clock_after", "time_spent", "tension",
    "eval_before_cp", "eval_before_mate", "eval_after_cp", "eval_after_mate", "best_move_uci",
    "win_before", "win_after", "win_drop", "quality",
)


@dataclass
class PlyFacts:
    ply: int
    color: str
    san: str
    uci: str
    fen_before: str
    clock_after: float | None
    time_spent: float | None
    tension: bool | None
    eval_before_cp: int | None
    eval_before_mate: int | None
    eval_after_cp: int | None
    eval_after_mate: int | None
    best_move_uci: str | None
    win_before: float | None
    win_after: float | None
    win_drop: float | None
    quality: str | None
    # The colour of the profile's player in this game.
    player_color: str = "white"
    phase: str = "middlegame"
    # Engine line of the position before the move, and of the position after it.
    best_line: list[str] = field(default_factory=list)
    reply_line: list[str] = field(default_factory=list)
    # Tablebase verdict for the player (`win`, `draw`, `loss`) of the position after the
    # move, and of the position before it (the previous ply's `tablebase_after`).
    tablebase_after: str | None = None
    tablebase_before: str | None = None

    @property
    def is_player(self) -> bool:
        return self.color == self.player_color

    @property
    def move_number(self) -> int:
        return (self.ply + 1) // 2

    def board_before(self) -> chess.Board:
        return chess.Board(self.fen_before)

    def board_after(self) -> chess.Board:
        board = chess.Board(self.fen_before)
        board.push_uci(self.uci)
        return board


@dataclass
class GameFacts:
    game_id: int
    profile_id: int
    color: str
    result: str | None
    player_rating: int | None
    opponent_rating: int | None
    url: str | None = None
    played_at: str | None = None
    time_control: str | None = None
    opening_name: str | None = None
    eco: str | None = None
    plies: list[PlyFacts] = field(default_factory=list)

    def player_plies(self) -> list[PlyFacts]:
        return [ply for ply in self.plies if ply.is_player]

    def by_ply(self) -> dict[int, PlyFacts]:
        return {ply.ply: ply for ply in self.plies}


def non_pawn_material(board: chess.Board) -> int:
    """Sum of both sides' piece values without kings and pawns."""
    return sum(PIECE_VALUES[piece.piece_type] for piece in board.piece_map().values()
               if piece.piece_type not in (chess.PAWN, chess.KING))


def phase(board: chess.Board, ply: int, settings: Settings) -> str:
    """`opening`, `middlegame` or `endgame` of the position `board` in which ply `ply` is played."""
    if (ply + 1) // 2 <= int(settings.get("thresholds.opening_move_number")):
        return "opening"
    if settings.get("thresholds.endgame_no_queens") and board.pieces(chess.QUEEN, chess.WHITE) | board.pieces(
            chess.QUEEN, chess.BLACK):
        return "middlegame"
    if non_pawn_material(board) <= int(settings.get("thresholds.endgame_max_non_pawn_material")):
        return "endgame"
    return "middlegame"


def player_eval(ply: PlyFacts) -> float | None:
    """The evaluation after the ply in pawns, from the player's side; a mate is +-infinity.

    Mate 0 (checkmate on the board) belongs to the ply's mover.
    """
    sign = 1 if ply.player_color == "white" else -1
    if ply.eval_after_mate is not None:
        if ply.eval_after_mate == 0:
            return math.inf if ply.is_player else -math.inf
        return math.inf if ply.eval_after_mate * sign > 0 else -math.inf
    if ply.eval_after_cp is None:
        return None
    return sign * ply.eval_after_cp / 100


def _lines(conn: sqlite3.Connection, key: str, engine_key: str | None) -> list[str]:
    if engine_key is None:
        return []
    row = conn.execute(
        "SELECT pv_uci FROM positions WHERE fen_key = ? AND engine_key = ?", (key, engine_key)
    ).fetchone()
    if row is None or not row[0]:
        return []
    try:
        lines = json.loads(row[0])
    except ValueError:
        return []
    return list(lines[0]) if lines and isinstance(lines[0], list) else []


def _tablebase(conn: sqlite3.Connection, board: chess.Board, player_color: str) -> str | None:
    """The tablebase verdict of the position for the player, when the tablebase decided it."""
    row = conn.execute(
        "SELECT score_cp, score_mate FROM positions WHERE fen_key = ? AND engine_key = ?",
        (f"{fen_key(board)} {board.halfmove_clock}", tablebase.ENGINE_KEY),
    ).fetchone()
    if row is None:
        return None
    cp, mate = row
    if mate is None:
        return "draw" if cp is not None else None
    white_wins = mate > 0
    return "win" if white_wins == (player_color == "white") else "loss"


def build_facts(conn: sqlite3.Connection, game_id: int, settings: Settings, engine_key: str | None) -> GameFacts:
    """The facts of a game; engine lines are read under `engine_key`."""
    row = conn.execute(
        "SELECT profile_id, color, result, player_rating, opponent_rating, url, played_at, time_control,"
        " opening_name, eco FROM games WHERE id = ?",
        (game_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no game {game_id}")
    facts = GameFacts(game_id, row[0], row[1] or "white", row[2], row[3], row[4], row[5], row[6], row[7], row[8],
                      row[9])
    previous: str | None = None
    tension_see = bool(settings.get("thresholds.tension_see"))
    for values in conn.execute(
        f"SELECT {', '.join(MOVE_COLUMNS)} FROM moves WHERE game_id = ? ORDER BY ply", (game_id,)
    ).fetchall():
        data: dict[str, Any] = dict(zip(MOVE_COLUMNS, values))
        data["tension"] = None if data["tension"] is None else bool(data["tension"])
        # The SEE rule only removes positions from the stored rule, and only blunders read
        # tension, so a stored 0 stays and only a blunder's stored 1 is checked again.
        if tension_see and data["tension"] and data["quality"] == "blunder":
            data["tension"] = pgn.has_tension(chess.Board(data["fen_before"]), see_based=True)
        ply = PlyFacts(**data, player_color=facts.color)
        before = ply.board_before()
        after = ply.board_after()
        ply.phase = phase(before, ply.ply, settings)
        ply.best_line = _lines(conn, fen_key(before), engine_key)
        ply.tablebase_after = _tablebase(conn, after, facts.color)
        ply.reply_line = [] if ply.tablebase_after is not None else _lines(conn, fen_key(after), engine_key)
        ply.tablebase_before = previous
        previous = ply.tablebase_after
        facts.plies.append(ply)
    return facts
