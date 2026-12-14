from pathlib import Path

import chess
import pytest

from chess_coach import pgn
from chess_coach.pgn import PgnError, read_game

FIXTURES = Path(__file__).parent / "fixtures"


def _field(obj, name):
    # The plan does not fix whether the game and its plies are objects or
    # mappings; accept both, the field names come from the M5 description.
    if isinstance(obj, dict):
        return obj[name]
    return getattr(obj, name)


def _plies(game):
    return _field(game, "plies")


def _read(fixtures_dir, name):
    return read_game((fixtures_dir / name).read_text(encoding="utf-8"))


def test_time_spent_with_increment(fixtures_dir):
    plies = _plies(_read(fixtures_dir, "clock_rapid.pgn"))

    # Clocks after each ply, in seconds, from the [%clk] comments.
    expected_clocks = [600, 598.5, 590, 580, 592, 570.2, 560, 571, 570, 560]
    assert len(plies) == len(expected_clocks)
    clocks = [_field(p, "clock") for p in plies]
    assert all(c is not None for c in clocks)
    assert clocks == pytest.approx(expected_clocks)

    # TimeControl 600+5. Time spent = mover's previous clock - clock after + 5,
    # never below 0. Worked out by hand (ply numbers are 1-based):
    # ply 4 (black Nc6): 598.5 - 580   + 5 = 23.5
    # ply 5 (white Bb5): 590   - 592   + 5 = 3      (clock went up)
    # ply 6 (black a6):  580   - 570.2 + 5 = 14.8   (fractional clock)
    # ply 9 (white O-O): 560   - 570   + 5 = -5 -> 0 (clamped)
    assert _field(plies[3], "time_spent") == pytest.approx(23.5)
    assert _field(plies[4], "time_spent") == pytest.approx(3)
    assert _field(plies[5], "time_spent") == pytest.approx(14.8)
    assert _field(plies[8], "time_spent") == 0


def test_missing_clock_and_daily(fixtures_dir):
    no_clock = _plies(_read(fixtures_dir, "no_clock.pgn"))
    assert len(no_clock) == 7
    assert [_field(p, "clock") for p in no_clock] == [None] * 7
    assert [_field(p, "time_spent") for p in no_clock] == [None] * 7

    daily = _plies(_read(fixtures_dir, "daily.pgn"))
    assert len(daily) == 4
    assert [_field(p, "clock") for p in daily] == [None] * 4
    assert [_field(p, "time_spent") for p in daily] == [None] * 4


def test_broken_pgn_raises(fixtures_dir):
    with pytest.raises(PgnError):
        _read(fixtures_dir, "broken.pgn")

    with pytest.raises(PgnError):
        read_game("")

    # A real game can end before any move (lost on time): headers, no moves.
    no_moves = read_game('[White "a"]\n[Black "b"]\n[Result "0-1"]\n\n0-1\n')
    assert _plies(no_moves) == []

    text =(fixtures_dir / "clock_rapid.pgn").read_text(encoding="utf-8")
    unknown_tc = text.replace('[TimeControl "600+5"]', '[TimeControl "?"]')
    assert unknown_tc != text
    plies = _plies(read_game(unknown_tc))
    assert len(plies) == 10
    assert [_field(p, "time_spent") for p in plies] == [None] * 10


STARTING_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


def _read_fixture(name):
    return pgn.read_game((FIXTURES / name).read_text(encoding="utf-8"))


def test_first_move_uses_base():
    # TimeControl "600+5": base 600 s, increment 5 s.
    plies = _read_fixture("clock_rapid.pgn").plies
    # White's first move: clock 10:00 after it -> 600 - 600 + 5.
    assert plies[0].time_spent == pytest.approx(5.0)
    # Black's first move: clock 9:58.5 after it -> 600 - 598.5 + 5.
    assert plies[1].time_spent == pytest.approx(6.5)


def test_tension():
    start = pgn.read_game('[Result "*"]\n\n1. e4 d5 2. Nc3 *\n').plies
    # Starting position: nothing to capture or check for either side.
    assert start[0].tension is False
    # After 1. e4 d5 White can play exd5.
    assert start[2].tension is True

    quiet = pgn.read_game('[Result "*"]\n\n1. e4 e5 2. Nf3 Nc6 *\n').plies
    # After 2. Nf3 Black has no capture or check, but White threatens Nxe5.
    assert quiet[3].tension is True

    check = pgn.read_game(
        '[SetUp "1"]\n[FEN "7k/8/8/8/8/8/8/K6R b - - 0 1"]\n[Result "*"]\n\n1... Kg7 *\n'
    ).plies
    # Black is in check from the rook and has only king moves.
    assert check[0].tension is True


# Plan 083 AC-02. White's queen can take the d5 pawn, which the e6 pawn defends; no other
# capture or check exists for either side.
LOSING_CAPTURE_ONLY = "7k/6pp/4p3/3p4/8/8/8/K2Q4 w - - 0 30"
# White has the check Ra8+ and no capture.
CHECK_AVAILABLE = "4k3/8/8/8/8/8/8/R3K3 w - - 0 30"
# Black to move is in check from the e1 rook.
IN_CHECK = "4k3/8/8/8/8/8/8/4R1K1 b - - 0 30"


def test_tension_see_based():
    assert pgn.has_tension(chess.Board(LOSING_CAPTURE_ONLY), see_based=True) is False
    assert pgn.has_tension(chess.Board(LOSING_CAPTURE_ONLY), see_based=False) is True
    assert pgn.has_tension(chess.Board(LOSING_CAPTURE_ONLY)) is True
    for fen in (CHECK_AVAILABLE, IN_CHECK):
        for see_based in (True, False):
            assert pgn.has_tension(chess.Board(fen), see_based=see_based) is True, (fen, see_based)


def test_fen_and_moves():
    plies = _read_fixture("clock_rapid.pgn").plies
    assert plies[0].fen_before == STARTING_FEN
    assert [p.san for p in plies] == ["e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Bxc6", "dxc6", "O-O", "f6"]
    assert [p.uci for p in plies] == [
        "e2e4", "e7e5", "g1f3", "b8c6", "f1b5", "a7a6", "b5c6", "d7c6", "e1g1", "f7f6",
    ]
    assert [p.color for p in plies] == ["white", "black"] * 5
    # FEN before White's second move: after 1. e4 e5.
    assert plies[2].fen_before == "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
