import datetime
import json

import chess
import pytest

from chess_coach import db
from chess_coach.lenses import cost, dashboard, dictionary, facts, report
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
SINCE = "2026-11-01"


@pytest.fixture
def conn(data_dir):
    connection = db.connect()
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
    connection.commit()
    yield connection
    connection.close()


def _game(conn, source_id, played_at, result, mistakes=(), time_class="rapid"):
    """An analysed White game of profile 1; `mistakes` as (ply, category, win_before, win_drop)."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, pgn, analyzed_at,"
        " analysis_engine_key) VALUES (1, ?, ?, 'white', ?, ?, '', '2026-12-05T00:00:00Z', 'e')",
        (source_id, played_at, result, time_class),
    ).lastrowid
    for ply, category, win_before, win_drop in mistakes:
        quality = "blunder" if win_drop >= 30 else "mistake"
        _move(conn, game_id, ply, win_before, win_drop, quality)
        conn.execute(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, 'tactics', ?, ?, ?)",
            (game_id, ply, category, quality, json.dumps({"win_drop": win_drop})),
        )
    conn.commit()
    return game_id


def _move(conn, game_id, ply, win_before, win_drop, quality=None):
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
        " VALUES (?, ?, 'white', 'e4', 'e2e4', ?, ?, ?, ?, ?)",
        (game_id, ply, START, win_before, win_before - win_drop, win_drop, quality),
    )
    conn.commit()


def _review(conn, game_id, ply, category, agrees):
    """A note at `ply` and a current ok review of it."""
    conn.execute(
        "INSERT INTO notes (game_id, ply, text, updated_at) VALUES (?, ?, 'Attack the king.', '2026-12-01T10:00:00Z')",
        (game_id, ply),
    )
    count = conn.execute("SELECT COUNT(*) FROM note_reviews").fetchone()[0]
    conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
        " prompt_version, status, text, created_at) VALUES (?, ?, ?, ?, ?, 'en', 'm', 1, 'ok', 't',"
        " '2026-12-01T11:00:00Z')",
        (f"hash-{count}", game_id, ply, category, agrees),
    )
    conn.commit()


def _field(obj, name):
    return obj[name] if isinstance(obj, dict) else getattr(obj, name)


def _entries(result):
    """Each weakness entry as (category, lens, rating points, win% lost per game, games, mistakes, decided games)."""
    return [
        (_field(entry, "category"), _field(entry, "lens"), _field(entry, "rating_points"),
         _field(entry, "win_pct_lost_per_game"), _field(entry, "games"), _field(entry, "mistakes"),
         _field(entry, "decided_games"))
        for entry in _field(result, "entries")
    ]


def _agreement(result):
    agreement = _field(result, "agreement")
    return (_field(agreement, "judged"), _field(agreement, "agreeing"), _field(agreement, "games"))


def _settings():
    settings = Settings()
    settings.set("dashboard.top_categories", 3)
    return settings


def test_weakness_top(conn):
    # aimless_plan: two lost games, each decided by a plan drop of 30 from 75% (no mistakes row): 2 x 20 points.
    for number in (1, 2):
        game_id = _game(conn, f"p{number}", f"2026-11-0{number + 1}T12:00:00Z", "loss")
        _move(conn, game_id, 31, 75.0, 30.0)
        _review(conn, game_id, 31, "aimless_plan", 0)
    # hasty_move: lost from the win band, a full point (20).
    _game(conn, "h", "2026-11-10T12:00:00Z", "loss", [(21, "hasty_move", 75.0, 40.0)])
    # bad_exchange: lost from the draw band (65%), half a point (10).
    _game(conn, "b", "2026-11-11T12:00:00Z", "loss", [(17, "bad_exchange", 65.0, 40.0)])
    # missed_opponent_threat: the game was won, nothing lost (0).
    _game(conn, "t", "2026-11-12T12:00:00Z", "win", [(19, "missed_opponent_threat", 60.0, 35.0)])
    settings = _settings()

    result = dashboard.weakness(conn, 1, settings, SINCE, "rapid")

    entries = _entries(result)
    assert [entry[0] for entry in entries] == ["aimless_plan", "hasty_move", "bad_exchange"]
    assert entries[0][1] == "plans"
    assert [entry[1] for entry in entries] == [dictionary.CATEGORIES[entry[0]] for entry in entries]
    assert [entry[2] for entry in entries] == [pytest.approx(40.0), pytest.approx(20.0), pytest.approx(10.0)]
    assert [entry[3] for entry in entries] == [pytest.approx(30.0), pytest.approx(40.0), pytest.approx(40.0)]
    assert [(entry[4], entry[5], entry[6]) for entry in entries] == [(2, 2, 2), (1, 1, 1), (1, 1, 1)]

    costs = cost.category_costs(conn, 1, settings, since=SINCE, time_class="rapid")
    for category, _lens, _points, per_game, games, _mistakes, _decided in entries:
        assert games == costs[category].games
        assert per_game == pytest.approx(costs[category].win_pct_lost / costs[category].games)


def test_weakness_window(conn):
    settings = _settings()
    # An analysed game in the window with no mistakes row and no review: no entries, no error.
    quiet = _game(conn, "q", "2026-11-05T12:00:00Z", "draw")
    _move(conn, quiet, 11, 50.0, 3.0)
    empty = dashboard.weakness(conn, 1, settings, SINCE, "rapid")
    assert _entries(empty) == []
    assert _agreement(empty) == (0, 0, 0)

    # In the window, rapid: a hasty move that decided a lost game, and three reviews over two games.
    first = _game(conn, "r1", "2026-11-10T12:00:00Z", "loss", [(21, "hasty_move", 75.0, 40.0)])
    _review(conn, first, 41, "none", 1)
    second = _game(conn, "r2", "2026-11-20T12:00:00Z", "draw")
    _review(conn, second, 11, "none", 0)
    _review(conn, second, 21, "none", None)

    inside = dashboard.weakness(conn, 1, settings, SINCE, "rapid")
    assert _entries(inside) == [
        ("hasty_move", dictionary.CATEGORIES["hasty_move"], pytest.approx(20.0), pytest.approx(40.0), 1, 1, 1)]
    assert _agreement(inside) == (2, 1, 2)

    # Before the window, and in the window but blitz: each with mistakes and reviews of its own.
    old = _game(conn, "r0", "2026-10-01T12:00:00Z", "loss", [(17, "bad_exchange", 75.0, 50.0)])
    _review(conn, old, 41, "none", 1)
    blitz = _game(conn, "b1", "2026-11-15T12:00:00Z", "loss", [(21, "hasty_move", 75.0, 45.0)], time_class="blitz")
    _review(conn, blitz, 41, "none", 0)
    _move(conn, blitz, 31, 40.0, 20.0)
    _review(conn, blitz, 31, "aimless_plan", 0)

    outside = dashboard.weakness(conn, 1, settings, SINCE, "rapid")
    assert _entries(outside) == _entries(inside)
    assert _agreement(outside) == (2, 1, 2)


# ---------------------------------------------------------------- key numbers (M2)

# The window of 90 days ending on TODAY starts around 2026-09-12; the previous window
# of the same length runs from around 2026-06-14 to 2026-09-12.
TODAY = datetime.date(2026, 12, 11)
PREVIOUS = "2026-08-01T12:00:00Z"

# 1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6: (fen_before, uci) of plies 1 to 8.
LINE = [
    ("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1", "e2e4"),
    ("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1", "e7e5"),
    ("rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2", "g1f3"),
    ("rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2", "b8c6"),
    ("r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3", "f1b5"),
    ("r1bqkbnr/pppp1ppp/2n5/1B2p3/4P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 3 3", "a7a6"),
    ("r1bqkbnr/1ppp1ppp/p1n5/1B2p3/4P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 0 4", "b5a4"),
    ("r1bqkbnr/1ppp1ppp/p1n5/4p3/B3P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 1 4", "g8f6"),
]


def _m(drop=0.0, quality=None, seconds=None):
    """One move: (win_drop from the mover's side, quality, time_spent)."""
    return (drop, quality, seconds)


def _spec(plies, moves=None):
    """Plies 1..plies, each a quiet move (win_drop 0, no quality, no clock) unless `moves` says otherwise."""
    spec = {ply: _m() for ply in range(1, plies + 1)}
    spec.update(moves or {})
    return spec


def _play(conn, source_id, played_at, spec, analysed=True, time_class="rapid"):
    """A game of profile 1 where the player is White (odd plies); `spec` from `_spec`."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, pgn, analyzed_at,"
        " analysis_engine_key) VALUES (1, ?, ?, 'white', 'loss', ?, '', ?, ?)",
        (source_id, played_at, time_class, "2026-12-11T00:00:00Z" if analysed else None, "e" if analysed else None),
    ).lastrowid
    for ply, (drop, quality, seconds) in sorted(spec.items()):
        fen, uci = LINE[ply - 1]
        san = chess.Board(fen).san(chess.Move.from_uci(uci))
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, time_spent, win_before, win_after,"
            " win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, 50.0, ?, ?, ?)",
            (game_id, ply, "white" if ply % 2 else "black", san, uci, fen, seconds,
             None if drop is None else 50.0 - drop, drop, quality),
        )
    conn.commit()
    return game_id


def _key_settings():
    settings = Settings()
    settings.set("dashboard.window_days", 90)
    # Punished: the reply's win_drop is below half the blunder's. Replies here drop 0 (punished) or 35 (not).
    settings.set("lenses.own_chance_share", 0.5)
    return settings


def _number(result, name):
    """(value, base, delta) of one key number."""
    number = _field(result, name)
    return (_field(number, "value"), _field(number, "base"), _field(number, "delta"))


def _clock_fixture(conn):
    # Clocked: player mistakes at 1 and 3, a blunder at 5 (10, 20 and 30 s); the opponent's own times
    # and its mistake at 4 are not the player's.
    _play(conn, "c1", "2026-12-01T12:00:00Z", _spec(6, {
        1: _m(20.0, "mistake", 10.0), 2: _m(0.0, None, 100.0), 3: _m(20.0, "mistake", 20.0),
        4: _m(15.0, "mistake", 100.0), 5: _m(40.0, "blunder", 30.0), 6: _m(0.0, None, 100.0)}))
    # No clock: one player mistake.
    _play(conn, "c2", "2026-12-05T12:00:00Z", _spec(4, {1: _m(20.0, "mistake")}))
    # Not analysed, in the window: mistake-quality and timed moves that must not count.
    _play(conn, "c3", "2026-12-07T12:00:00Z", _spec(4, {
        1: _m(40.0, "blunder", 100.0), 2: _m(0.0, None, 100.0), 3: _m(20.0, "mistake", 100.0)}), analysed=False)


def test_key_numbers(conn):
    _clock_fixture(conn)

    result = dashboard.key_numbers(conn, 1, _key_settings(), TODAY, "rapid")

    errors_value, errors_base, _ = _number(result, "errors_per_game")
    assert (errors_value, errors_base) == (pytest.approx(2.0), 2)
    seconds_value, seconds_base, _ = _number(result, "seconds_per_move")
    assert (seconds_value, seconds_base) == (pytest.approx(20.0), 1)


def test_key_numbers_delta(conn):
    settings = _key_settings()
    # Current window: mistake at 1 (10 s), blunder at 3 (30 s) not punished by 4, a move at 5 (20 s);
    # the opponent's blunder at 6 punished by 7.
    _play(conn, "now", "2026-12-01T12:00:00Z", _spec(7, {
        1: _m(20.0, "mistake", 10.0), 3: _m(40.0, "blunder", 30.0), 4: _m(35.0), 5: _m(0.0, None, 20.0),
        6: _m(40.0, "blunder")}))

    alone = dashboard.key_numbers(conn, 1, settings, TODAY, "rapid")
    assert _number(alone, "errors_per_game") == (pytest.approx(2.0), 1, None)
    assert _number(alone, "seconds_per_move") == (pytest.approx(20.0), 1, None)
    assert _number(alone, "luck") == (pytest.approx(100.0), 1, None)
    assert _number(alone, "awareness") == (pytest.approx(100.0), 1, None)

    # Previous window: a blunder at 1 punished by 2, every player move 40 s; the opponent's
    # blunder at 6 not punished by 7.
    _play(conn, "before", PREVIOUS, _spec(7, {
        1: _m(40.0, "blunder", 40.0), 3: _m(0.0, None, 40.0), 5: _m(0.0, None, 40.0),
        6: _m(40.0, "blunder"), 7: _m(35.0, None, 40.0)}))

    both = dashboard.key_numbers(conn, 1, settings, TODAY, "rapid")
    assert _number(both, "errors_per_game") == (pytest.approx(2.0), 1, pytest.approx(1.0))
    assert _number(both, "seconds_per_move") == (pytest.approx(20.0), 1, pytest.approx(-20.0))
    assert _number(both, "luck") == (pytest.approx(100.0), 1, pytest.approx(100.0))
    assert _number(both, "awareness") == (pytest.approx(100.0), 1, pytest.approx(100.0))


# Three games for luck and awareness, the player White:
# - "opp": the opponent blunders at 2, 4 and 6; the reply at 3 lets it go, 5 and 7 punish it.
# - "own": the player blunders at 1, 3, 5 and 7; the reply at 2 lets it go, 4, 6 and 8 punish it.
# - "unjudged": the player's blunder at 1 has a reply without win_drop; the opponent's blunder at 4
#   is punished by 5; its blunder at 6 is the last move, with no reply.
# Judged: opponent 4 (1 unpunished), player 4 (1 unpunished).
LUCK_GAMES = [
    ("opp", "2026-12-01T12:00:00Z", _spec(7, {
        2: _m(40.0, "blunder"), 3: _m(35.0), 4: _m(40.0, "blunder"), 6: _m(40.0, "blunder")})),
    ("own", "2026-12-03T12:00:00Z", _spec(8, {
        1: _m(40.0, "blunder"), 2: _m(35.0), 3: _m(40.0, "blunder"), 5: _m(40.0, "blunder"),
        7: _m(40.0, "blunder")})),
    ("unjudged", "2026-12-05T12:00:00Z", _spec(6, {
        1: _m(40.0, "blunder"), 2: _m(None), 4: _m(40.0, "blunder"), 6: _m(40.0, "blunder")})),
]


def _luck_fixture(conn):
    return [_play(conn, source_id, played_at, spec) for source_id, played_at, spec in LUCK_GAMES]


def _game_facts(game_id, spec):
    """The same game as `_play` writes it, as the report's GameFacts."""
    plies = []
    for ply, (drop, quality, seconds) in sorted(spec.items()):
        fen, uci = LINE[ply - 1]
        plies.append(PlyFacts(
            ply=ply, color="white" if ply % 2 else "black", san=chess.Board(fen).san(chess.Move.from_uci(uci)),
            uci=uci, fen_before=fen, clock_after=None, time_spent=seconds, tension=False, eval_before_cp=0,
            eval_before_mate=None, eval_after_cp=0, eval_after_mate=None, best_move_uci=None, win_before=50.0,
            win_after=None if drop is None else 50.0 - drop, win_drop=drop, quality=quality, player_color="white",
            phase="opening",
        ))
    return GameFacts(game_id=game_id, profile_id=1, color="white", result="loss", player_rating=1500,
                     opponent_rating=1500, url=f"https://lichess.org/g{game_id}", time_control="600+5",
                     opening_name=None, plies=plies)


def test_luck_awareness(conn):
    _luck_fixture(conn)

    result = dashboard.key_numbers(conn, 1, _key_settings(), TODAY, "rapid")

    awareness_value, awareness_base, _ = _number(result, "awareness")
    assert (awareness_value, awareness_base) == (pytest.approx(75.0), 4)
    luck_value, luck_base, _ = _number(result, "luck")
    assert (luck_value, luck_base) == (pytest.approx(25.0), 4)


def test_luck_matches_report(conn):
    settings = _key_settings()
    ids = _luck_fixture(conn)
    games = [_game_facts(game_id, spec) for game_id, (_source, _played, spec) in zip(ids, LUCK_GAMES)]

    numbers = report.tactics(games, settings)
    result = dashboard.key_numbers(conn, 1, settings, TODAY, "rapid")

    luck_value, luck_base, _ = _number(result, "luck")
    awareness_value, awareness_base, _ = _number(result, "awareness")
    assert (numbers["luck"].value, numbers["luck"].base) == (1, 4)
    assert (numbers["awareness"].value, numbers["awareness"].base) == (1, 4)
    assert luck_base == numbers["luck"].base
    assert awareness_base == numbers["awareness"].base
    # luck = 100 * unpunished / judged; awareness = 100 * (judged - unpunished) / judged.
    assert round(luck_value * luck_base / 100) == numbers["luck"].value
    assert awareness_base - round(awareness_value * awareness_base / 100) == numbers["awareness"].value


def test_key_numbers_no_base(conn):
    settings = _key_settings()
    # A player mistake, no clock; the opponent's blunder at 4 is the last move, so nothing is judged.
    _play(conn, "quiet", "2026-11-15T12:00:00Z", _spec(4, {1: _m(20.0, "mistake"), 4: _m(40.0, "blunder")}))

    result = dashboard.key_numbers(conn, 1, settings, TODAY, "rapid")

    assert _number(result, "luck") == (None, 0, None)
    assert _number(result, "awareness") == (None, 0, None)
    assert _number(result, "seconds_per_move") == (None, 0, None)

    # Later, a window whose player blunder at 1 goes unpunished by 2, with "quiet" in the previous window.
    _play(conn, "lucky", "2027-02-01T12:00:00Z", _spec(4, {1: _m(40.0, "blunder"), 2: _m(35.0)}))

    later = dashboard.key_numbers(conn, 1, settings, datetime.date(2027, 3, 1), "rapid")

    assert _number(later, "luck") == (pytest.approx(100.0), 1, None)


def test_key_numbers_no_fact_build(conn, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("key_numbers must not build facts")

    monkeypatch.setattr(facts, "build_facts", boom)
    monkeypatch.setattr(report, "report_games", boom)
    monkeypatch.setattr(report, "build_facts", boom, raising=False)
    monkeypatch.setattr(dashboard, "build_facts", boom, raising=False)
    monkeypatch.setattr(dashboard, "report_games", boom, raising=False)
    _clock_fixture(conn)

    result = dashboard.key_numbers(conn, 1, _key_settings(), TODAY, "rapid")

    assert _number(result, "errors_per_game")[:2] == (pytest.approx(2.0), 2)
    assert _number(result, "seconds_per_move")[:2] == (pytest.approx(20.0), 1)
    # The blunder at 5 of "c1" is punished by 6; the opponent has no blunder.
    assert _number(result, "luck")[:2] == (pytest.approx(0.0), 1)
    assert _number(result, "awareness")[:2] == (None, 0)


# ---------------------------------------------------------------- weekly trend (M3)

# TODAY (2026-12-11) is a Friday; with 3 trend weeks the buckets start on these Mondays.
WEEKS = ["2026-11-23", "2026-11-30", "2026-12-07"]
LENSES = {"tactics", "opening", "plans", "endgames"}


def _trend_settings(weeks=3):
    settings = Settings()
    settings.set("dashboard.trend_weeks", weeks)
    settings.set("lenses.own_chance_share", 0.5)
    return settings


def _buckets(result):
    """The weekly buckets, oldest first: `trend` returns them as a list, or under `buckets`."""
    if isinstance(result, (list, tuple)):
        return list(result)
    return list(_field(result, "buckets"))


def _day(bucket):
    """A bucket's first day as an ISO date (a date, a datetime or an ISO string)."""
    return str(_field(bucket, "start"))[:10]


def _lenses(bucket):
    """A bucket's per-lens values: lens -> mistakes plus blunders per game."""
    return dict(_field(bucket, "lenses"))


def _series(result, name):
    """One sparkline series: under `sparklines` when `trend` returns them apart, else one value per bucket."""
    if not isinstance(result, (list, tuple)):
        sparklines = result.get("sparklines") if isinstance(result, dict) else getattr(result, "sparklines", None)
        if sparklines is not None:
            return list(_field(sparklines, name))
    return [_field(bucket, name) for bucket in _buckets(result)]


def test_trend_weeks(conn):
    # Sunday 2026-12-06 closes the middle week; Monday 2026-12-07 opens the last one.
    _play(conn, "sunday", "2026-12-06T12:00:00Z", _spec(2))
    _play(conn, "monday", "2026-12-07T12:00:00Z", _spec(2))

    buckets = _buckets(dashboard.trend(conn, 1, _trend_settings(3), TODAY, "rapid"))

    assert [_day(bucket) for bucket in buckets] == WEEKS
    assert [_field(bucket, "games") for bucket in buckets] == [0, 1, 1]


def test_trend_lenses(conn):
    # Week of 2026-11-30: two analysed games.
    _game(conn, "l1", "2026-12-01T12:00:00Z", "loss",
          [(21, "hasty_move", 75.0, 40.0), (17, "bad_exchange", 65.0, 20.0)])
    second = _game(conn, "l2", "2026-12-02T12:00:00Z", "draw")
    _move(conn, second, 15, 50.0, 15.0, "mistake")  # no mistakes row, no review: lens other
    # Same week, not analysed: a mistake-quality move that must not count.
    _play(conn, "raw", "2026-12-03T12:00:00Z", _spec(4, {1: _m(20.0, "mistake"), 3: _m(40.0, "blunder")}),
          analysed=False)

    buckets = _buckets(dashboard.trend(conn, 1, _trend_settings(3), TODAY, "rapid"))

    assert [_day(bucket) for bucket in buckets] == WEEKS
    week = buckets[1]
    assert _field(week, "games") == 2
    assert set(_lenses(week)) == LENSES
    assert _lenses(week) == {"tactics": pytest.approx(0.5), "opening": pytest.approx(0.0),
                             "plans": pytest.approx(0.5), "endgames": pytest.approx(0.0)}
    assert _field(week, "total") == pytest.approx(1.5)

    for empty in (buckets[0], buckets[2]):
        assert _field(empty, "games") == 0
        assert all(value is None for value in _lenses(empty).values())
        assert _field(empty, "total") is None


def test_trend_plan_review(conn):
    game_id = _game(conn, "pr", "2026-12-08T12:00:00Z", "loss", [(21, "other_middlegame", 60.0, 20.0)])
    _review(conn, game_id, 21, "ignoring_opponent_plan", 0)

    buckets = _buckets(dashboard.trend(conn, 1, _trend_settings(3), TODAY, "rapid"))

    week = buckets[2]
    assert _field(week, "games") == 1
    assert _lenses(week) == {"tactics": pytest.approx(0.0), "opening": pytest.approx(0.0),
                             "plans": pytest.approx(1.0), "endgames": pytest.approx(0.0)}
    assert _field(week, "total") == pytest.approx(1.0)


def test_sparklines(conn):
    # Week of 2026-11-23: no game.
    # Week of 2026-11-30: a player mistake (10 s) and a quiet move (30 s); no blunder on either side.
    _play(conn, "calm", "2026-12-01T12:00:00Z", _spec(4, {1: _m(20.0, "mistake", 10.0), 3: _m(0.0, None, 30.0)}))
    # Week of 2026-12-07: the player's blunder at 1 (10 s) goes unpunished by 2; the opponent's
    # blunder at 4 goes unpunished by 5 (30 s).
    _play(conn, "wild", "2026-12-08T12:00:00Z", _spec(6, {
        1: _m(40.0, "blunder", 10.0), 2: _m(35.0), 4: _m(40.0, "blunder"), 5: _m(35.0, None, 30.0)}))

    result = dashboard.trend(conn, 1, _trend_settings(3), TODAY, "rapid")

    errors = _series(result, "errors_per_game")
    seconds = _series(result, "seconds_per_move")
    luck = _series(result, "luck")
    awareness = _series(result, "awareness")
    assert errors == [None, pytest.approx(1.0), pytest.approx(1.0)]
    assert seconds == [None, pytest.approx(20.0), pytest.approx(20.0)]
    assert luck == [None, None, pytest.approx(100.0)]
    assert awareness == [None, None, pytest.approx(0.0)]


def test_no_fact_build(conn, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("trend must not build facts")

    monkeypatch.setattr(facts, "build_facts", boom)
    monkeypatch.setattr(report, "report_games", boom)
    monkeypatch.setattr(report, "build_facts", boom, raising=False)
    monkeypatch.setattr(dashboard, "build_facts", boom, raising=False)
    monkeypatch.setattr(dashboard, "report_games", boom, raising=False)
    # Two analysed games in the week of 2026-11-30; an unanalysed one in the week of 2026-12-07.
    _clock_fixture(conn)

    result = dashboard.trend(conn, 1, _trend_settings(3), TODAY, "rapid")

    buckets = _buckets(result)
    assert [_day(bucket) for bucket in buckets] == WEEKS
    assert [_field(bucket, "games") for bucket in buckets] == [0, 2, 0]
    # "c1": player mistakes at 1 and 3 and a blunder at 5; "c2": one player mistake: 4 over 2 games.
    assert [_field(bucket, "total") for bucket in buckets] == [None, pytest.approx(2.0), None]
