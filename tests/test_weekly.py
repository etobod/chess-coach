import datetime
import json

import pytest

from chess_coach import db, drills
from chess_coach.lenses import cost, weekly
from chess_coach.settings import Settings

START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
D = datetime.date


@pytest.fixture
def conn(data_dir):
    connection = db.connect()
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (2, 'lichess', 'bob')")
    connection.commit()
    yield connection
    connection.close()


def _game(conn, source_id, played_at, result="loss", time_class="rapid", rating=None, analysed=True,
          mistakes=(), errors=0, profile_id=1):
    """A White game; `mistakes` as (ply, lens, category, win_drop); `errors` extra player blunders without
    a mistakes row; every game also gets one Black blunder, which is never the player's."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, player_rating, pgn,"
        " analyzed_at) VALUES (?, ?, ?, 'white', ?, ?, ?, '', ?)",
        (profile_id, source_id, played_at, result, time_class, rating,
         "2026-12-14T00:00:00Z" if analysed else None),
    ).lastrowid
    ply = 1
    for ply, lens, category, drop in mistakes:
        _move(conn, game_id, ply, "white", drop, "blunder" if drop >= 30 else "mistake")
        conn.execute(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, ?, ?, 'x', ?)",
            (game_id, ply, lens, category, json.dumps({})),
        )
    for extra in range(errors):
        _move(conn, game_id, 101 + 2 * extra, "white", 35, "blunder")
    _move(conn, game_id, 200, "black", 40, "blunder")
    conn.commit()
    return game_id


def _move(conn, game_id, ply, color, drop, quality):
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
        " VALUES (?, ?, ?, 'e4', 'e2e4', ?, 80, ?, ?, ?)",
        (game_id, ply, color, START, 80 - drop, drop, quality),
    )


def _settings(**values):
    settings = Settings()
    for key, value in values.items():
        settings.set(f"report.{key}", value)
    return settings


def test_week_dates():
    """AC-01: the last completed week by default; a date picks its week, kept between the earliest and last week."""
    today = D(2026, 12, 16)
    earliest = D(2026, 11, 2)
    assert weekly.monday(D(2026, 12, 13)) == D(2026, 12, 7)
    assert weekly.last_completed(today) == D(2026, 12, 7)
    assert weekly.last_completed(D(2026, 12, 14)) == D(2026, 12, 7)
    assert weekly.read_week(None, today, earliest) == D(2026, 12, 7)
    assert weekly.read_week("2026-12-03", today, earliest) == D(2026, 11, 30)
    for bad in ("", "nonsense", "2026-13-01", "²⁰²⁶", "9" * 5000):
        assert weekly.read_week(bad, today, earliest) == D(2026, 12, 7)
    assert weekly.read_week("2026-12-15", today, earliest) == D(2026, 12, 7)
    assert weekly.read_week("2030-01-01", today, earliest) == D(2026, 12, 7)
    assert weekly.read_week("2026-01-01", today, earliest) == earliest
    assert weekly.read_week("2026-01-01", today, None) == D(2025, 12, 29)


def test_earliest(conn):
    assert weekly.earliest(conn, 1) is None
    _game(conn, "u", "2026-10-01T10:00:00Z", analysed=False)
    _game(conn, "a", "2026-11-05T10:00:00Z")
    _game(conn, "b", "2026-12-01T10:00:00Z")
    assert weekly.earliest(conn, 1) == D(2026, 11, 2)


def test_week_figures(conn):
    """AC-02: games per class, results, the busiest class's rating change, errors per game with the average of
    the weeks before, and the week's drill answers on distinct days."""
    monday = D(2026, 12, 7)
    _game(conn, "r1", "2026-12-07T09:00:00Z", "win", "rapid", 1500, errors=1)
    _game(conn, "r2", "2026-12-10T09:00:00Z", "loss", "rapid", 1490, errors=2)
    _game(conn, "r3", "2026-12-13T23:59:00Z", "win", "rapid", 1512)
    _game(conn, "b1", "2026-12-08T09:00:00Z", "draw", "blitz", 1300, errors=1)
    _game(conn, "b2", "2026-12-09T09:00:00Z", "loss", "blitz", 1290)
    # Outside the week, unanalysed, or another profile's: not counted.
    _game(conn, "next", "2026-12-14T00:00:00Z", "win", "rapid", 1600, errors=5)
    _game(conn, "raw", "2026-12-11T09:00:00Z", "win", "rapid", 1700, analysed=False)
    _game(conn, "bob", "2026-12-11T09:00:00Z", "win", "rapid", 1700, profile_id=2)
    # The weeks before: 3 games, 6 errors within 2 weeks, one more game 3 weeks back.
    _game(conn, "p1", "2026-11-30T09:00:00Z", errors=4)
    _game(conn, "p2", "2026-11-24T09:00:00Z", errors=2)
    _game(conn, "p3", "2026-11-23T00:00:00Z")
    _game(conn, "p4", "2026-11-16T09:00:00Z", errors=9)
    game_id = conn.execute("SELECT id FROM games WHERE source_game_id = 'r1'").fetchone()[0]
    conn.execute("INSERT INTO moves (game_id, ply, color, san, uci, fen_before) VALUES (?, 1, 'white', 'e4', 'e2e4', ?)",
                 (game_id, START))
    drill = drills.add_drill(conn, game_id, 1, "auto", "e2e4", D(2026, 12, 1))
    settings = Settings()
    for day in (D(2026, 12, 6), D(2026, 12, 8), D(2026, 12, 8), D(2026, 12, 13), D(2026, 12, 14)):
        drills.record_answer(conn, drill, True, 0, settings, day)

    found = weekly.week(conn, 1, _settings(average_weeks=2), monday)
    assert found.games == 5
    assert found.by_class == {"blitz": 2, "rapid": 3}
    assert list(found.by_class) == ["blitz", "rapid"]
    assert (found.wins, found.draws, found.losses) == (2, 1, 2)
    assert (found.rating.time_class, found.rating.first, found.rating.last, found.rating.change) == (
        "rapid", 1500, 1512, 12)
    assert found.errors_per_game == pytest.approx(4 / 5)
    assert found.errors_average == pytest.approx(6 / 3)
    assert (found.answers, found.days) == (3, 2)


def test_week_rating_tie(conn):
    """A tie of classes goes to the class of the newest game; no ratings give None."""
    _game(conn, "r", "2026-12-07T09:00:00Z", time_class="rapid", rating=1500)
    _game(conn, "b", "2026-12-09T09:00:00Z", time_class="blitz", rating=1300)
    found = weekly.week(conn, 1, _settings(), D(2026, 12, 7))
    assert found.rating.time_class == "blitz"
    _game(conn, "x", "2026-12-15T09:00:00Z")
    assert weekly.week(conn, 1, _settings(), D(2026, 12, 14)).rating is None


def test_week_empty(conn):
    found = weekly.week(conn, 1, _settings(), D(2026, 12, 7))
    assert found.games == 0
    assert found.errors_per_game is None
    assert found.errors_average is None
    assert found.lost.parts == []
    assert found.rating is None


def test_week_lost(conn):
    """AC-03: per lens the sum of the player's win_drop on the week's mistakes rows, shares to 100, 0 left out."""
    _game(conn, "g1", "2026-12-08T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 30.0),
                                                        (3, "endgames", "wasted_win", 10.0)])
    _game(conn, "g2", "2026-12-09T09:00:00Z", mistakes=[(5, "tactics", "missed_own_chance", 20.0),
                                                        (7, "other", "other_middlegame", 40.0)])
    _game(conn, "out", "2026-12-15T09:00:00Z", mistakes=[(1, "opening", "bad_opening", 50.0)])
    found = weekly.week(conn, 1, _settings(), D(2026, 12, 7)).lost
    assert found.total == pytest.approx(100.0)
    parts = {part.lens: (part.value, part.share) for part in found.parts}
    assert parts == {"tactics": (50.0, 50.0), "endgames": (10.0, 10.0), "other": (40.0, 40.0)}
    assert [part.lens for part in found.parts] == ["tactics", "endgames", "other"]
    assert sum(part.share for part in found.parts) == pytest.approx(100.0)


def test_category_costs_until(conn):
    """AC-07: `until` keeps games played before it; without it the result is unchanged."""
    _game(conn, "a", "2026-12-06T23:00:00Z", mistakes=[(1, "tactics", "hasty_move", 30.0)])
    _game(conn, "b", "2026-12-07T00:00:00Z", mistakes=[(1, "tactics", "hasty_move", 20.0)])
    _game(conn, "c", "2026-12-14T00:00:00Z", mistakes=[(1, "tactics", "hasty_move", 10.0)])
    settings = Settings()
    week = cost.category_costs(conn, 1, settings, since="2026-12-07", until="2026-12-14")
    assert week["hasty_move"].mistakes == 1
    assert week["hasty_move"].win_pct_lost == pytest.approx(20.0)
    assert cost.category_costs(conn, 1, settings, since="2026-12-07")["hasty_move"].mistakes == 2
    assert cost.category_costs(conn, 1, settings)["hasty_move"].mistakes == 3
    assert len(cost.analysed_games(conn, 1, until="2026-12-07")) == 1


def _drill_on(conn, game_id, answered_on=None, reviewed_on=None):
    """A drill on the game's ply 1, with an answer on `answered_on` and/or `last_reviewed_on`."""
    if conn.execute("SELECT 1 FROM moves WHERE game_id = ? AND ply = 1", (game_id,)).fetchone() is None:
        _move(conn, game_id, 1, "white", 0, None)
    drill = drills.add_drill(conn, game_id, 1, "auto", "e2e4", D(2026, 12, 20))
    if answered_on:
        conn.execute("INSERT INTO drill_answers (drill_id, answered_on, correct, hints) VALUES (?, ?, 1, 0)",
                     (drill, answered_on))
    if reviewed_on:
        conn.execute("UPDATE drills SET last_reviewed_on = ? WHERE id = ?", (reviewed_on, drill))
    conn.commit()
    return drill


def test_priorities(conn):
    """AC-04: ranked by rating points then win% lost, cut at report.priorities, each with its exercise link."""
    week = [("loss", [(1, "tactics", "hasty_move", 40.0)]),
            ("loss", [(1, "endgames", "wasted_win", 35.0), (3, "tactics", "hasty_move", 5.0)]),
            ("win", [(1, "opening", "bad_opening", 20.0)]),
            ("win", [(1, "other", "other_middlegame", 15.0)]),
            ("win", [(1, "plans", "bad_exchange", 10.0)])]
    ids = [_game(conn, f"w{index}", f"2026-12-{7 + index:02d}T09:00:00Z", result, mistakes=mistakes)
           for index, (result, mistakes) in enumerate(week)]
    _game(conn, "out", "2026-12-15T09:00:00Z", "loss", mistakes=[(1, "plans", "bad_exchange", 90.0)])
    _drill_on(conn, ids[0])
    settings = _settings(priorities=10)
    found = weekly.priorities(conn, 1, settings, D(2026, 12, 7), D(2026, 12, 20))
    assert [p.category for p in found] == ["hasty_move", "wasted_win", "bad_opening", "other_middlegame",
                                           "bad_exchange"]
    first = found[0]
    assert (first.lens, first.mistakes, first.games, first.week_games, first.href) == ("tactics", 2, 2, 5, "/train")
    assert first.due == 1 and first.minutes == 1
    assert {p.category: p.href for p in found[1:]} == {
        "wasted_win": "/endgames", "bad_opening": "/openings", "other_middlegame": "/mistakes?lens=other",
        "bad_exchange": "/mistakes?lens=plans"}
    assert found[1].due is None
    assert [p.category for p in weekly.priorities(conn, 1, _settings(priorities=1), D(2026, 12, 7),
                                                  D(2026, 12, 20))] == ["hasty_move"]
    assert weekly.priorities(conn, 1, settings, D(2026, 11, 30), D(2026, 12, 20)) == []


def _clocked(conn, game_id, seconds):
    for index, value in enumerate(seconds):
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, time_spent) VALUES (?, ?, 'white', 'e4',"
            " 'e2e4', ?, ?)", (game_id, 301 + 2 * index, START, value))
    conn.commit()


def _eval(conn, game_id, cp, ply=24, mate=None):
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, eval_after_cp, eval_after_mate)"
        " VALUES (?, ?, 'black', 'e5', 'e7e5', ?, ?, ?)", (game_id, ply, START, cp, mate))
    conn.commit()


def _rows(result):
    return {row.key: row for row in result.rows}


def test_before_after(conn):
    """AC-05: four rows over the windows before the training start and ending with the shown week."""
    # Training starts on Monday 2026-11-30 (an answer); a later reviewed day does not move it.
    b1 = _game(conn, "b1", "2026-11-20T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0),
                                                             (3, "endgames", "wasted_win", 30.0)])
    b2 = _game(conn, "b2", "2026-11-25T09:00:00Z", mistakes=[(1, "tactics", "missed_own_chance", 40.0)])
    a1 = _game(conn, "a1", "2026-12-08T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    a2 = _game(conn, "a2", "2026-12-10T09:00:00Z")
    _game(conn, "old", "2026-10-01T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    _game(conn, "later", "2026-12-15T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    for game_id, seconds in ((b1, [10, 10]), (b2, [10]), (a1, [12]), (a2, [12, 12])):
        _clocked(conn, game_id, seconds)
    # Evals after ply 24 (move 12) from White's view; the player has White. A mate is left out.
    _eval(conn, b1, 50)
    _eval(conn, b2, 30)
    _eval(conn, a1, 45)
    _eval(conn, a2, 35)
    _eval(conn, a2, None, ply=26)
    conn.execute("UPDATE moves SET eval_after_mate = 3 WHERE game_id = ? AND ply = 26", (a2,))
    conn.commit()
    _drill_on(conn, a1, answered_on="2026-11-30")
    _drill_on(conn, b2, reviewed_on="2026-12-02")
    settings = _settings(compare_weeks=2, same_pct=10, same_eval_pawns=0.1)
    assert drills.training_start(conn, 1) == D(2026, 11, 30)
    result = weekly.before_after(conn, 1, settings, D(2026, 12, 7))
    assert (result.before_start, result.before_end, result.after_start, result.after_end) == (
        D(2026, 11, 16), D(2026, 11, 30), D(2026, 11, 30), D(2026, 12, 14))
    assert (result.before_games, result.after_games) == (2, 2)
    rows = _rows(result)
    assert list(rows) == ["tactics_errors", "thrown_per_10", "eval_after_opening", "seconds_per_move"]
    tactics = rows["tactics_errors"]
    assert (tactics.before, tactics.after, tactics.verdict) == (1.0, 0.5, "better")
    assert tactics.change_pct == pytest.approx(-50.0)
    thrown = rows["thrown_per_10"]
    assert (thrown.before, thrown.after, thrown.verdict) == (5.0, 0.0, "better")
    opening = rows["eval_after_opening"]
    assert opening.before == pytest.approx(0.4) and opening.after == pytest.approx(0.4)
    assert opening.verdict == "same"
    seconds = rows["seconds_per_move"]
    assert (seconds.before, seconds.after, seconds.verdict, seconds.time_class) == (10.0, 12.0, "better", "rapid")
    assert seconds.change_pct == pytest.approx(20.0)


def test_before_after_verdicts(conn):
    """Worse, same within the settings, a before value of 0, and a row without data."""
    b = _game(conn, "b", "2026-11-25T09:00:00Z")
    a = _game(conn, "a", "2026-12-08T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0),
                                                           (3, "endgames", "wasted_win", 30.0)])
    _eval(conn, b, 100)
    _eval(conn, a, 95)
    _drill_on(conn, a, reviewed_on="2026-11-30")
    rows = _rows(weekly.before_after(conn, 1, _settings(compare_weeks=1), D(2026, 12, 7)))
    assert (rows["tactics_errors"].before, rows["tactics_errors"].after) == (0.0, 1.0)
    assert rows["tactics_errors"].verdict == "worse"
    assert rows["thrown_per_10"].verdict == "worse"
    assert rows["eval_after_opening"].verdict == "same"
    assert rows["eval_after_opening"].change == pytest.approx(-0.05)
    none = rows["seconds_per_move"]
    assert (none.before, none.after, none.verdict, none.change) == (None, None, None, None)
    tight = _rows(weekly.before_after(conn, 1, _settings(compare_weeks=1, same_eval_pawns=0.01), D(2026, 12, 7)))
    assert tight["eval_after_opening"].verdict == "worse"


def test_before_after_none(conn):
    """No training start, a week ending on or before it, or a window without games: None."""
    a = _game(conn, "a", "2026-12-08T09:00:00Z")
    assert weekly.before_after(conn, 1, _settings(), D(2026, 12, 7)) is None
    _drill_on(conn, a, answered_on="2026-12-14")
    assert weekly.before_after(conn, 1, _settings(), D(2026, 12, 7)) is None
    conn.execute("UPDATE drill_answers SET answered_on = '2026-12-09'")
    conn.commit()
    # Start 2026-12-09: the after window [2026-12-09, 2026-12-14) has no game.
    assert weekly.before_after(conn, 1, _settings(), D(2026, 12, 7)) is None
    # Start Wednesday 2026-12-09, one week: before [12-02, 12-09) holds a; after [12-09, 12-14) needs a game.
    assert weekly.before_after(conn, 1, _settings(compare_weeks=1), D(2026, 12, 7)) is None
    _game(conn, "c", "2026-12-10T09:00:00Z")
    found = weekly.before_after(conn, 1, _settings(compare_weeks=1), D(2026, 12, 7))
    assert (found.before_start, found.before_end, found.after_start, found.after_end) == (
        D(2026, 12, 2), D(2026, 12, 9), D(2026, 12, 9), D(2026, 12, 14))
    assert (found.before_games, found.after_games) == (1, 1)


def test_priorities_order_and_left_out(conn):
    """AC-04: priorities come by rating points, then win% lost; a category with neither is left out."""
    _game(conn, "l1", "2026-12-08T09:00:00Z", "loss", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    _game(conn, "l2", "2026-12-09T09:00:00Z", "loss", mistakes=[(1, "endgames", "wasted_win", 30.0)])
    _game(conn, "w1", "2026-12-10T09:00:00Z", "win", mistakes=[(1, "opening", "bad_opening", 0.0)])
    found = weekly.priorities(conn, 1, _settings(priorities=10), D(2026, 12, 7), D(2026, 12, 20))
    assert "bad_opening" not in [p.category for p in found]
    assert found, found
    keys = [(p.rating_points, p.win_pct_lost) for p in found]
    assert keys == sorted(keys, reverse=True)
    for p in found:
        assert p.rating_points > 0 or p.win_pct_lost > 0, p


def test_before_after_same_pct(conn):
    """AC-05: a count row within report.same_pct % of its before value is about the same, else worse."""
    b1 = _game(conn, "b1", "2026-11-24T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    _game(conn, "b2", "2026-11-25T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    _game(conn, "a1", "2026-12-08T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0),
                                                        (3, "tactics", "missed_own_chance", 40.0)])
    _game(conn, "a2", "2026-12-09T09:00:00Z", mistakes=[(1, "tactics", "hasty_move", 40.0)])
    _drill_on(conn, b1, answered_on="2026-11-30")
    loose = _rows(weekly.before_after(conn, 1, _settings(compare_weeks=1, same_pct=60), D(2026, 12, 7)))
    tactics = loose["tactics_errors"]
    assert (tactics.before, tactics.after, tactics.verdict) == (1.0, 1.5, "same")
    assert tactics.change_pct == pytest.approx(50.0)
    tight = _rows(weekly.before_after(conn, 1, _settings(compare_weeks=1, same_pct=40), D(2026, 12, 7)))
    assert tight["tactics_errors"].verdict == "worse"
