"""The openings numbers of one colour: the opening tree, the tiles and "Where you leave it".

Pure functions over the analysed games the caller chooses (`load_games`): the
openings page passes every analysed game of the current profile, the report its
last N. Every number carries the count of games it is based on (`Stat.base`).
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
from dataclasses import dataclass, field

import chess

from chess_coach import repertoire
from chess_coach.engine.evaluate import fen_key
from chess_coach.lenses.facts import PlyFacts, player_eval
from chess_coach.lenses.report import Stat
from chess_coach.settings import Settings

# `Tiles.still_in` while a `lenses` recompute waits: the exits may still be from an older file.
PENDING = "pending"

_MOVE_COLUMNS = ("ply", "color", "san", "uci", "fen_before", "eval_before_cp", "eval_before_mate", "eval_after_cp",
                 "eval_after_mate", "win_drop")


@dataclass
class OpeningGame:
    """One analysed game: its moves (as `PlyFacts`) and its repertoire exit, if any."""

    game_id: int
    color: str
    result: str | None
    plies: list[PlyFacts] = field(default_factory=list)
    exit: repertoire.Exit | None = None

    def ply(self, number: int) -> PlyFacts | None:
        return next((item for item in self.plies if item.ply == number), None)


@dataclass
class TreeRow:
    """One row of the opening tree: a node, merged with its single continuation chain."""

    key: str  # the UCI path from the start position to the row's last move, joined by "."
    parent: str | None  # the key of the parent row
    moves: list[str]  # the whole UCI path
    sans: list[str]  # the row's own moves
    label: str  # "2. Nf3 Nc6 3. Bc4"
    depth: int  # indent: rows above it on its path (its parent row's depth + 1)
    games: int
    wins: int
    draws: int
    losses: int
    eval_after: Stat  # the player's eval after move `opening_move_number`, in pawns
    in_repertoire: bool | None  # every move of the row in the repertoire; None without a file
    fen: str  # the position after the row


@dataclass
class Tree:
    rows: list[TreeRow]
    min_games: int  # `openings.tree_min_games`, for the "no move with at least N games" message
    games: int  # games of the colour the tree is built from


@dataclass
class ExitGroup:
    """The player's exits with one move in one position."""

    move_number: int
    san: str
    uci: str
    fen: str  # the position before the move
    repertoire_moves: list[str]
    games: int
    score: Stat  # wins plus half the draws, in %
    eval_change: Stat  # the player's eval after the move minus before it, in pawns
    win_drop: float  # total win% lost over the games
    by_player: bool = True  # the player left the repertoire, not the opponent


@dataclass
class Tiles:
    games: int
    score: Stat
    eval_after: Stat
    still_in: Stat | str | None  # % of games in repertoire at `repertoire.check_move`; PENDING; None without a file
    costliest: ExitGroup | None  # the player's exit with the largest total win% drop


def _mean(values: list[float]) -> Stat:
    return Stat(statistics.fmean(values) if values else None, len(values))


def _score(results: list[str | None]) -> Stat:
    points = sum(1.0 if result == "win" else 0.5 if result == "draw" else 0.0 for result in results)
    return Stat(100 * points / len(results) if results else None, len(results))


def load_games(conn: sqlite3.Connection, game_ids: list[int]) -> list[OpeningGame]:
    """The games `game_ids` (in that order) with their moves and exits; unknown ids are skipped."""
    games = []
    for game_id in game_ids:
        row = conn.execute("SELECT color, result FROM games WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            continue
        color = row[0] or "white"
        game = OpeningGame(game_id, color, row[1])
        for values in conn.execute(
            f"SELECT {', '.join(_MOVE_COLUMNS)} FROM moves WHERE game_id = ? ORDER BY ply", (game_id,)
        ):
            data = dict(zip(_MOVE_COLUMNS, values))
            game.plies.append(PlyFacts(
                **data, clock_after=None, time_spent=None, tension=None, best_move_uci=None, win_before=None,
                win_after=None, quality=None, player_color=color))
        found = conn.execute(
            "SELECT ply, by_player, san, uci, repertoire_moves_json FROM repertoire_exits WHERE game_id = ?",
            (game_id,),
        ).fetchone()
        if found is not None:
            game.exit = repertoire.Exit(ply=found[0], by_player=bool(found[1]), san=found[2], uci=found[3],
                                        repertoire_moves=list(json.loads(found[4] or "[]")))
        games.append(game)
    return games


def lenses_pending(conn: sqlite3.Connection) -> bool:
    """Whether a `lenses` recompute is queued or running."""
    return conn.execute(
        "SELECT 1 FROM jobs WHERE kind = 'lenses' AND state IN ('queued', 'running') LIMIT 1"
    ).fetchone() is not None


def _eval_after(game: OpeningGame, settings: Settings) -> float | None:
    """The player's finite eval after move `opening_move_number`, or None."""
    end = game.ply(2 * int(settings.get("thresholds.opening_move_number")))
    value = player_eval(end) if end is not None else None
    return value if value is not None and math.isfinite(value) else None


def _eval_before(ply: PlyFacts) -> float | None:
    """The player's eval before the ply in pawns; None for a mate or no eval."""
    if ply.eval_before_mate is not None or ply.eval_before_cp is None:
        return None
    return (1 if ply.player_color == "white" else -1) * ply.eval_before_cp / 100


def _eval_change(ply: PlyFacts) -> float | None:
    before, after = _eval_before(ply), player_eval(ply)
    if before is None or after is None or not math.isfinite(after):
        return None
    return after - before


def _of_color(games: list[OpeningGame], color: str) -> list[OpeningGame]:
    return [game for game in games if game.color == color]


@dataclass
class _Node:
    uci: str
    san: str
    path: list[str]
    board_before: chess.Board
    games: list[OpeningGame] = field(default_factory=list)
    children: dict[str, "_Node"] = field(default_factory=dict)
    in_repertoire: bool | None = None


def label(start_ply: int, sans: list[str]) -> str:
    """The moves `sans`, the first played at ply `start_ply` (1 is White's first), with move numbers."""
    parts = []
    for offset, san in enumerate(sans):
        ply = start_ply + offset
        number = (ply + 1) // 2
        if ply % 2 == 1:
            parts.append(f"{number}. {san}")
        elif offset == 0:
            parts.append(f"{number}... {san}")
        else:
            parts.append(san)
    return " ".join(parts)


def tree(games: list[OpeningGame], color: str, settings: Settings, index: repertoire.Repertoire | None) -> Tree:
    """The opening tree of `color` down to `thresholds.opening_move_number` full moves.

    A node is a move path from the start position (two move orders to one position
    are two nodes); only `in_repertoire` is looked up by position. Nodes with fewer
    than `openings.tree_min_games` games are left out; a node whose only kept child
    has the same games and the same `in_repertoire` is merged with it into one row.
    """
    chosen = _of_color(games, color)
    min_games = int(settings.get("openings.tree_min_games"))
    last_ply = 2 * int(settings.get("thresholds.opening_move_number"))
    root = _Node("", "", [], chess.Board())
    for game in chosen:
        node = root
        for ply in game.plies:
            if ply.ply > last_ply:
                break
            child = node.children.get(ply.uci)
            if child is None:
                board = ply.board_before()
                known = None if index is None else ply.uci in index.moves.get(fen_key(board), set())
                child = _Node(ply.uci, ply.san, node.path + [ply.uci], board, in_repertoire=known)
                node.children[ply.uci] = child
            child.games.append(game)
            node = child

    def kept(node: _Node) -> list[_Node]:
        found = [child for child in node.children.values() if len(child.games) >= min_games]
        return sorted(found, key=lambda child: (-len(child.games), child.path))

    rows: list[TreeRow] = []

    def add(node: _Node, parent: str | None, depth: int) -> None:
        sans = [node.san]
        last = node
        while True:
            following = kept(last)
            if (len(following) == 1 and len(following[0].games) == len(last.games)
                    and following[0].in_repertoire == node.in_repertoire):
                last = following[0]
                sans.append(last.san)
                continue
            break
        board = last.board_before.copy(stack=False)
        board.push_uci(last.uci)
        results = [game.result for game in node.games]
        evals = [value for value in (_eval_after(game, settings) for game in node.games) if value is not None]
        key = ".".join(last.path)
        rows.append(TreeRow(
            key=key, parent=parent, moves=list(last.path), sans=sans, label=label(len(node.path), sans),
            depth=depth, games=len(node.games), wins=results.count("win"), draws=results.count("draw"),
            losses=results.count("loss"), eval_after=_mean(evals), in_repertoire=node.in_repertoire,
            fen=board.fen()))
        children = kept(last)
        # A row is always indented under its parent row, so a line split where the repertoire
        # flag changes still reads as the continuation it is.
        for child in children:
            add(child, key, depth + 1)

    tops = kept(root)
    for top in tops:
        add(top, None, 0)
    return Tree(rows=rows, min_games=min_games, games=len(chosen))


def _exit_groups(games: list[OpeningGame], players_only: bool = True) -> list[ExitGroup]:
    """The exits (the player's only, unless `players_only` is False) grouped by position and move,
    most games first."""
    grouped: dict[tuple[str, str], list[tuple[OpeningGame, PlyFacts]]] = {}
    for game in games:
        if game.exit is None or (players_only and not game.exit.by_player):
            continue
        ply = game.ply(game.exit.ply)
        if ply is None:
            continue
        grouped.setdefault((fen_key(ply.board_before()), game.exit.uci), []).append((game, ply))
    groups = []
    for items in grouped.values():
        first_game, first_ply = items[0]
        changes = [value for value in (_eval_change(ply) for _, ply in items) if value is not None]
        groups.append(ExitGroup(
            move_number=first_ply.move_number, san=first_game.exit.san, uci=first_game.exit.uci,
            fen=first_ply.fen_before, repertoire_moves=list(first_game.exit.repertoire_moves), games=len(items),
            score=_score([game.result for game, _ in items]), eval_change=_mean(changes),
            win_drop=sum(ply.win_drop or 0.0 for _, ply in items), by_player=first_game.exit.by_player))
    groups.sort(key=lambda group: (-group.games, group.move_number, group.san))
    return groups


def exits(games: list[OpeningGame], color: str, settings: Settings) -> list[ExitGroup]:
    """"Where you leave it": the player's most common exits, at most `openings.exits_shown`."""
    return _exit_groups(_of_color(games, color))[: int(settings.get("openings.exits_shown"))]


def all_exits(games: list[OpeningGame], color: str, settings: Settings) -> list[ExitGroup]:
    """The most common exits by either side, at most `openings.exits_shown` (for the report)."""
    return _exit_groups(_of_color(games, color), players_only=False)[: int(settings.get("openings.exits_shown"))]


def _still_in(games: list[OpeningGame], settings: Settings) -> Stat:
    """% of games not left (by anyone) on or before move `repertoire.check_move`."""
    check = int(settings.get("repertoire.check_move"))
    inside = sum(1 for game in games if game.exit is None or (game.exit.ply + 1) // 2 > check)
    return Stat(100 * inside / len(games) if games else None, len(games))


def tiles(games: list[OpeningGame], color: str, settings: Settings, index: repertoire.Repertoire | None,
          pending: bool = False) -> Tiles:
    """Score, eval after the opening, share still in repertoire and the most expensive deviation."""
    chosen = _of_color(games, color)
    evals = [value for value in (_eval_after(game, settings) for game in chosen) if value is not None]
    if index is None:
        still_in: Stat | str | None = None
    elif pending:
        still_in = PENDING
    else:
        still_in = _still_in(chosen, settings)
    groups = _exit_groups(chosen) if index is not None else []
    costliest = max(groups, key=lambda group: group.win_drop, default=None)
    return Tiles(games=len(chosen), score=_score([game.result for game in chosen]), eval_after=_mean(evals),
                 still_in=still_in, costliest=costliest)
