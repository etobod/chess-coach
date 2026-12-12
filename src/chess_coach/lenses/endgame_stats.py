"""The numbers of the Endgames page: pure numbers over `GameFacts`, never the engine.

A winning endgame is the game's `endgames.winning_peak`; a thrown win is a game that reached
one and was not won, the game the `wasted_win` lens flags, at the same move.
"""

from __future__ import annotations

import math
import sqlite3
from collections import Counter
from dataclasses import dataclass

import chess

from chess_coach.lenses import cost, endgames, report
from chess_coach.lenses.facts import GameFacts, build_facts, player_eval
from chess_coach.lenses.report import Stat
from chess_coach.settings import Settings

TYPES = ("pawn", "minor", "rook", "rook_minor", "queen")


def endgame_type(board: chess.Board) -> str:
    """The endgame type from both sides' pieces other than kings and pawns."""
    if board.pieces(chess.QUEEN, chess.WHITE) or board.pieces(chess.QUEEN, chess.BLACK):
        return "queen"
    rooks = bool(board.pieces(chess.ROOK, chess.WHITE) or board.pieces(chess.ROOK, chess.BLACK))
    minors = any(board.pieces(kind, color) for kind in (chess.KNIGHT, chess.BISHOP)
                 for color in (chess.WHITE, chess.BLACK))
    if rooks:
        return "rook_minor" if minors else "rook"
    return "minor" if minors else "pawn"


@dataclass
class TypeRow:
    type: str
    share: Stat
    won: int


@dataclass
class Thrown:
    game_id: int
    result: str | None
    played_at: str | None
    type: str
    peak_ply: int
    peak_move: int
    # The player's evaluation after the peak in pawns, or `mate` / `tablebase`.
    peak: float | str
    ply: int
    move: str
    best_move: str | None
    forcing: bool
    rating_points: float


def _peak_value(ply) -> float | str:
    if ply.tablebase_after == "win":
        return "tablebase"
    value = player_eval(ply)
    if value is None or math.isinf(value):
        return "mate"
    return value


def _drops(games: list[GameFacts], phase: str) -> list[float]:
    return [ply.win_drop for game in games for ply in game.player_plies()
            if ply.phase == phase and ply.win_drop is not None]


def summary(games: list[GameFacts], settings: Settings) -> dict:
    k = float(settings.get("lenses.cost_k"))
    winning = []
    thrown = []
    for game in games:
        # A game with no known result (as in cost.py) can be neither converted nor thrown.
        if game.result not in cost.SCORES:
            continue
        peak = endgames.winning_peak(game, settings)
        if peak is None:
            continue
        kind = endgame_type(peak.board_before())
        winning.append((game, kind))
        if game.result == "win":
            continue
        flagged = endgames.thrown_ply(game, peak)
        if flagged is None:
            continue
        # A game that reached a winning endgame counts as an expected win.
        thrown.append(Thrown(
            game_id=game.game_id, result=game.result, played_at=game.played_at, type=kind,
            peak_ply=peak.ply, peak_move=peak.move_number, peak=_peak_value(peak), ply=flagged.ply,
            move=report.move_label(flagged), best_move=report.best_san(flagged), forcing=report._forcing(flagged),
            rating_points=k * (1 - cost.SCORES[game.result]),
        ))
    thrown.sort(key=lambda entry: (entry.played_at or "", entry.game_id), reverse=True)

    by_type = []
    for kind in TYPES:
        group = [game for game, game_kind in winning if game_kind == kind]
        if group:
            won = sum(1 for game in group if game.result == "win")
            by_type.append(TypeRow(type=kind, share=report._share(won, len(group)), won=won))

    endgame_drop = report._mean(_drops(games, "endgame"))
    middlegame_drop = report._mean(_drops(games, "middlegame"))
    ratio = None
    if endgame_drop.value is not None and middlegame_drop.value:
        ratio = endgame_drop.value / middlegame_drop.value

    insight = None
    counts = Counter(entry.type for entry in thrown).most_common()
    if counts and (len(counts) == 1 or counts[0][1] > counts[1][1]):
        insight = (counts[0][0], counts[0][1], len(thrown))

    return {
        "conversion": report._share(sum(1 for game, _ in winning if game.result == "win"), len(winning)),
        "by_type": by_type,
        "thrown": thrown,
        "thrown_losses": sum(1 for entry in thrown if entry.result == "loss"),
        "thrown_draws": sum(1 for entry in thrown if entry.result == "draw"),
        "thrown_points": sum(entry.rating_points for entry in thrown),
        "endgame_drop": endgame_drop,
        "middlegame_drop": middlegame_drop,
        "ratio": ratio,
        "reached": sum(1 for game in games if any(ply.phase == "endgame" for ply in game.player_plies())),
        "insight": insight,
    }


def page_games(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str | None,
               time_class: str | None) -> list[GameFacts]:
    """Facts of the profile's analysed games played on or after `since` and of `time_class` (None: all),
    newest first."""
    games = []
    for game_id, _ in cost.analysed_games(conn, profile_id, since=since, time_class=time_class):
        engine_key = conn.execute("SELECT analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()[0]
        games.append(build_facts(conn, game_id, settings, engine_key))
    return games
