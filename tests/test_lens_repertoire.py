"""Plan 022 M2: repertoire exits and the "Left repertoire" category."""

from __future__ import annotations

import json
from pathlib import Path

import chess

from chess_coach import db as db_module
from chess_coach import repertoire
from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.lenses.run import run_lenses
from chess_coach.settings import Settings
from test_jobs import _insert_analyzed_game

FIXTURES = Path(__file__).parent / "fixtures"
WHITE_FILE = FIXTURES / "repertoire_white.pgn"


def _index():
    return repertoire.load_index(WHITE_FILE.read_text(encoding="utf-8"))


def _moves(sans, start=None, drops=None):
    """(ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality) per move."""
    board = chess.Board(start) if start else chess.Board()
    drops = drops or {}
    out = []
    for number, san in enumerate(sans, start=1):
        move = board.parse_san(san)
        color = "white" if board.turn == chess.WHITE else "black"
        drop = drops.get(number, 0.0)
        out.append((number, color, san, move.uci(), board.fen(), 50.0, 50.0 - drop, drop, None))
        board.push(move)
    return out


def _facts(sans, color="white", start=None):
    plies = [PlyFacts(ply=ply, color=c, san=san, uci=uci, fen_before=fen, clock_after=None, time_spent=None,
                      tension=None, eval_before_cp=None, eval_before_mate=None, eval_after_cp=None,
                      eval_after_mate=None, best_move_uci=None, win_before=wb, win_after=wa, win_drop=wd,
                      quality=q, player_color=color, phase="opening")
             for ply, c, san, uci, fen, wb, wa, wd, q in _moves(sans, start)]
    return GameFacts(game_id=1, profile_id=1, color=color, result="draw", player_rating=1500,
                     opponent_rating=1500, plies=plies)


def _san(sans, move):
    board = chess.Board()
    for san in sans:
        board.push_san(san)
    return board.san(board.parse_san(move))


def _exit_row(game_id):
    conn = db_module.connect()
    try:
        return conn.execute(
            "SELECT ply, by_player, san, uci, repertoire_moves_json FROM repertoire_exits WHERE game_id = ?",
            (game_id,)).fetchone()
    finally:
        conn.close()


def _rows(game_id):
    conn = db_module.connect()
    try:
        return conn.execute("SELECT ply, lens, category, details_json FROM mistakes WHERE game_id = ? ORDER BY ply",
                            (game_id,)).fetchall()
    finally:
        conn.close()


def _run(game_id, lenses=()):
    conn = db_module.connect()
    try:
        return run_lenses(conn, game_id, Settings.load(), "test-engine", lenses=list(lenses))
    finally:
        conn.close()


def test_player_exit():
    # The repertoire plays 2.c4 after 1.d4 d5; the player plays 2.Bf4.
    found = repertoire.find_exit(_facts(["d4", "d5", "Bf4", "Nf6"]), _index())

    assert found is not None
    assert found.ply == 3
    assert found.by_player is True
    assert found.san == "Bf4"
    assert found.uci == "c1f4"
    assert found.repertoire_moves == [_san(["d4", "d5"], "c4")]


def test_opponent_exit(data_dir):
    # The repertoire answers 1.d4 with ...d5 or ...Nf6; the opponent plays 1...e5.
    found = repertoire.find_exit(_facts(["d4", "e5", "dxe5"]), _index())

    assert found is not None
    assert (found.ply, found.by_player, found.san) == (2, False, "e5")
    assert sorted(found.repertoire_moves) == sorted([_san(["d4"], "d5"), _san(["d4"], "Nf6")])

    # In the database: the exit is stored, and the player's later mistake is no "Left repertoire".
    repertoire.save("white", WHITE_FILE.read_bytes())
    game_id = _insert_analyzed_game("lichess", "alice", "opp-exit", _moves(["d4", "e5", "dxe5"], drops={3: 25.0}))
    _run(game_id)
    assert _exit_row(game_id)[:3] == (2, 0, "e5")
    assert [row[2] for row in _rows(game_id)] == ["other_opening"]


def test_transposition():
    # 1.d4 d5 2.c4 e6 3.Nc3 Nf6 reaches the second game's position after 3...d5,
    # where only that order has 4.Bg5: no exit, and the line then ends.
    facts = _facts(["d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5", "Be7", "e3"])
    assert repertoire.find_exit(facts, _index()) is None

    # The same position, and a move the file does not have there, is an exit.
    found = repertoire.find_exit(_facts(["d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bf4"]), _index())
    assert (found.ply, found.by_player, found.san) == (7, True, "Bf4")
    assert found.repertoire_moves == ["Bg5"]


def test_line_end_and_no_file(data_dir):
    index = _index()
    # Past the end of the 3.Bc4 line.
    assert repertoire.find_exit(_facts(["e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "c3"]), index) is None
    # A game from a position the file never reaches.
    after_c4 = "rnbqkbnr/pppppppp/8/8/2P5/8/PP1PPPPP/RNBQKBNR b KQkq - 0 1"
    assert repertoire.find_exit(_facts(["e5", "Nc3"], start=after_c4), index) is None

    # No White file: no exit row, even for a game that would leave the repertoire.
    game_id = _insert_analyzed_game("lichess", "alice", "no-file", _moves(["d4", "d5", "Bf4"]))
    _run(game_id)
    assert _exit_row(game_id) is None
    # A Black file does not count for a White game.
    repertoire.save("black", WHITE_FILE.read_bytes())
    _run(game_id)
    assert _exit_row(game_id) is None


def test_category_priority(data_dir):
    repertoire.save("white", WHITE_FILE.read_bytes())
    sans = ["d4", "d5", "Bf4"]

    # A mistake (25 pp) that leaves the repertoire, no other category: "Left repertoire".
    mistake = _insert_analyzed_game("lichess", "alice", "exit-mistake", _moves(sans, drops={3: 25.0}))
    _run(mistake)
    rows = _rows(mistake)
    assert [row[:3] for row in rows] == [(3, "opening", "left_repertoire")]
    assert json.loads(rows[0][3])["repertoire_moves"] == [_san(["d4", "d5"], "c4")]
    assert _exit_row(mistake)[:2] == (3, 1)

    # The same move with a Missed opponent threat candidate keeps that category.
    def threat(facts, settings):
        return [Candidate(ply=3, lens="tactics", category="missed_opponent_threat")]

    _run(mistake, [threat])
    assert [row[:3] for row in _rows(mistake)] == [(3, "tactics", "missed_opponent_threat")]

    # An inaccuracy (12 pp) below lenses.min_quality: no row, but the exit is kept.
    mild = _insert_analyzed_game("lichess", "alice", "exit-mild", _moves(sans, drops={3: 12.0}))
    _run(mild)
    assert _rows(mild) == []
    assert _exit_row(mild)[:3] == (3, 1, "Bf4")
