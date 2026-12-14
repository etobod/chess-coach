"""Reading a PGN game: moves, clocks, time spent per move and tension.

Times are in seconds. The time control comes from the `TimeControl` header:
`600` (base), `600+5` (base and increment), `1/259200` (daily) or `-`
(no limit); daily, no limit and unknown values give no times.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

import chess
import chess.pgn

from chess_coach import see

WHITE = "white"
BLACK = "black"
_TIME_CONTROL = re.compile(r"^(\d+(?:\.\d+)?)(?:\+(\d+(?:\.\d+)?))?$")


class PgnError(ValueError):
    """The text holds no game, or a move python-chess cannot read."""


@dataclass(frozen=True)
class TimeControl:
    base: float
    increment: float


@dataclass(frozen=True)
class Ply:
    ply: int  # 1 for White's first move
    move_number: int  # the full-move number shown in the PGN
    color: str
    san: str
    uci: str
    fen_before: str
    clock_after: float | None
    time_spent: float | None
    tension: bool

    @property
    def number(self) -> int:
        return self.ply

    @property
    def clock(self) -> float | None:
        """The mover's clock after the move (same as `clock_after`)."""
        return self.clock_after


@dataclass
class Game:
    headers: dict[str, str]
    time_control: TimeControl | None
    plies: list[Ply] = field(default_factory=list)


def parse_time_control(value: str | None) -> TimeControl | None:
    """Base and increment of a clocked game; None for daily, no limit or unknown."""
    if not value:
        return None
    match = _TIME_CONTROL.match(value.strip())
    if not match:
        return None
    return TimeControl(float(match.group(1)), float(match.group(2) or 0))


def _has_capture_or_check(board: chess.Board, see_based: bool) -> bool:
    for move in board.legal_moves:
        if board.gives_check(move):
            return True
        if board.is_capture(move) and (not see_based or see.see(board, move) >= 0):
            return True
    return False


def has_tension(board: chess.Board, see_based: bool = False) -> bool:
    """The side to move is in check, has a capture or check, or the other side would have one.

    With `see_based` (the setting `thresholds.tension_see`), a capture counts only when it
    does not lose material in the exchange (SEE >= 0); import stores the rule without it.
    """
    if board.is_check():
        return True
    if _has_capture_or_check(board, see_based):
        return True
    board.push(chess.Move.null())
    try:
        return _has_capture_or_check(board, see_based)
    finally:
        board.pop()


def read_game(text: str) -> Game:
    """Read the first game of a PGN text; raise `PgnError` if it is missing or broken."""
    game = chess.pgn.read_game(io.StringIO(text or ""))
    if game is None:
        raise PgnError("the text holds no game")
    if game.errors:
        raise PgnError(f"the game cannot be read: {game.errors[0]}")
    moves = list(game.mainline())
    if not moves and all(value in ("?", "", "*", "????.??.??") for value in game.headers.values()):
        raise PgnError("the text holds no game")

    time_control = parse_time_control(game.headers.get("TimeControl"))
    last_clock: dict[bool, float | None] = {
        chess.WHITE: time_control.base if time_control else None,
        chess.BLACK: time_control.base if time_control else None,
    }
    board = game.board()
    plies: list[Ply] = []
    for index, node in enumerate(moves, start=1):
        move = node.move
        mover = board.turn
        fen_before = board.fen()
        tension = has_tension(board)
        san = board.san(move)
        clock_after = node.clock()
        time_spent = None
        if time_control is not None and clock_after is not None and last_clock[mover] is not None:
            time_spent = max(0.0, last_clock[mover] - clock_after + time_control.increment)
        if time_control is not None:
            last_clock[mover] = clock_after
        plies.append(
            Ply(
                ply=index,
                move_number=board.fullmove_number,
                color=WHITE if mover == chess.WHITE else BLACK,
                san=san,
                uci=move.uci(),
                fen_before=fen_before,
                clock_after=clock_after if time_control is not None else None,
                time_spent=time_spent,
                tension=tension,
            )
        )
        board.push(move)
    return Game(headers=dict(game.headers), time_control=time_control, plies=plies)
