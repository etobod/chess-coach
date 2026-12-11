"""Plan 022 M1: reading and storing repertoire files."""

from __future__ import annotations

from pathlib import Path

import chess
import pytest

from chess_coach import repertoire
from chess_coach.engine.evaluate import fen_key
from chess_coach.repertoire import RepertoireError
from chess_coach.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures"
WHITE_FILE = FIXTURES / "repertoire_white.pgn"

# The fixture's lines, written out by hand from the plan (M1 Fixture).
LINES = [
    ["d4", "d5", "c4", "e6", "Nc3", "Nf6"],
    ["e4", "e5", "Nf3", "Nc6", "Bc4"],
    ["e4", "e5", "Nf3", "Nc6", "Bb5"],
    ["d4", "Nf6", "c4", "e6", "Nc3", "d5", "Bg5"],
]


def _board(sans: list[str]) -> chess.Board:
    board = chess.Board()
    for san in sans:
        board.push_san(san)
    return board


def _key(sans: list[str]) -> str:
    return fen_key(_board(sans))


def _uci(sans: list[str], san: str) -> str:
    return _board(sans).parse_san(san).uci()


def test_index():
    index = repertoire.load_index(WHITE_FILE.read_text(encoding="utf-8"))

    assert index.lines == 4
    # Every move of every variation, in the position it is played from.
    for line in LINES:
        for number, san in enumerate(line):
            before = line[:number]
            assert _uci(before, san) in index.moves[_key(before)], (line, san)
            assert _key(line[: number + 1]) in index.positions
    assert index.moves[_key([])] == {_uci([], "d4"), _uci([], "e4")}
    assert index.moves[_key(["d4"])] == {_uci(["d4"], "d5"), _uci(["d4"], "Nf6")}
    assert index.moves[_key(["e4", "e5", "Nf3", "Nc6"])] == {
        _uci(["e4", "e5", "Nf3", "Nc6"], "Bc4"), _uci(["e4", "e5", "Nf3", "Nc6"], "Bb5")}
    # The transposition: both move orders reach one position, which has the second game's move.
    first, second = LINES[0], LINES[3][:6]
    assert _key(first) == _key(second)
    assert index.moves[_key(first)] == {_uci(second, "Bg5")}
    # The last position of a line is known but has no repertoire move.
    for leaf in (LINES[1], LINES[2], LINES[3]):
        assert _key(leaf) in index.positions
        assert _key(leaf) not in index.moves
    # A position the file never reaches.
    assert _key(["c4"]) not in index.positions


def test_bad_file(data_dir):
    with pytest.raises(RepertoireError):
        repertoire.load_index("This is a shopping list, not a chess game: eggs, milk, bread.")
    with pytest.raises(RepertoireError):
        repertoire.load_index('[Event "Empty"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n*\n')
    with pytest.raises(RepertoireError):
        repertoire.load_index("1. e4 (1. d4 d5 2. Ke5 Nf6) 1... e5 2. Nf3 *\n")

    # Polish letters cp1252 has (it lacks ł, ś, ż).
    polish = '[Event "Repertuar"]\n\n1. e4 {wybór otwarcia, ruch główny} e5 2. Nf3 *\n'.replace("ł", "l")
    cp1252 = polish.encode("cp1252")
    with pytest.raises(UnicodeDecodeError):
        cp1252.decode("utf-8")
    repertoire.save("white", cp1252)
    assert repertoire.load("white").lines == 1

    bom = "﻿" + '[Event "BOM"]\n\n1. d4 d5 (1... Nf6) *\n'
    repertoire.save("black", bom.encode("utf-8"))
    assert repertoire.load("black").lines == 2


def test_save_and_clear(data_dir):
    assert repertoire.load("white") is None
    assert repertoire.info("white") is None

    data = WHITE_FILE.read_bytes()
    repertoire.save("white", data)
    stored = data_dir / "repertoire" / "white.pgn"
    assert stored.is_file()
    assert stored.read_bytes() == data
    assert repertoire.load("white").lines == 4
    assert repertoire.info("white")["lines"] == 4
    assert repertoire.info("white")["updated"] is not None
    assert repertoire.load("black") is None

    # A bad file keeps the previous one.
    with pytest.raises(RepertoireError):
        repertoire.save("white", b"1. e4 e5 2. Ke7 *\n")
    assert stored.read_bytes() == data

    # A file over the size limit keeps the previous one too.
    settings = Settings.load()
    settings.set("repertoire.max_file_kb", 1)
    settings.save()
    big = b'[Event "Big"]\n\n1. e4 {' + b"x" * 1100 + b"} e5 *\n"
    assert len(big) > 1024
    with pytest.raises(RepertoireError):
        repertoire.save("white", big)
    assert stored.read_bytes() == data
    assert repertoire.load("white").lines == 4

    repertoire.clear("white")
    assert not stored.exists()
    assert repertoire.load("white") is None
    assert repertoire.info("white") is None
