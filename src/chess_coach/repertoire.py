"""The player's opening repertoire: one PGN file with variations per colour.

The files live in `data_dir()/repertoire/` as `white.pgn` and `black.pgn`. A file is
read into an index by position (the first four FEN fields, as `fen_key`), so a move
order that transposes into a repertoire position counts as in the repertoire.
"""

from __future__ import annotations

import io
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import chess
import chess.pgn

from chess_coach import paths
from chess_coach.engine.evaluate import fen_key
from chess_coach.settings import Settings

if TYPE_CHECKING:
    from chess_coach.lenses.facts import GameFacts

COLORS = ("white", "black")
FOLDER = "repertoire"


class RepertoireError(ValueError):
    """A repertoire file that cannot be used: unreadable, without moves, too large."""


class RepertoireTooLarge(RepertoireError):
    """A file over `repertoire.max_file_kb`; `limit_kb` is that limit."""

    def __init__(self, limit_kb: int) -> None:
        super().__init__(f"the file is larger than {limit_kb} KB (repertoire.max_file_kb)")
        self.limit_kb = limit_kb


@dataclass
class Repertoire:
    # Position key -> the UCI moves the repertoire plays there.
    moves: dict[str, set[str]] = field(default_factory=dict)
    # Every position key the file reaches, line ends included.
    positions: set[str] = field(default_factory=set)
    # Number of leaf variations.
    lines: int = 0


def decode(data: bytes) -> str:
    """The file's text: UTF-8 (with or without a BOM), else cp1252 (Windows tools)."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError:
        raise RepertoireError("the file is not a text file") from None


def load_index(pgn_text: str) -> Repertoire:
    """Read every game and variation of `pgn_text`; `RepertoireError` when it cannot be used."""
    index = Repertoire()
    handle = io.StringIO(pgn_text)
    number = 0
    move_count = 0
    while True:
        try:
            game = chess.pgn.read_game(handle)
        except (ValueError, IndexError) as error:
            raise RepertoireError(f"game {number + 1}: {error}") from None
        if game is None:
            break
        number += 1
        if game.errors:
            raise RepertoireError(f"game {number}: {game.errors[0]}")
        try:
            start = game.board()
        except ValueError as error:
            raise RepertoireError(f"game {number}: bad start position ({error})") from None
        index.positions.add(fen_key(start))
        stack = [(game, start)]
        while stack:
            node, board = stack.pop()
            if not node.variations:
                if node is not game:
                    index.lines += 1
                continue
            key = fen_key(board)
            for child in node.variations:
                after = board.copy(stack=False)
                after.push(child.move)
                index.moves.setdefault(key, set()).add(child.move.uci())
                index.positions.add(fen_key(after))
                move_count += 1
                stack.append((child, after))
    if move_count == 0:
        raise RepertoireError("the file holds no chess move" if number else "the file holds no PGN game")
    return index


def folder() -> Path:
    return paths.data_dir() / FOLDER


def path(color: str) -> Path:
    if color not in COLORS:
        raise ValueError(f"unknown colour {color!r}")
    return folder() / f"{color}.pgn"


def save(color: str, data: bytes, settings: Settings | None = None) -> Repertoire:
    """Check and store the colour's file atomically; on any error the old file stays."""
    target = path(color)
    settings = settings if settings is not None else Settings.load()
    limit_kb = int(settings.get("repertoire.max_file_kb"))
    if len(data) > limit_kb * 1024:
        raise RepertoireTooLarge(limit_kb)
    index = load_index(decode(data))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return index


def clear(color: str) -> bool:
    """Remove the colour's file; whether there was one."""
    try:
        path(color).unlink()
    except FileNotFoundError:
        return False
    return True


# Path -> (modification time, size, index): a file is read again only when it changed.
_CACHE: dict[str, tuple[int, int, Repertoire]] = {}


def load(color: str) -> Repertoire | None:
    """The colour's index, or None without a file; `RepertoireError` for a file that went bad."""
    target = path(color)
    try:
        stat = target.stat()
    except FileNotFoundError:
        return None
    cached = _CACHE.get(str(target))
    if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
        return cached[2]
    index = load_index(decode(target.read_bytes()))
    _CACHE[str(target)] = (stat.st_mtime_ns, stat.st_size, index)
    return index


def info(color: str) -> dict | None:
    """The file's line count and upload date (its modification time), or None without a file.

    `lines` is None and `error` names the cause when the stored file cannot be read.
    """
    target = path(color)
    try:
        stat = target.stat()
    except FileNotFoundError:
        return None
    try:
        index = load(color)
    except (RepertoireError, OSError) as error:
        return {"lines": None, "updated": datetime.fromtimestamp(stat.st_mtime), "error": str(error)}
    if index is None:
        return None
    return {"lines": index.lines, "updated": datetime.fromtimestamp(stat.st_mtime), "error": None}


@dataclass
class Exit:
    """The first move of a game outside the repertoire."""

    ply: int
    by_player: bool
    san: str
    uci: str
    # The moves the repertoire plays in that position, in SAN, sorted.
    repertoire_moves: list[str]


def find_exit(facts: "GameFacts", index: Repertoire) -> Exit | None:
    """The game's first exit from `index`, by the player or the opponent, or None.

    A ply is an exit when the repertoire has a move in the position before it and the
    position after it is nowhere in the file (so a transposition is no exit). A
    position without a repertoire move (a line's end, a start outside the file) ends
    the walk with no exit.
    """
    for ply in sorted(facts.plies, key=lambda item: item.ply):
        board = ply.board_before()
        known = index.moves.get(fen_key(board))
        if not known:
            return None
        move = chess.Move.from_uci(ply.uci)
        board.push(move)
        if fen_key(board) in index.positions:
            continue
        board.pop()
        return Exit(ply=ply.ply, by_player=ply.is_player, san=board.san(move), uci=ply.uci,
                    repertoire_moves=sorted(board.san(chess.Move.from_uci(uci)) for uci in known))
    return None
