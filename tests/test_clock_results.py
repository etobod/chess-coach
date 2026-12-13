"""The dashboard's clock, tilt and lost-game figures (plan 062 M2-M4)."""

import json

import chess
import pytest

from chess_coach import db
from chess_coach.lenses import clock_results, report
from chess_coach.settings import Settings

SINCE = "2026-11-01"
UNTIL = "2026-12-01"
START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
# Knights out and back: a legal line of any length.
KNIGHTS = ("g1f3", "g8f6", "f3g1", "f6g8")
DROPS = {"blunder": 35.0, "mistake": 20.0, "inaccuracy": 10.0, None: 0.0}


@pytest.fixture
def conn(data_dir):
    connection = db.connect()
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (2, 'lichess', 'bob')")
    connection.commit()
    yield connection
    connection.close()


# ------------------------------------------------------------ helpers


def _game(conn, source_id, played_at, result="loss", time_class="rapid", time_control="600+5",
          termination="resigned", analysed=True, moves=(), profile_id=1):
    """A White game; `moves` as (clock_after, time_spent, quality) per ply from ply 1, along a legal line."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, termination, time_class,"
        " time_control, pgn, analyzed_at, analysis_engine_key) VALUES (?, ?, ?, 'white', ?, ?, ?, ?, '', ?, ?)",
        (profile_id, source_id, played_at, result, termination, time_class, time_control,
         "2026-12-05T00:00:00Z" if analysed else None, "e" if analysed else None),
    ).lastrowid
    board = chess.Board()
    for index, (clock_after, seconds, quality) in enumerate(moves):
        move = chess.Move.from_uci(KNIGHTS[index % 4])
        drop = DROPS[quality]
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, clock_after, time_spent, win_before,"
            " win_after, win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 50.0, ?, ?, ?)",
            (game_id, index + 1, "white" if index % 2 == 0 else "black", board.san(move), move.uci(), board.fen(),
             clock_after, seconds, 50.0 - drop, drop, quality),
        )
        board.push(move)
    conn.commit()
    return game_id


def _decisive(conn, game_id, ply, category, win_before=75.0, win_drop=40.0):
    """A player's move with a mistakes row (`category` may be None) that decides a lost game from the win band."""
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
        " VALUES (?, ?, 'white', 'e4', 'e2e4', ?, ?, ?, ?, 'blunder')",
        (game_id, ply, START, win_before, win_before - win_drop, win_drop),
    )
    conn.execute(
        "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
        " VALUES (?, ?, 'tactics', ?, 'blunder', ?)",
        (game_id, ply, category, json.dumps({"win_drop": win_drop})),
    )
    conn.commit()


def _stat(stat):
    return (None if stat.value is None else pytest.approx(stat.value, abs=1e-9), stat.base)


def _clock_games(conn):
    """Three analysed games: one with clocks, one without `[%clk]`, one whose time control does not parse."""
    # The player's clock before each move: 600, 500, 300, 120, 100, 50 (the 600+5 line is 110 s by default).
    clocked = [
        (500.0, 2.0, None), (590.0, 3.0, None),
        (300.0, 30.0, "blunder"), (580.0, 4.0, "blunder"),
        (120.0, 4.0, "mistake"), (570.0, 5.0, None),
        (100.0, 10.0, "inaccuracy"), (560.0, 6.0, None),
        (50.0, 1.0, "blunder"), (550.0, 7.0, None),
        (30.0, 25.0, None), (540.0, 8.0, None),
    ]
    _game(conn, "clocked", "2026-11-10T12:00:00Z", moves=clocked)
    no_clock = [(None, None, None), (None, None, None), (None, None, "blunder"), (None, None, None),
                (None, None, "mistake"), (None, None, None)]
    _game(conn, "no-clock", "2026-11-11T12:00:00Z", moves=no_clock)
    odd_control = [(170.0, 10.0, None), (175.0, 5.0, None), (150.0, 2.0, "blunder"), (170.0, 5.0, None),
                   (120.0, 30.0, None), (160.0, 5.0, None)]
    _game(conn, "odd-control", "2026-11-12T12:00:00Z", time_control="-", moves=odd_control)


CLOCK_KEYS = ("pressure_rate", "calm_rate", "fast_blunder_rate", "slow_blunder_rate", "time_deviation")


def _clock_figures(figures):
    return {key: _stat(figures[key]) for key in CLOCK_KEYS} | {"no_clock_games": figures["no_clock_games"]}


# ------------------------------------------------------------ clock (AC-02, AC-03)


def test_clock_matches_report(conn, monkeypatch):
    """AC-02: each clock figure equals in value and base what the CLI report gives over the same games."""
    settings = Settings()
    _clock_games(conn)
    games = report.report_games(conn, 1, settings, 10)
    pressure = report.time_pressure(games, settings)
    tactics = report.tactics(games, settings)
    expected = {
        "pressure_rate": _stat(pressure["pressure_rate"]),
        "calm_rate": _stat(pressure["calm_rate"]),
        "fast_blunder_rate": _stat(tactics["fast_blunder_rate"]),
        "slow_blunder_rate": _stat(tactics["slow_blunder_rate"]),
        "time_deviation": _stat(tactics["time_deviation"]),
        "no_clock_games": pressure["no_clock_games"],
    }
    # The report's figures over these games are not empty: the comparison means something.
    assert expected["no_clock_games"] == 2
    assert all(expected[key][1] > 0 for key in CLOCK_KEYS), expected

    import chess_coach.lenses.facts

    def boom(*args, **kwargs):
        raise AssertionError("clock must not build facts")

    monkeypatch.setattr(chess_coach.lenses.facts, "build_facts", boom)
    monkeypatch.setattr(report, "build_facts", boom, raising=False)

    figures = clock_results.clock(conn, 1, settings, None, None, None)

    assert isinstance(figures["no_clock_games"], int)
    for key in CLOCK_KEYS:
        assert isinstance(figures[key], report.Stat), key
    assert _clock_figures(figures) == expected


def test_clock_matches_report_settings(conn):
    """AC-02: with other thresholds the two still agree (the line and the fast/slow split are shared)."""
    _clock_games(conn)
    settings = Settings()
    settings.set("lenses.time_pressure_pct", 20)
    settings.set("thresholds.fast_move_seconds", 3)
    games = report.report_games(conn, 1, settings, 10)
    pressure = report.time_pressure(games, settings)
    tactics = report.tactics(games, settings)

    figures = clock_results.clock(conn, 1, settings, None, None, None)

    assert _stat(figures["pressure_rate"]) == _stat(pressure["pressure_rate"])
    assert _stat(figures["calm_rate"]) == _stat(pressure["calm_rate"])
    assert _stat(figures["fast_blunder_rate"]) == _stat(tactics["fast_blunder_rate"])
    assert _stat(figures["slow_blunder_rate"]) == _stat(tactics["slow_blunder_rate"])


def test_clock_window(conn):
    """AC-03: only analysed games played in [since, until) of the class; others change no figure."""
    settings = Settings()
    _clock_games(conn)
    before = _clock_figures(clock_results.clock(conn, 1, settings, SINCE, UNTIL, "rapid"))
    assert before["pressure_rate"][1] > 0, before

    noisy = [(50.0, 1.0, "blunder"), (50.0, 1.0, None), (40.0, 30.0, "blunder"), (40.0, 1.0, None),
             (30.0, 2.0, "blunder"), (30.0, 1.0, None)]
    _game(conn, "early", "2026-10-31T23:59:59Z", moves=noisy)
    _game(conn, "at-until", UNTIL + "T00:00:00Z", moves=noisy)
    _game(conn, "blitz", "2026-11-15T12:00:00Z", time_class="blitz", time_control="180+2", moves=noisy)
    _game(conn, "raw", "2026-11-15T13:00:00Z", analysed=False, moves=noisy)
    _game(conn, "bob", "2026-11-15T14:00:00Z", moves=noisy, profile_id=2)

    assert _clock_figures(clock_results.clock(conn, 1, settings, SINCE, UNTIL, "rapid")) == before
    # Every class: the blitz game now counts.
    assert _clock_figures(clock_results.clock(conn, 1, settings, SINCE, UNTIL, None)) != before
    # A game on the first day of the window counts.
    _game(conn, "at-since", SINCE + "T00:00:00Z", moves=noisy)
    assert _clock_figures(clock_results.clock(conn, 1, settings, SINCE, UNTIL, "rapid")) != before


# ------------------------------------------------------------ tilt (AC-04, AC-07)


def _group(group):
    return group["games"], _stat(group["score"]), _stat(group["errors_per_game"])


def _tilt_games(conn):
    """The AC-04 cases on one day, rapid: 20 minutes after a loss, 40 minutes after a loss, 10 after a win."""
    blunder_and_mistake = [(None, None, "blunder"), (None, None, "blunder"), (None, None, "mistake"),
                           (None, None, None), (None, None, "inaccuracy")]
    one_blunder = [(None, None, "blunder"), (None, None, None)]
    _game(conn, "loss-1", "2026-11-10T10:00:00Z", "loss", moves=one_blunder)
    # 20 minutes after loss-1: a win with a blunder and a mistake (the opponent's blunder does not count).
    after = _game(conn, "after", "2026-11-10T10:20:00Z", "win", moves=blunder_and_mistake)
    _game(conn, "loss-2", "2026-11-10T12:00:00Z", "loss")
    # 40 minutes after loss-2.
    late = _game(conn, "late", "2026-11-10T12:40:00Z", "draw")
    _game(conn, "win", "2026-11-10T14:00:00Z", "win")
    # 10 minutes after a win.
    _game(conn, "after-win", "2026-11-10T14:10:00Z", "loss")
    return after, late


def test_tilt_groups(conn):
    """AC-04: with the gap 30, 20 minutes after a loss is `after_loss`; 40 after a loss or 10 after a win, `other`."""
    settings = Settings()
    assert settings.get("dashboard.tilt_gap_minutes") == 30
    _tilt_games(conn)
    # Another profile's loss just before the 40-minute game does not mark it.
    _game(conn, "bob-loss", "2026-11-10T12:35:00Z", "loss", profile_id=2)

    figures = clock_results.tilt(conn, 1, settings, SINCE, UNTIL, "rapid")

    # after_loss: one win, 2 errors.
    assert _group(figures["after_loss"]) == (1, (pytest.approx(100.0, abs=1e-9), 1), (pytest.approx(2.0), 1))
    # other: loss-1, loss-2, late (draw), win, after-win: 1.5 points, 1 error over 5 games.
    assert _group(figures["other"]) == (5, (pytest.approx(30.0, abs=1e-9), 5), (pytest.approx(0.2), 5))


def test_tilt_gap_setting(conn):
    """AC-07: a longer gap moves the 40-minute game into `after_loss`."""
    _tilt_games(conn)
    settings = Settings()
    settings.set("dashboard.tilt_gap_minutes", 45)

    figures = clock_results.tilt(conn, 1, settings, SINCE, UNTIL, "rapid")

    # after_loss: the win (2 errors) and the draw.
    assert _group(figures["after_loss"]) == (2, (pytest.approx(75.0, abs=1e-9), 2), (pytest.approx(1.0), 2))
    assert figures["other"]["games"] == 4

    settings.set("dashboard.tilt_gap_minutes", 10)
    figures = clock_results.tilt(conn, 1, settings, SINCE, UNTIL, "rapid")
    assert figures["after_loss"]["games"] == 0
    assert figures["other"]["games"] == 6


def test_tilt_previous_game(conn):
    """AC-04: the previous game counts analysed or not and inside or outside the window, within the class filter."""
    settings = Settings()
    # A loss the evening before the window, 15 minutes before the first window game.
    _game(conn, "eve", "2026-10-31T23:50:00Z", "loss")
    _game(conn, "first", "2026-11-01T00:05:00Z", "win")
    # An unanalysed loss 10 minutes before an analysed game.
    _game(conn, "raw", "2026-11-05T09:00:00Z", "loss", analysed=False)
    _game(conn, "after-raw", "2026-11-05T09:10:00Z", "draw")
    # A rapid loss, then a blitz loss, then a rapid game 50 minutes after the rapid loss, 20 after the blitz one.
    _game(conn, "rapid-loss", "2026-11-06T18:00:00Z", "loss")
    _game(conn, "blitz-loss", "2026-11-06T18:30:00Z", "loss", time_class="blitz")
    _game(conn, "mixed", "2026-11-06T18:50:00Z", "win")

    rapid = clock_results.tilt(conn, 1, settings, SINCE, UNTIL, "rapid")
    # first and after-raw follow a loss; mixed does not within rapid; the unanalysed loss is not a window game.
    assert rapid["after_loss"]["games"] == 2
    assert _stat(rapid["after_loss"]["score"]) == (pytest.approx(75.0, abs=1e-9), 2)
    assert rapid["other"]["games"] == 2

    every = clock_results.tilt(conn, 1, settings, SINCE, UNTIL, None)
    # Any class: mixed follows the blitz loss; the blitz loss follows the rapid loss (30 minutes).
    assert every["after_loss"]["games"] == 4
    assert every["other"]["games"] == 1


def test_tilt_empty(conn):
    """AC-04: no games, both groups None with base 0."""
    figures = clock_results.tilt(conn, 1, Settings(), SINCE, UNTIL, "rapid")
    for name in ("after_loss", "other"):
        assert _group(figures[name]) == (0, (None, 0), (None, 0)), name


# ------------------------------------------------------------ lost games (AC-05)


def test_losses(conn):
    """AC-05: each lost window game in one cause row and one ending; wins and draws nowhere."""
    settings = Settings()
    tactics_resigned = _game(conn, "t1", "2026-11-02T12:00:00Z", termination="resigned")
    _decisive(conn, tactics_resigned, 21, "hasty_move")
    tactics_mated = _game(conn, "t2", "2026-11-03T12:00:00Z", termination="checkmated")
    _decisive(conn, tactics_mated, 21, "missed_own_chance")
    opening = _game(conn, "o1", "2026-11-04T12:00:00Z", termination="cheat")
    _decisive(conn, opening, 9, "bad_opening")
    _game(conn, "flag", "2026-11-05T12:00:00Z", termination="timeout")
    _game(conn, "quiet", "2026-11-06T12:00:00Z", termination="resigned")
    # A decisive category not in the dictionary, lost on time: falls through to `timeout`.
    unknown = _game(conn, "unknown", "2026-11-07T12:00:00Z", termination="timeout")
    _decisive(conn, unknown, 21, "no_such_category")
    # A decisive mistakes row without a category, abandoned: falls through to `outplayed`.
    nameless = _game(conn, "nameless", "2026-11-08T12:00:00Z", termination="abandoned")
    _decisive(conn, nameless, 21, None)
    _game(conn, "no-termination", "2026-11-09T12:00:00Z", termination=None)
    # Counted nowhere: a win, a draw decided from the win band, a loss outside the window, another class,
    # unanalysed, another profile.
    _game(conn, "win", "2026-11-10T12:00:00Z", "win", termination="checkmated")
    drawn = _game(conn, "draw", "2026-11-11T12:00:00Z", "draw", termination="agreed")
    _decisive(conn, drawn, 21, "hasty_move")
    _game(conn, "old", "2026-10-20T12:00:00Z", termination="timeout")
    _game(conn, "blitz", "2026-11-12T12:00:00Z", time_class="blitz", termination="timeout")
    _game(conn, "raw", "2026-11-13T12:00:00Z", termination="timeout", analysed=False)
    _game(conn, "bob", "2026-11-14T12:00:00Z", termination="timeout", profile_id=2)

    figures = clock_results.losses(conn, 1, settings, SINCE, UNTIL, "rapid")

    assert figures["games"] == 8
    assert [(row["key"], row["games"]) for row in figures["causes"]] == [
        ("outplayed", 3), ("tactics", 2), ("timeout", 2), ("opening", 1)]
    assert [row["share"] for row in figures["causes"]] == [
        pytest.approx(37.5), pytest.approx(25.0), pytest.approx(25.0), pytest.approx(12.5)]
    assert [(row["key"], row["games"]) for row in figures["endings"]] == [
        ("checkmated", 1), ("resigned", 2), ("timeout", 2), ("abandoned", 1), ("other", 2)]


def test_losses_none(conn):
    """AC-05: no lost game, no rows."""
    _game(conn, "win", "2026-11-10T12:00:00Z", "win", termination="checkmated")
    figures = clock_results.losses(conn, 1, Settings(), SINCE, UNTIL, "rapid")
    assert figures["games"] == 0
    assert list(figures["causes"]) == []
    assert list(figures["endings"]) == []
