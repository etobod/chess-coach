import json

import pytest

from chess_coach import db
from chess_coach.lenses import cost
from chess_coach.settings import Settings

START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


@pytest.fixture
def conn(data_dir):
    connection = db.connect()
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (2, 'lichess', 'bob')")
    connection.commit()
    yield connection
    connection.close()


def _game(conn, number, result, mistakes, profile_id=1):
    """A White game of the profile, analysed, with `mistakes` as (ply, category, win_before, win_drop)."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, pgn, analyzed_at,"
        " analysis_engine_key) VALUES (?, ?, ?, 'white', ?, '', '2026-12-01T00:00:00Z', 'e')",
        (profile_id, f"g{number}", f"2026-11-{number:02d}T12:00:00Z", result),
    ).lastrowid
    for ply, category, win_before, win_drop in mistakes:
        quality = "blunder" if win_drop >= 30 else "mistake"
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
            " VALUES (?, ?, 'white', 'e4', 'e2e4', ?, ?, ?, ?, ?)",
            (game_id, ply, START, win_before, win_before - win_drop, win_drop, quality),
        )
        conn.execute(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, 'tactics', ?, ?, ?)",
            (game_id, ply, category, quality, json.dumps({"win_drop": win_drop})),
        )
    conn.commit()
    return game_id


def _three_games(conn):
    # Lost from a winning position (75%): the blunder decided it; the smaller mistake did not.
    _game(conn, 1, "loss", [(21, "hasty_move", 75.0, 40.0), (31, "missed_opponent_threat", 35.0, 22.0)])
    # Drawn, the mistake from 50%: a draw was the band's result anyway.
    _game(conn, 2, "draw", [(15, "missed_own_chance", 50.0, 25.0)])
    # Won despite a blunder.
    _game(conn, 3, "win", [(17, "bad_exchange", 60.0, 35.0)])


def test_category_costs(conn):
    _three_games(conn)
    # Another profile's game is not counted.
    _game(conn, 4, "loss", [(21, "hasty_move", 90.0, 50.0)], profile_id=2)
    settings = Settings()

    costs = cost.category_costs(conn, 1, settings)
    assert set(costs) == {"hasty_move", "missed_opponent_threat", "missed_own_chance", "bad_exchange"}
    hasty = costs["hasty_move"]
    assert (hasty.mistakes, hasty.games, hasty.win_pct_lost, hasty.rating_points, hasty.decided_games) == (
        1, 1, pytest.approx(40.0), pytest.approx(20.0), 1)
    threat = costs["missed_opponent_threat"]
    assert (threat.mistakes, threat.games, threat.win_pct_lost, threat.rating_points, threat.decided_games) == (
        1, 1, pytest.approx(22.0), 0, 0)
    assert costs["missed_own_chance"].rating_points == 0
    assert costs["missed_own_chance"].win_pct_lost == pytest.approx(25.0)
    assert costs["bad_exchange"].rating_points == 0
    assert costs["bad_exchange"].win_pct_lost == pytest.approx(35.0)

    settings.set("lenses.cost_k", 10)
    assert cost.category_costs(conn, 1, settings)["hasty_move"].rating_points == pytest.approx(10.0)


def test_bands(conn):
    # Lost; the decisive mistake from 65%: a draw band by default (70 / 30), so half a point lost.
    _game(conn, 1, "loss", [(21, "hasty_move", 65.0, 40.0)])
    settings = Settings()
    assert cost.category_costs(conn, 1, settings)["hasty_move"].rating_points == pytest.approx(10.0)

    settings.set("lenses.band_win_pct", 60)
    assert cost.category_costs(conn, 1, settings)["hasty_move"].rating_points == pytest.approx(20.0)

    settings = Settings()
    settings.set("lenses.band_win_pct", 80)
    settings.set("lenses.band_loss_pct", 70)
    lost_band = cost.category_costs(conn, 1, settings)["hasty_move"]
    assert (lost_band.rating_points, lost_band.decided_games) == (0, 0)

    # `last` counts only the newest games.
    _game(conn, 2, "draw", [(15, "bad_exchange", 50.0, 25.0)])
    newest = cost.category_costs(conn, 1, Settings(), last=1)
    assert set(newest) == {"bad_exchange"}
    assert newest["bad_exchange"].games == 1
    both = cost.category_costs(conn, 1, Settings(), last=2)
    assert set(both) == {"bad_exchange", "hasty_move"}
