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


def _note(conn, game_id, ply, updated_at="2026-12-01T10:00:00Z"):
    conn.execute(
        "INSERT INTO notes (game_id, ply, text, updated_at) VALUES (?, ?, 'Attack the king.', ?)",
        (game_id, ply, updated_at),
    )
    conn.commit()


def _review(conn, game_id, ply, category, agrees, created_at, status="ok"):
    """A note_reviews row; returns its id."""
    count = conn.execute("SELECT COUNT(*) FROM note_reviews").fetchone()[0]
    review_id = conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
        " prompt_version, status, text, created_at) VALUES (?, ?, ?, ?, ?, 'en', 'm', 1, ?, ?, ?)",
        (f"hash-{count}", game_id, ply, category, agrees, status,
         "t" if status == "ok" else None, created_at),
    ).lastrowid
    conn.commit()
    return review_id


def _entries(reviews):
    return sorted(
        (entry["game_id"], entry["ply"], entry["category"], entry["agrees"]) for entry in reviews
    )


def test_plan_reviews_current(conn):
    game_id = _game(conn, 1, "loss", [])
    # Reviewed, then edited, then reviewed again: only the newer review counts.
    _review(conn, game_id, 11, "aimless_plan", 0, "2026-12-01T09:00:00Z")
    _note(conn, game_id, 11, updated_at="2026-12-01T10:00:00Z")
    _review(conn, game_id, 11, "none", 1, "2026-12-01T11:00:00Z")
    # Reviewed once, then edited: the review is older than the edit, so nothing for this note.
    _review(conn, game_id, 21, "ignoring_opponent_plan", 0, "2026-12-01T09:00:00Z")
    _note(conn, game_id, 21, updated_at="2026-12-01T10:00:00Z")

    assert _entries(cost.plan_reviews(conn, 1)) == [(game_id, 11, "none", 1)]


def test_plan_reviews_skips(conn):
    game_id = _game(conn, 1, "loss", [])
    # Newer failed_check and refused rows are not taken over the ok row.
    _note(conn, game_id, 11)
    _review(conn, game_id, 11, "aimless_plan", 0, "2026-12-01T11:00:00Z")
    _review(conn, game_id, 11, None, None, "2026-12-01T12:00:00Z", status="failed_check")
    _review(conn, game_id, 11, None, None, "2026-12-01T13:00:00Z", status="refused")
    # Two ok rows with the same created_at: the higher id wins.
    _note(conn, game_id, 21)
    first = _review(conn, game_id, 21, "ignoring_opponent_plan", 0, "2026-12-01T11:00:00Z")
    second = _review(conn, game_id, 21, "none", 1, "2026-12-01T11:00:00Z")
    assert second > first
    # A note with only failed_check and refused rows gives nothing.
    _note(conn, game_id, 31)
    _review(conn, game_id, 31, None, None, "2026-12-01T11:00:00Z", status="failed_check")
    _review(conn, game_id, 31, None, None, "2026-12-01T12:00:00Z", status="refused")
    # A review whose note was deleted is not returned.
    _note(conn, game_id, 41)
    _review(conn, game_id, 41, "aimless_plan", 1, "2026-12-01T11:00:00Z")
    conn.execute("DELETE FROM notes WHERE game_id = ? AND ply = ?", (game_id, 41))
    conn.commit()

    assert _entries(cost.plan_reviews(conn, 1)) == [
        (game_id, 11, "aimless_plan", 0),
        (game_id, 21, "none", 1),
    ]


def test_plan_reviews_scope(conn):
    older = _game(conn, 1, "loss", [])
    newer = _game(conn, 2, "draw", [])
    others = _game(conn, 3, "loss", [], profile_id=2)
    for game_id in (older, newer, others):
        _note(conn, game_id, 11)
        _review(conn, game_id, 11, "aimless_plan", 0, "2026-12-01T11:00:00Z")

    # Another profile's reviews are never returned.
    assert _entries(cost.plan_reviews(conn, 1)) == [
        (older, 11, "aimless_plan", 0),
        (newer, 11, "aimless_plan", 0),
    ]
    assert _entries(cost.plan_reviews(conn, 2)) == [(others, 11, "aimless_plan", 0)]
    # Only the newest `last` analysed games of the profile count.
    assert _entries(cost.plan_reviews(conn, 1, last=1)) == [(newer, 11, "aimless_plan", 0)]


def test_review_time_format(conn, monkeypatch):
    import re

    from chess_coach import notes

    stamp = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    game_id = _game(conn, 1, "loss", [(11, "hasty_move", 75.0, 40.0)])
    monkeypatch.setattr(notes, "game_key_moments", lambda *args: [{"ply": 11}])
    notes.save_note(conn, game_id, 11, "First plan.", Settings())
    conn.execute("UPDATE notes SET updated_at = 'old' WHERE game_id = ? AND ply = 11", (game_id,))
    notes.save_note(conn, game_id, 11, "Edited plan.", Settings())
    updated_at = conn.execute("SELECT updated_at FROM notes WHERE game_id = ? AND ply = 11", (game_id,)).fetchone()[0]
    assert stamp.match(updated_at), updated_at

    conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model, prompt_version,"
        " status, text) VALUES ('h', ?, 11, 'none', 1, 'en', 'm', 1, 'ok', 't')",
        (game_id,),
    )
    created_at = conn.execute("SELECT created_at FROM note_reviews WHERE input_hash = 'h'").fetchone()[0]
    assert stamp.match(created_at), created_at


def test_same_text_keeps_review(conn, monkeypatch):
    from chess_coach import notes

    game_id = _game(conn, 1, "loss", [(11, "hasty_move", 75.0, 40.0)])
    monkeypatch.setattr(notes, "game_key_moments", lambda *args: [{"ply": 11}])
    notes.save_note(conn, game_id, 11, "My plan.", Settings())
    conn.execute("UPDATE notes SET updated_at = '2026-01-01T00:00:00Z' WHERE game_id = ? AND ply = 11", (game_id,))
    conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model, prompt_version,"
        " status, text, created_at) VALUES ('h', ?, 11, 'aimless_plan', 0, 'en', 'm', 1, 'ok', 't',"
        " '2026-01-01T00:00:01Z')",
        (game_id,),
    )
    conn.commit()
    notes.save_note(conn, game_id, 11, "  My plan. ", Settings())
    assert cost.plan_reviews(conn, 1) == [
        {"game_id": game_id, "ply": 11, "category": "aimless_plan", "agrees": 0}]
    notes.save_note(conn, game_id, 11, "Another plan.", Settings())
    assert cost.plan_reviews(conn, 1) == []


# ------------------------------------------------------------ plan categories in the cost (plan 034 M2)


def _move(conn, game_id, ply, win_before, win_drop):
    """A move of the player with no mistakes row (a drop below every quality threshold, or one no rule named)."""
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
        " VALUES (?, ?, 'white', 'e4', 'e2e4', ?, ?, ?, ?, NULL)",
        (game_id, ply, START, win_before, win_before - win_drop, win_drop),
    )
    conn.commit()


def _figures(category_cost):
    return (category_cost.mistakes, category_cost.games, category_cost.win_pct_lost,
            category_cost.rating_points, category_cost.decided_games)


def test_plan_category_cost(conn):
    # Lost; the rule mistake at ply 21 drops 15, the aimless plan at ply 31 (no mistakes row) drops 25 from 75%.
    game_id = _game(conn, 1, "loss", [(21, "missed_opponent_threat", 60.0, 15.0)])
    _move(conn, game_id, 31, 75.0, 25.0)
    _note(conn, game_id, 31)
    _review(conn, game_id, 31, "aimless_plan", 0, "2026-12-01T11:00:00Z")

    costs = cost.category_costs(conn, 1, Settings())

    assert set(costs) == {"missed_opponent_threat", "aimless_plan"}
    aimless = costs["aimless_plan"]
    # The plan drop is the game's decisive one: lost from the win band, a full point times cost_k 20.
    assert _figures(aimless) == (1, 1, pytest.approx(25.0), pytest.approx(20.0), 1)
    assert list(aimless.game_ids) == [game_id]
    threat = costs["missed_opponent_threat"]
    assert _figures(threat) == (1, 1, pytest.approx(15.0), 0, 0)


def test_plan_category_shares_ply(conn):
    # The ignoring-plan review sits on the ply of the hasty_move row: that row keeps the drop and the decisive role.
    game_id = _game(conn, 1, "loss", [(21, "hasty_move", 75.0, 40.0)])
    _note(conn, game_id, 21)
    _review(conn, game_id, 21, "ignoring_opponent_plan", 0, "2026-12-01T11:00:00Z")

    costs = cost.category_costs(conn, 1, Settings())

    assert set(costs) == {"hasty_move", "ignoring_opponent_plan"}
    ignoring = costs["ignoring_opponent_plan"]
    assert (ignoring.mistakes, ignoring.games, ignoring.win_pct_lost, ignoring.rating_points) == (
        1, 1, pytest.approx(0.0), pytest.approx(0.0))
    assert list(ignoring.game_ids) == [game_id]
    hasty = costs["hasty_move"]
    assert _figures(hasty) == (1, 1, pytest.approx(40.0), pytest.approx(20.0), 1)


def test_plan_category_none(conn):
    game_id = _game(conn, 1, "loss", [(21, "hasty_move", 75.0, 40.0)])
    # A larger drop with no mistakes row: a sound-plan review on it must not compete for the decisive mistake.
    _move(conn, game_id, 31, 80.0, 50.0)
    before = cost.category_costs(conn, 1, Settings())

    _note(conn, game_id, 31)
    _review(conn, game_id, 31, "none", 1, "2026-12-01T11:00:00Z")
    _note(conn, game_id, 21)
    _review(conn, game_id, 21, None, None, "2026-12-01T11:00:00Z")

    after = cost.category_costs(conn, 1, Settings())

    assert set(after) == {"hasty_move"}
    assert _figures(after["hasty_move"]) == _figures(before["hasty_move"])
    assert _figures(after["hasty_move"]) == (1, 1, pytest.approx(40.0), pytest.approx(20.0), 1)
    assert list(after["hasty_move"].game_ids) == list(before["hasty_move"].game_ids)


# ------------------------------------------------------------ plan agreement (plan 034 M3 K1)


def test_plan_agreement(conn):
    first = _game(conn, 1, "loss", [])
    second = _game(conn, 2, "draw", [])
    # Three current reviews over two games: an aimless plan the engine disagrees with,
    # a sound plan it agrees with, and a sound plan with no agreement verdict.
    _note(conn, first, 11)
    _review(conn, first, 11, "aimless_plan", 0, "2026-12-01T11:00:00Z")
    _note(conn, first, 21)
    _review(conn, first, 21, "none", 1, "2026-12-01T11:00:00Z")
    _note(conn, second, 11)
    _review(conn, second, 11, "none", None, "2026-12-01T11:00:00Z")

    agreement = cost.plan_agreement(conn, 1)

    assert dict(agreement.by_category) == {"aimless_plan": 1, "ignoring_opponent_plan": 0, "none": 2}
    assert agreement.judged == 2
    assert agreement.agreeing == 1
    # The number of distinct games the entries come from (a count, like CategoryCost.games).
    assert agreement.games == 2


# ------------------------------------------------------------ window filters (plan 036 M1)


def _dated_game(conn, source_id, played_at, time_class, result="loss", mistakes=(), analysed=True,
                profile_id=1):
    """A White game with a time class and a date; `mistakes` as (ply, category, win_before, win_drop)."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, pgn, analyzed_at,"
        " analysis_engine_key) VALUES (?, ?, ?, 'white', ?, ?, '', ?, ?)",
        (profile_id, source_id, played_at, result, time_class,
         "2026-12-05T00:00:00Z" if analysed else None, "e" if analysed else None),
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


def _game_ids(games):
    """The game ids of `analysed_games`, whether it returns ids or rows carrying an `id`."""
    ids = []
    for game in games:
        if isinstance(game, int):
            ids.append(game)
        elif hasattr(game, "id"):
            ids.append(game.id)
        elif isinstance(game, tuple):
            ids.append(game[0])
        else:
            ids.append(game["id"])
    return ids


def test_analysed_games_window(conn):
    _dated_game(conn, "r-old", "2026-10-20T12:00:00Z", "rapid")
    on_the_day = _dated_game(conn, "r-edge", "2026-11-01T00:00:00Z", "rapid")
    middle = _dated_game(conn, "r-mid", "2026-11-15T12:00:00Z", "rapid")
    newest = _dated_game(conn, "r-new", "2026-12-01T12:00:00Z", "rapid")
    _dated_game(conn, "b-new", "2026-12-02T12:00:00Z", "blitz")
    _dated_game(conn, "b-mid", "2026-11-10T12:00:00Z", "blitz")
    # A rapid game in the window that is not analysed, and another profile's rapid game.
    _dated_game(conn, "r-raw", "2026-11-20T12:00:00Z", "rapid", analysed=False)
    _dated_game(conn, "x-new", "2026-12-03T12:00:00Z", "rapid", profile_id=2)

    games = cost.analysed_games(conn, 1, since="2026-11-01", time_class="rapid")
    assert _game_ids(games) == [newest, middle, on_the_day]

    limited = cost.analysed_games(conn, 1, last=2, since="2026-11-01", time_class="rapid")
    assert _game_ids(limited) == [newest, middle]


def test_costs_window(conn):
    # In the window (on or after 2026-11-01) and rapid: two games.
    first = _dated_game(conn, "r1", "2026-11-10T12:00:00Z", "rapid", "loss", [(21, "hasty_move", 75.0, 40.0)])
    second = _dated_game(conn, "r2", "2026-11-25T12:00:00Z", "rapid", "draw", [(15, "hasty_move", 50.0, 25.0)])
    # Rapid but before the window.
    before = _dated_game(conn, "r0", "2026-10-01T12:00:00Z", "rapid", "loss", [(17, "bad_exchange", 60.0, 35.0)])
    # In the window but blitz.
    blitz = _dated_game(conn, "b1", "2026-11-20T12:00:00Z", "blitz", "loss",
                        [(19, "missed_own_chance", 50.0, 25.0)])
    # One current review per game: agreeing in three of them.
    for game_id, agrees in ((first, 1), (second, 0), (before, 1), (blitz, 1)):
        _note(conn, game_id, 41)
        _review(conn, game_id, 41, "none", agrees, "2026-12-01T11:00:00Z")
    settings = Settings()

    windowed = cost.category_costs(conn, 1, settings, since="2026-11-01", time_class="rapid")
    assert set(windowed) == {"hasty_move"}
    assert (windowed["hasty_move"].mistakes, windowed["hasty_move"].games) == (2, 2)
    assert windowed["hasty_move"].win_pct_lost == pytest.approx(65.0)
    agreement = cost.plan_agreement(conn, 1, since="2026-11-01", time_class="rapid")
    assert (agreement.judged, agreement.agreeing, agreement.games) == (2, 1, 2)

    everything = cost.category_costs(conn, 1, settings)
    assert set(everything) == {"hasty_move", "bad_exchange", "missed_own_chance"}
    assert (everything["hasty_move"].games, everything["bad_exchange"].games,
            everything["missed_own_chance"].games) == (2, 1, 1)
    all_agreement = cost.plan_agreement(conn, 1)
    assert (all_agreement.judged, all_agreement.agreeing, all_agreement.games) == (4, 3, 4)


# ------------------------------------------------------------ decisive mistake per game (plan 062 M1)


def _decided_counts(decisive):
    counts = {}
    for category in decisive.values():
        counts[category] = counts.get(category, 0) + 1
    return counts


def _cost_counts(costs):
    return {key: value.decided_games for key, value in costs.items() if value.decided_games}


def test_decisive_categories(conn):
    """Plan 062 AC-01: the games a category decided, each with that category, as `category_costs` counts them."""
    _three_games(conn)
    lost = conn.execute("SELECT id FROM games WHERE source_game_id = 'g1'").fetchone()[0]
    # Lost; the aimless plan on a ply with no mistakes row is the largest drop from the win band.
    planned = _game(conn, 5, "loss", [(21, "missed_opponent_threat", 60.0, 15.0)])
    _move(conn, planned, 31, 75.0, 25.0)
    _note(conn, planned, 31)
    _review(conn, planned, 31, "aimless_plan", 0, "2026-12-01T11:00:00Z")
    # Lost from the loss band: no category decided it.
    _game(conn, 6, "loss", [(21, "hasty_move", 25.0, 20.0)])
    # Another profile's lost game.
    _game(conn, 7, "loss", [(21, "hasty_move", 90.0, 50.0)], profile_id=2)
    settings = Settings()

    decisive = cost.decisive_categories(conn, 1, settings)

    assert decisive == {lost: "hasty_move", planned: "aimless_plan"}
    assert _decided_counts(decisive) == _cost_counts(cost.category_costs(conn, 1, settings))


def test_decisive_categories_window(conn):
    """Plan 062 AC-01: the same window and class arguments as `category_costs` give the same games."""
    inside = _dated_game(conn, "r1", "2026-11-10T12:00:00Z", "rapid", "loss", [(21, "hasty_move", 75.0, 40.0)])
    drawn = _dated_game(conn, "r2", "2026-11-25T12:00:00Z", "rapid", "draw",
                        [(15, "bad_exchange", 80.0, 35.0)])
    before = _dated_game(conn, "r0", "2026-10-01T12:00:00Z", "rapid", "loss",
                         [(17, "bad_exchange", 75.0, 35.0)])
    after = _dated_game(conn, "r3", "2026-12-02T12:00:00Z", "rapid", "loss",
                        [(19, "missed_own_chance", 75.0, 35.0)])
    blitz = _dated_game(conn, "b1", "2026-11-20T12:00:00Z", "blitz", "loss",
                        [(19, "missed_own_chance", 80.0, 45.0)])
    _dated_game(conn, "raw", "2026-11-21T12:00:00Z", "rapid", "loss", [(19, "hasty_move", 80.0, 45.0)],
                analysed=False)
    settings = Settings()

    window = {"since": "2026-11-01", "time_class": "rapid", "until": "2026-12-01"}
    decisive = cost.decisive_categories(conn, 1, settings, **window)
    assert decisive == {inside: "hasty_move", drawn: "bad_exchange"}
    assert _decided_counts(decisive) == _cost_counts(cost.category_costs(conn, 1, settings, **window))

    everything = cost.decisive_categories(conn, 1, settings)
    assert everything == {inside: "hasty_move", drawn: "bad_exchange", before: "bad_exchange",
                          after: "missed_own_chance", blitz: "missed_own_chance"}
    assert _decided_counts(everything) == _cost_counts(cost.category_costs(conn, 1, settings))


# ------------------------------------------------------------ plan 099: reviews follow the note's text hash


def _hashed_review(conn, game_id, ply, category, agrees, created_at, note_hash):
    """An `ok` note_reviews row stored with `note_hash` (None for a legacy row); returns its id."""
    count = conn.execute("SELECT COUNT(*) FROM note_reviews").fetchone()[0]
    review_id = conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
        " prompt_version, status, text, created_at, note_hash) VALUES (?, ?, ?, ?, ?, 'en', 'm', 1, 'ok', 't', ?, ?)",
        (f"hash-{count}", game_id, ply, category, agrees, created_at, note_hash),
    ).lastrowid
    conn.commit()
    return review_id


def _set_note(conn, game_id, ply, text, updated_at):
    conn.execute(
        "INSERT INTO notes (game_id, ply, text, updated_at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (game_id, ply) DO UPDATE SET text = excluded.text, updated_at = excluded.updated_at",
        (game_id, ply, text, updated_at),
    )
    conn.commit()


def test_review_follows_note_text_hash(conn):
    """Plan 099 AC-10: a note edited from A to B and back to A keeps counting the `ok` review of A (stored with
    A's hash) though it is older than the last edit; a review of another text never counts; a legacy review
    without a hash counts only when written at or after the note's last edit."""
    from chess_coach.ai.review import note_hash

    game_id = _game(conn, 1, "loss", [])
    text_a, text_b = "Attack the king on the h-file.", "Trade queens and win the ending."
    # Ply 11: A reviewed, edited to B, back to A. The review of A is older than the last edit.
    _set_note(conn, game_id, 11, text_a, "2026-12-01T10:00:00Z")
    _hashed_review(conn, game_id, 11, "aimless_plan", 0, "2026-12-01T10:05:00Z", note_hash(text_a))
    _set_note(conn, game_id, 11, text_b, "2026-12-01T11:00:00Z")
    _set_note(conn, game_id, 11, text_a, "2026-12-01T12:00:00Z")
    # Ply 21: the note says B now; the only review is of A, written after the last edit: it never counts.
    _set_note(conn, game_id, 21, text_b, "2026-12-01T10:00:00Z")
    _hashed_review(conn, game_id, 21, "ignoring_opponent_plan", 0, "2026-12-01T13:00:00Z", note_hash(text_a))
    # Ply 31: a legacy review written after the last edit counts.
    _set_note(conn, game_id, 31, text_a, "2026-12-01T10:00:00Z")
    _hashed_review(conn, game_id, 31, "none", 1, "2026-12-01T10:00:00Z", None)
    # Ply 41: a legacy review written before the last edit does not.
    _set_note(conn, game_id, 41, text_a, "2026-12-01T10:00:00Z")
    _hashed_review(conn, game_id, 41, "aimless_plan", 1, "2026-12-01T09:59:59Z", None)

    expected = [(game_id, 11, "aimless_plan", 0), (game_id, 31, "none", 1)]
    assert _entries(cost.plan_reviews(conn, 1)) == expected
    assert _entries(cost.current_reviews(conn, game_id)) == expected
