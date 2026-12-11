import math

import pytest

from chess_coach.lenses import report
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

START_W = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
START_B = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"


def _ply(ply, time_spent=None, quality=None, win_drop=0.0, tension=False, clock_after=None, cp=0, mate=None,
         phase=None, win_before=50.0, best=None, uci=None, fen=None):
    white = ply % 2 == 1
    return PlyFacts(
        ply=ply, color="white" if white else "black", san="x", uci=uci or ("g1f3" if white else "g8f6"),
        fen_before=fen or (START_W if white else START_B), clock_after=clock_after, time_spent=time_spent,
        tension=tension, eval_before_cp=0, eval_before_mate=None, eval_after_cp=None if mate is not None else cp,
        eval_after_mate=mate, best_move_uci=best, win_before=win_before, win_after=win_before - (win_drop or 0.0),
        win_drop=win_drop, quality=quality, player_color="white",
        phase=phase or ("opening" if (ply + 1) // 2 <= 12 else "middlegame"),
    )


def _game(plies, game_id=1, result="loss", time_control="600+5", opening_name=None):
    return GameFacts(game_id=game_id, profile_id=1, color="white", result=result, player_rating=1500,
                     opponent_rating=1500, url=f"https://lichess.org/g{game_id}", time_control=time_control,
                     opening_name=opening_name, plies=plies)


def _stat(stat):
    return (pytest.approx(stat.value), stat.base)


def test_tactics_numbers():
    clocked = _game([
        _ply(1, time_spent=5.0),
        _ply(2, quality="blunder", win_drop=40.0),           # punished by ply 3
        _ply(3, time_spent=20.0),
        _ply(4),
        _ply(5, time_spent=4.0, quality="blunder", win_drop=35.0, tension=True),   # not punished by ply 6
        _ply(6, quality="mistake", win_drop=25.0),           # not punished by ply 7
        _ply(7, time_spent=30.0, quality="blunder", win_drop=30.0),                # punished by ply 8
        _ply(8),
        _ply(9, time_spent=10.0),
        _ply(10, quality="blunder", win_drop=40.0),          # not punished by ply 11
        _ply(11, time_spent=6.0, quality="mistake", win_drop=25.0, tension=True),
        _ply(12),
    ])
    # A daily game: no time numbers, but its blunder counts elsewhere.
    daily = _game([
        _ply(1), _ply(2), _ply(3), _ply(4),
        _ply(5, quality="blunder", win_drop=35.0, tension=True),   # punished by ply 6
        _ply(6),
    ], game_id=2, time_control="1/86400")

    numbers = report.tactics([clocked, daily], Settings())

    assert _stat(numbers["blunder_seconds"]) == (pytest.approx(17.0), 2)
    assert _stat(numbers["other_seconds"]) == (pytest.approx(10.25), 4)
    assert _stat(numbers["time_deviation"]) == (pytest.approx(math.sqrt(539.5 / 6)), 6)
    assert _stat(numbers["fast_blunder_share"]) == (pytest.approx(50.0), 2)
    assert _stat(numbers["fast_blunder_rate"]) == (pytest.approx(100 / 3), 3)
    assert _stat(numbers["slow_blunder_rate"]) == (pytest.approx(100 / 3), 3)
    assert _stat(numbers["tension_blunder_share"]) == (pytest.approx(200 / 3), 3)
    assert _stat(numbers["unpunished_opponent_mistakes"]) == (2, 3)
    assert _stat(numbers["luck"]) == (1, 3)
    assert _stat(numbers["awareness"]) == (1, 2)
    assert numbers["no_clock_games"] == 1

    # With a share of 0.7, ply 11's drop of 25 after the opponent's 40 is a punishment.
    settings = Settings()
    settings.set("lenses.own_chance_share", 0.7)
    assert _stat(report.tactics([clocked], settings)["awareness"]) == (0, 2)


def _pressure_game(game_id=1, time_control="600+5"):
    # The player's clock before each move: 600, 500, 300, 120, 100, 50.
    clocks = (500.0, 300.0, 120.0, 100.0, 50.0, 30.0)
    plies = []
    for index, clock in enumerate(clocks):
        ply = 1 + 2 * index
        quality = "blunder" if index in (1, 4) else None
        plies.append(_ply(ply, time_spent=1.0, clock_after=clock, quality=quality, win_drop=35.0 if quality else 0.0))
        plies.append(_ply(ply + 1))
    return _game(plies, game_id=game_id, time_control=time_control)


def test_time_pressure():
    games = [_pressure_game(), _pressure_game(2, time_control="1/86400")]
    settings = Settings()
    # Below 10% of 600 s plus 10 increments of 5 s: 110 s.
    numbers = report.time_pressure(games, settings)
    assert _stat(numbers["pressure_rate"]) == (pytest.approx(50.0), 2)
    assert _stat(numbers["calm_rate"]) == (pytest.approx(25.0), 4)
    assert numbers["no_clock_games"] == 1

    settings.set("lenses.time_pressure_pct", 20)  # 170 s
    numbers = report.time_pressure(games, settings)
    assert _stat(numbers["pressure_rate"]) == (pytest.approx(100 / 3), 3)
    assert _stat(numbers["calm_rate"]) == (pytest.approx(100 / 3), 3)

    settings = Settings()
    settings.set("lenses.time_pressure_increments", 0)  # 60 s
    numbers = report.time_pressure(games, settings)
    assert _stat(numbers["pressure_rate"]) == (pytest.approx(0.0), 1)
    assert _stat(numbers["calm_rate"]) == (pytest.approx(40.0), 5)


# Rook ending, White to move: a1a8 is check.
ROOK = "4k3/8/8/8/8/8/8/R3K3 w - - 0 40"


def _endgame_game(game_id, result, peak_cp, drops, opening_name="Italian Game", opening_cp=0, best="a1a8",
                  start_win=80.0):
    plies = [_ply(ply, cp=opening_cp if ply == 24 else 0) for ply in range(1, 61)]
    plies.append(_ply(61, cp=peak_cp, phase="endgame", fen=ROOK, win_before=60.0))
    plies.append(_ply(62, cp=peak_cp, phase="endgame"))
    for index, drop in enumerate(drops):
        ply = 63 + 2 * index
        plies.append(_ply(ply, win_drop=drop, phase="endgame", fen=ROOK, best=best, uci="a1a2",
                          win_before=start_win - 5 * index))
        plies.append(_ply(ply + 1, phase="endgame"))
    return _game(plies, game_id=game_id, result=result, opening_name=opening_name)


def test_endgame_opening_thrown():
    settings = Settings()
    won = _endgame_game(1, "win", 250, (0.0, 4.0), opening_cp=-100)
    # Thrown through drops below every quality threshold: the largest, 9, is the decisive move.
    drawn = _endgame_game(2, "draw", 250, (8.0, 9.0, 2.0), opening_cp=50)
    quiet = _endgame_game(3, "loss", 50, (6.0,), opening_name="Sicilian Defence", opening_cp=-30, best="a1a3",
                          start_win=50.0)
    games = [won, drawn, quiet]

    endgames = report.endgames(games, settings)
    assert _stat(endgames["conversion"]) == (pytest.approx(50.0), 2)
    # Endgame moves of the player: 3 + 4 + 2.
    assert _stat(endgames["endgame_drop"]) == (pytest.approx((4.0 + 8.0 + 9.0 + 2.0 + 6.0) / 9), 9)

    openings = report.openings(games, settings)
    assert [(row.name, row.games, row.wins, row.draws, row.losses) for row in openings] == [
        ("Italian Game", 2, 1, 1, 0), ("Sicilian Defence", 1, 0, 0, 1)]
    assert _stat(openings[0].eval_after) == (pytest.approx(-0.25), 2)
    assert _stat(openings[1].eval_after) == (pytest.approx(-0.3), 1)

    thrown = report.thrown_wins(games, settings)
    assert [(row.game_id, row.ply, row.forcing) for row in thrown] == [(2, 65, True)]
    assert thrown[0].win_drop == pytest.approx(9.0)

    # The best move a1a3 is neither a check nor a capture.
    quiet_thrown = _endgame_game(4, "loss", 250, (6.0,), best="a1a3")
    assert [(row.game_id, row.ply, row.forcing) for row in report.thrown_wins([quiet_thrown], settings)] == [
        (4, 63, False)]
