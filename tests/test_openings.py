"""Plan 022 M4: the opening tree, the openings tiles and "Where you leave it" (criteria K1-K4)."""

import json
import math

import chess
import pytest

from chess_coach import db, jobs, openings, repertoire
from chess_coach.engine.evaluate import fen_key
from chess_coach.settings import Settings

# White repertoire of these tests: one line through 3...Nf6 4.Bg5, and 1.d4 Nf6 2.c4 ending there.
INDEX_TEXT = "1. d4 d5 2. c4 e6 3. Nc3 Nf6 4. Bg5 *\n\n1. d4 Nf6 2. c4 *\n"


def _index():
    return repertoire.load_index(INDEX_TEXT)


def _settings(**values):
    settings = Settings.load()
    base = {"thresholds.opening_move_number": 2, "openings.tree_min_games": 2, "openings.exits_shown": 5,
            "repertoire.check_move": 3}
    base.update(values)
    for key, value in base.items():
        settings.set(key, value)
    return settings


def _profile(conn):
    row = conn.execute("SELECT id FROM profiles WHERE source = 'lichess' AND username = 'alice'").fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid


def _store(sans, result, color="white", evals=None, drops=None, exit_at=None):
    """One analysed game; `evals` maps a ply to (eval before, eval after) in centipawns from White's side,
    `drops` a ply to its win% drop, `exit_at` is (ply, by_player, repertoire moves in SAN)."""
    evals, drops = evals or {}, drops or {}
    conn = db.connect()
    try:
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, color, result, pgn, analyzed_at, analysis_engine_key)"
            " VALUES (?, ?, ?, ?, '', '2026-12-01T00:00:00Z', 'test-engine')",
            (_profile(conn), f"g{conn.execute('SELECT COUNT(*) FROM games').fetchone()[0]}", color, result),
        ).lastrowid
        board = chess.Board()
        played = {}
        for ply, san in enumerate(sans, start=1):
            move = board.parse_san(san)
            before, after = evals.get(ply, (None, None))
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, eval_before_cp, eval_after_cp,"
                " win_drop) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (game_id, ply, "white" if board.turn == chess.WHITE else "black", san, move.uci(), board.fen(),
                 before, after, drops.get(ply)),
            )
            played[ply] = (san, move.uci())
            board.push(move)
        if exit_at is not None:
            ply, by_player, moves = exit_at
            san, uci = played[ply]
            conn.execute(
                "INSERT INTO repertoire_exits (game_id, ply, by_player, san, uci, repertoire_moves_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (game_id, ply, int(by_player), san, uci, json.dumps(moves)),
            )
        conn.commit()
        return game_id
    finally:
        conn.close()


def _load(ids):
    conn = db.connect()
    try:
        return openings.load_games(conn, ids)
    finally:
        conn.close()


def _uci(sans):
    board = chess.Board()
    out = []
    for san in sans:
        move = board.parse_san(san)
        out.append(move.uci())
        board.push(move)
    return out


def _key(sans):
    return ".".join(_uci(sans))


def _fen_after(sans):
    board = chess.Board()
    for san in sans:
        board.push_san(san)
    return board.fen()


def _rows(tree):
    return {row.key: row for row in tree.rows}


def test_tree(data_dir):
    ids = [
        _store(["d4", "d5", "c4", "e6", "Nc3"], "win", evals={4: (0, 30)}),
        _store(["d4", "d5", "c4", "e6"], "draw", evals={4: (0, 10)}),
        _store(["d4", "d5", "Bf4", "Nf6"], "loss", evals={4: (0, -50)}),
        _store(["d4", "Nf6", "c4", "e6"], "win", evals={4: (0, 20)}),
        _store(["d4", "Nf6", "c4", "e6"], "win", evals={4: (0, 40)}),
        _store(["c4", "e6", "d4", "Nf6"], "loss", evals={4: (0, 0)}),
        _store(["c4", "e6", "d4", "Nf6"], "draw", evals={4: (0, 0)}),
        _store(["e4", "e5"], "loss"),
        _store(["d4", "d5", "c4", "e6"], "win", color="black"),
    ]
    result = openings.tree(_load(ids), "white", _settings(), _index())

    d4, d5 = _key(["d4"]), _key(["d4", "d5"])
    qgd = _key(["d4", "d5", "c4", "e6"])
    nf6_c4 = _key(["d4", "Nf6", "c4"])
    nf6_e6 = _key(["d4", "Nf6", "c4", "e6"])
    english = _key(["c4", "e6", "d4", "Nf6"])
    assert [row.key for row in result.rows] == [d4, d5, qgd, nf6_c4, nf6_e6, english]
    rows = _rows(result)

    expected = {
        d4: (None, ["d4"], "1. d4", 0, 5, (3, 1, 1), True),
        d5: (d4, ["d5"], "1... d5", 1, 3, (1, 1, 1), True),
        qgd: (d5, ["c4", "e6"], "2. c4 e6", 2, 2, (1, 1, 0), True),
        nf6_c4: (d4, ["Nf6", "c4"], "1... Nf6 2. c4", 1, 2, (2, 0, 0), True),
        nf6_e6: (nf6_c4, ["e6"], "2... e6", 2, 2, (2, 0, 0), False),
        english: (None, ["c4", "e6", "d4", "Nf6"], "1. c4 e6 2. d4 Nf6", 0, 2, (0, 1, 1), False),
    }
    for key, (parent, sans, label, depth, games, wdl, flag) in expected.items():
        row = rows[key]
        assert (row.parent, row.sans, row.label, row.depth, row.games) == (parent, sans, label, depth, games), key
        assert (row.wins, row.draws, row.losses) == wdl, key
        assert row.in_repertoire is flag, key
        assert row.moves == key.split("."), key
    assert rows[d4].eval_after.base == 5
    assert rows[d4].eval_after.value == pytest.approx((0.3 + 0.1 - 0.5 + 0.2 + 0.4) / 5)
    assert rows[d5].eval_after.value == pytest.approx((0.3 + 0.1 - 0.5) / 3)
    assert rows[english].eval_after.value == pytest.approx(0.0)

    # The transposed pair reaches one position as two nodes.
    same = fen_key(chess.Board(_fen_after(["d4", "Nf6", "c4", "e6"])))
    assert fen_key(chess.Board(rows[nf6_e6].fen)) == fen_key(chess.Board(rows[english].fen)) == same
    # Nothing past move 2 (3.Nc3 of the first game), nothing below 2 games (1.e4, 2.Bf4).
    assert all(len(row.moves) <= 4 for row in result.rows)
    assert _key(["e4"]) not in rows and _key(["d4", "d5", "Bf4"]) not in rows
    assert result.min_games == 2
    assert result.games == 8


def test_tiles(data_dir):
    repertoire_c4 = ["c4"]
    ids = [
        # Out: the player's exit on move 2, before the check move 3.
        _store(["d4", "d5", "Bf4", "Nf6"], "win", evals={3: (20, -10), 4: (-10, -20)}, drops={3: 15.0},
               exit_at=(3, True, repertoire_c4)),
        _store(["d4", "d5", "Bf4"], "loss", evals={3: (20, 0)}, drops={3: 10.0}, exit_at=(3, True, repertoire_c4)),
        _store(["d4", "d5", "Nf3", "Nf6"], "loss", evals={3: (20, 10), 4: (10, 5)}, drops={3: 20.0},
               exit_at=(3, True, repertoire_c4)),
        # Out: the opponent's exit on move 3, the check move itself.
        _store(["d4", "d5", "c4", "e6", "Nc3", "c6"], "loss", evals={4: (0, 30)}, exit_at=(6, False, ["Nf6"])),
        # In: the player's exit on move 4, after the check move.
        _store(["d4", "d5", "c4", "e6", "Nc3", "Nf6", "Nf3"], "draw", evals={4: (0, 50)}, drops={7: 5.0},
               exit_at=(7, True, ["Bg5"])),
        # In: the line ends with no exit.
        _store(["d4", "Nf6", "c4", "e6"], "win", evals={4: (0, 10)}),
        # In: a short game with no exit.
        _store(["d4", "d5"], "draw"),
    ]
    games = _load(ids)
    settings = _settings()
    result = openings.tiles(games, "white", settings, _index())

    assert result.games == 7
    assert result.score.base == 7
    assert result.score.value == pytest.approx(100 * (2 + 0.5 * 2) / 7)
    # Eval after move 2 (ply 4) where the game has one: games 1, 3, 4, 5, 6.
    assert result.eval_after.base == 5
    assert result.eval_after.value == pytest.approx((-0.2 + 0.05 + 0.3 + 0.5 + 0.1) / 5)
    assert result.still_in.base == 7
    assert result.still_in.value == pytest.approx(100 * 3 / 7)

    costliest = result.costliest
    assert (costliest.move_number, costliest.san, costliest.uci) == (2, "Bf4", "c1f4")
    assert costliest.repertoire_moves == ["c4"]
    assert costliest.games == 2
    assert costliest.win_drop == pytest.approx(25.0)
    assert costliest.eval_change.base == 2
    assert costliest.eval_change.value == pytest.approx((-0.3 - 0.2) / 2)
    assert costliest.fen == _fen_after(["d4", "d5"])

    assert openings.tiles(games, "white", settings, _index(), pending=True).still_in == openings.PENDING

    # A queued lenses job is what makes the page pass `pending`.
    conn = db.connect()
    try:
        assert openings.lenses_pending(conn) is False
        jobs.queue_new("lenses", {})
        assert openings.lenses_pending(conn) is True
        conn.execute("UPDATE jobs SET state = 'running' WHERE kind = 'lenses'")
        conn.commit()
        assert openings.lenses_pending(conn) is True
        conn.execute("UPDATE jobs SET state = 'done' WHERE kind = 'lenses'")
        conn.commit()
        assert openings.lenses_pending(conn) is False
    finally:
        conn.close()


def test_exits(data_dir):
    ids = [
        _store(["d4", "d5", "Bf4"], "win", evals={3: (20, 0)}, exit_at=(3, True, ["c4"])),
        _store(["d4", "d5", "Bf4"], "draw", evals={3: (20, 10)}, exit_at=(3, True, ["c4"])),
        _store(["d4", "d5", "Bf4"], "loss", evals={3: (20, -20)}, exit_at=(3, True, ["c4"])),
        _store(["d4", "d5", "Nf3"], "win", evals={3: (20, 20)}, exit_at=(3, True, ["c4"])),
        _store(["d4", "d5", "Nf3"], "win", evals={3: (20, 0)}, exit_at=(3, True, ["c4"])),
        _store(["d4", "Nf6", "Bg5"], "win", exit_at=(3, True, ["c4"])),
    ] + [_store(["d4", "e5"], "win", exit_at=(2, False, ["Nf6", "d5"])) for _ in range(4)]
    games = _load(ids)

    found = openings.exits(games, "white", _settings(**{"openings.exits_shown": 2}))
    assert [(item.san, item.games) for item in found] == [("Bf4", 3), ("Nf3", 2)]
    first, second = found
    assert (first.move_number, first.uci, first.repertoire_moves) == (2, "c1f4", ["c4"])
    assert first.score.base == 3 and first.score.value == pytest.approx(50.0)
    assert first.eval_change.base == 3
    assert first.eval_change.value == pytest.approx((-0.2 - 0.1 - 0.4) / 3)
    assert second.score.value == pytest.approx(100.0)
    assert second.fen == _fen_after(["d4", "d5"])

    everything = openings.exits(games, "white", _settings(**{"openings.exits_shown": 10}))
    assert [item.san for item in everything] == ["Bf4", "Nf3", "Bg5"]
    assert all(item.san != "e5" for item in everything)


def test_no_file_no_games(data_dir):
    ids = [
        _store(["d4", "d5", "c4", "e6"], "win", evals={4: (0, 20)}),
        _store(["d4", "d5", "c4", "e6"], "loss", evals={4: (0, -20)}),
        _store(["d4", "Nf6"], "draw", evals={4: (0, 0)}),
    ]
    games = _load(ids)
    settings = _settings()

    # No repertoire file: the tree and tiles work, the repertoire values are None.
    tree = openings.tree(games, "white", settings, None)
    assert [row.label for row in tree.rows] == ["1. d4", "1... d5 2. c4 e6"]
    assert all(row.in_repertoire is None for row in tree.rows)
    assert tree.rows[0].games == 3
    tiles = openings.tiles(games, "white", settings, None)
    assert tiles.still_in is None
    assert tiles.costliest is None
    assert tiles.score.base == 3 and tiles.score.value == pytest.approx(50.0)

    # No games: every value empty.
    empty_tree = openings.tree([], "white", settings, _index())
    assert empty_tree.rows == [] and empty_tree.games == 0
    empty = openings.tiles([], "white", settings, _index())
    assert empty.games == 0
    assert empty.score.value is None and empty.score.base == 0
    assert empty.eval_after.value is None and empty.eval_after.base == 0
    assert empty.still_in.value is None and empty.still_in.base == 0
    assert empty.costliest is None
    assert openings.exits([], "white", settings) == []
    assert _load([]) == []

    # Every node below the cut-off: the tree is empty and says with which cut-off.
    high = openings.tree(games, "white", _settings(**{"openings.tree_min_games": 4}), _index())
    assert high.rows == [] and high.min_games == 4 and high.games == 3

    # Only the games passed in are counted.
    part = openings.tree(_load(ids[:2]), "white", settings, _index())
    assert part.games == 2
    assert [(row.label, row.games) for row in part.rows] == [("1. d4 d5 2. c4 e6", 2)]
    assert not math.isnan(part.rows[0].eval_after.value)
