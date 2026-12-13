import json

import pytest

from chess_coach import db
from chess_coach.lenses import dictionary
from chess_coach.lenses import mistakes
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


# ------------------------------------------------------------ helpers


def _game(conn, source_id, played_at, time_class="rapid", color="white", analysed=True):
    """A game of profile 1."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, opponent_name, pgn,"
        " analyzed_at, analysis_engine_key) VALUES (1, ?, ?, ?, 'loss', ?, ?, '', ?, ?)",
        (source_id, played_at, color, time_class, f"opp-{source_id}",
         "2026-12-05T00:00:00Z" if analysed else None, "e" if analysed else None),
    ).lastrowid
    conn.commit()
    return game_id


def _move(conn, game_id, ply, color="white", san="e4", uci="e2e4", fen=START, best=None,
          win_drop=None, time_spent=None, quality=None):
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, best_move_uci, win_drop, time_spent, quality)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (game_id, ply, color, san, uci, fen, best, win_drop, time_spent, quality),
    )
    conn.commit()


def _row(conn, game_id, ply, category, details=None, severity="mistake"):
    """A mistakes row on an existing move."""
    conn.execute(
        "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, ?, ?, ?, ?)",
        (game_id, ply, dictionary.CATEGORIES.get(category), category, severity, json.dumps(details or {})),
    )
    conn.commit()


def _mistake(conn, game_id, ply, category, color="white", phase="middlegame", **move):
    """A player's move with a mistakes row."""
    move.setdefault("quality", "mistake")
    move.setdefault("win_drop", 20.0)
    _move(conn, game_id, ply, color=color, **move)
    _row(conn, game_id, ply, category, {"win_drop": move["win_drop"], "phase": phase})


def _note(conn, game_id, ply, updated_at="2026-12-01T10:00:00Z"):
    conn.execute(
        "INSERT INTO notes (game_id, ply, text, updated_at) VALUES (?, ?, 'Attack the king.', ?)",
        (game_id, ply, updated_at),
    )
    conn.commit()


def _review(conn, game_id, ply, category, created_at="2026-12-01T11:00:00Z", agrees=0):
    count = conn.execute("SELECT COUNT(*) FROM note_reviews").fetchone()[0]
    conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
        " prompt_version, status, text, created_at) VALUES (?, ?, ?, ?, ?, 'en', 'm', 1, 'ok', 't', ?)",
        (f"hash-{count}", game_id, ply, category, agrees, created_at),
    )
    conn.commit()


def _field(obj, name):
    """A field of a result or an item, whether it is a mapping or an object."""
    if isinstance(obj, dict):
        return obj[name]
    return getattr(obj, name)


def _items(result):
    return list(_field(result, "items"))


def _keys(result):
    return [(_field(item, "game_id"), _field(item, "ply")) for item in _items(result)]


def _category_entry(entry):
    """(category, lens) of one entry of an item's `categories`."""
    if isinstance(entry, dict):
        category = entry.get("category", entry.get("key"))
        return category, entry["lens"]
    if isinstance(entry, (tuple, list)):
        return entry[0], entry[1]
    return getattr(entry, "category", getattr(entry, "key", None)), entry.lens


def _categories(item):
    return [_category_entry(entry) for entry in _field(item, "categories")]


def _item(result, game_id, ply):
    for item in _items(result):
        if (_field(item, "game_id"), _field(item, "ply")) == (game_id, ply):
            return item
    raise AssertionError(f"no item for {(game_id, ply)}")


def _list(conn, settings=None, **kwargs):
    return mistakes.list_mistakes(conn, 1, settings or Settings(), SINCE, "rapid", **kwargs)


def _plan_fixture(conn):
    """The K2 fixture: a hasty_move ply with an aimless_plan review, and a plan-only aimless_plan ply.

    Plus a ply reviewed `none` and a ply whose review is older than its note's edit, neither giving an item.
    """
    game_id = _game(conn, "plans", "2026-11-20T12:00:00Z")
    _mistake(conn, game_id, 21, "hasty_move", win_drop=35.0, time_spent=3.0, quality="blunder")
    _note(conn, game_id, 21)
    _review(conn, game_id, 21, "aimless_plan")
    # Plan-only: no mistakes row, no quality.
    _move(conn, game_id, 31, win_drop=12.5, time_spent=7.0, quality=None)
    _note(conn, game_id, 31)
    _review(conn, game_id, 31, "aimless_plan")
    # A sound-plan review.
    _move(conn, game_id, 41, win_drop=15.0, time_spent=5.0)
    _note(conn, game_id, 41)
    _review(conn, game_id, 41, "none", agrees=1)
    # Reviewed, then the note was edited: the review is not current.
    _move(conn, game_id, 51, win_drop=18.0, time_spent=6.0)
    _review(conn, game_id, 51, "aimless_plan", created_at="2026-12-01T09:00:00Z")
    _note(conn, game_id, 51, updated_at="2026-12-01T10:00:00Z")
    return game_id


# ------------------------------------------------------------ K1


def test_list_scope_order(conn):
    rapid = _game(conn, "rapid", "2026-11-20T12:00:00Z", "rapid")
    _mistake(conn, rapid, 21, "hasty_move")
    blitz = _game(conn, "blitz", "2026-11-25T12:00:00Z", "blitz")
    _mistake(conn, blitz, 15, "hasty_move")
    old = _game(conn, "old", "2026-10-01T12:00:00Z", "rapid")
    _mistake(conn, old, 17, "hasty_move")
    # Rapid and in the window, but not analysed.
    raw = _game(conn, "raw", "2026-11-28T12:00:00Z", "rapid", analysed=False)
    _mistake(conn, raw, 19, "hasty_move")

    result = _list(conn)
    assert _keys(result) == [(rapid, 21)]
    assert _field(result, "total") == 1

    # A newer rapid game with two rows, inserted out of ply order: newest game first, then by ply.
    newer = _game(conn, "newer", "2026-11-27T12:00:00Z", "rapid")
    _mistake(conn, newer, 31, "hasty_move")
    _mistake(conn, newer, 15, "missed_own_chance")

    result = _list(conn)
    assert _keys(result) == [(newer, 15), (newer, 31), (rapid, 21)]
    assert _field(result, "total") == 3


# ------------------------------------------------------------ K2


def test_list_plan_reviews(conn):
    game_id = _plan_fixture(conn)

    result = _list(conn)

    assert _keys(result) == [(game_id, 21), (game_id, 31)]
    shared = _item(result, game_id, 21)
    assert _categories(shared) == [
        ("hasty_move", dictionary.CATEGORIES["hasty_move"]),
        ("aimless_plan", dictionary.CATEGORIES["aimless_plan"]),
    ]
    plan_only = _item(result, game_id, 31)
    assert _categories(plan_only) == [("aimless_plan", dictionary.CATEGORIES["aimless_plan"])]
    assert _field(plan_only, "phase") is None
    assert _field(plan_only, "win_drop") == pytest.approx(12.5)
    assert _field(plan_only, "time_spent") == pytest.approx(7.0)


# ------------------------------------------------------------ K3


def test_list_filters(conn):
    game_id = _plan_fixture(conn)
    _mistake(conn, game_id, 61, "missed_own_chance")
    _mistake(conn, game_id, 71, "other_middlegame", quality="inaccuracy")
    everything = [(game_id, 21), (game_id, 31), (game_id, 61), (game_id, 71)]
    assert _keys(_list(conn)) == everything

    assert _keys(_list(conn, lens="plans")) == [(game_id, 21), (game_id, 31)]
    assert _keys(_list(conn, category="aimless_plan")) == [(game_id, 21), (game_id, 31)]
    assert _keys(_list(conn, category="hasty_move")) == [(game_id, 21)]
    assert _keys(_list(conn, lens="other")) == [(game_id, 71)]

    assert _keys(_list(conn, lens="no_such_lens")) == everything
    assert _keys(_list(conn, category="no_such_category")) == everything


# ------------------------------------------------------------ K4


def _string_values(item):
    """Every string field of an item: the move label is one of them (its field name is not fixed by the plan)."""
    if isinstance(item, dict):
        values = item.values()
    elif hasattr(item, "_asdict"):
        values = item._asdict().values()
    else:
        values = [getattr(item, name) for name in dir(item) if not name.startswith("_")]
    return {value for value in values if isinstance(value, str)}


def test_list_moves(conn):
    white = _game(conn, "white", "2026-11-25T12:00:00Z", color="white")
    _mistake(conn, white, 23, "hasty_move", color="white", san="Nf3", uci="g1f3",
             fen="rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 12", best="e2e4")
    black = _game(conn, "black", "2026-11-20T12:00:00Z", color="black")
    _mistake(conn, black, 24, "hasty_move", color="black", san="Nf6", uci="g8f6",
             fen="rnbqkbnr/pppppppp/8/8/8/5N2/PPPPPPPP/RNBQKB1R b KQkq - 1 12", best="b8c6")
    # Black to move: White's e2e4 is illegal here.
    _mistake(conn, black, 26, "hasty_move", color="black", san="Nf6", uci="g8f6",
             fen="rnbqkbnr/pppppppp/8/8/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 0 13", best="e2e4")

    result = _list(conn)
    assert _keys(result) == [(white, 23), (black, 24), (black, 26)]

    white_item = _item(result, white, 23)
    assert _field(white_item, "best_san") == "e4"
    assert "12. Nf3" in _string_values(white_item)
    black_item = _item(result, black, 24)
    assert _field(black_item, "best_san") == "Nc6"
    assert "12... Nf6" in _string_values(black_item)
    assert _field(_item(result, black, 26), "best_san") is None


# ------------------------------------------------------------ K5


def test_list_paging(conn):
    games = []
    for day in (10, 12, 14, 16, 18):
        game_id = _game(conn, f"g{day}", f"2026-11-{day:02d}T12:00:00Z")
        _mistake(conn, game_id, 21, "hasty_move")
        games.append(game_id)
    newest_first = [(game_id, 21) for game_id in reversed(games)]
    settings = Settings()
    settings.set("mistakes.page_size", 2)

    second = _list(conn, settings, page=2)
    assert _keys(second) == newest_first[2:4]
    assert (_field(second, "page"), _field(second, "pages"), _field(second, "total")) == (2, 3, 5)

    beyond = _list(conn, settings, page=9)
    assert _keys(beyond) == newest_first[4:5]
    assert (_field(beyond, "page"), _field(beyond, "pages")) == (3, 3)

    zero = _list(conn, settings, page=0)
    assert _keys(zero) == newest_first[0:2]
    assert (_field(zero, "page"), _field(zero, "pages")) == (1, 3)


# ------------------------------------------------------------ K6


def test_list_no_fact_build(conn, monkeypatch):
    import chess_coach.games
    import chess_coach.lenses.facts
    import chess_coach.lenses.report
    import chess_coach.lenses.run

    def boom(*args, **kwargs):
        raise AssertionError("list_mistakes must not build facts")

    for module in (chess_coach.lenses.facts, chess_coach.games, chess_coach.lenses.run, chess_coach.lenses.report):
        monkeypatch.setattr(module, "build_facts", boom)
    monkeypatch.setattr(mistakes, "build_facts", boom, raising=False)

    game_id = _plan_fixture(conn)
    _mistake(conn, game_id, 61, "missed_own_chance", best="d2d4")

    result = _list(conn)

    assert _keys(result) == [(game_id, 21), (game_id, 31), (game_id, 61)]
    assert _field(_item(result, game_id, 61), "best_san") == "d4"


# ------------------------------------------------------------ M2 helpers

TAB_KEYS = ("all", "tactics", "opening", "plans", "endgames", "other")


def _summary(conn, time_class="rapid", settings=None, **kwargs):
    return mistakes.summary(conn, 1, settings or Settings(), SINCE, time_class, **kwargs)


def _tabs(result):
    tabs = _field(result, "tabs")
    return {key: _field(tabs, key) for key in TAB_KEYS}


def _rows(result):
    return list(_field(result, "rows"))


def _row_keys(result):
    return [_field(row, "key") for row in _rows(result)]


def _summary_row(result, key):
    for row in _rows(result):
        if _field(row, "key") == key:
            return row
    raise AssertionError(f"no row {key!r}")


# ------------------------------------------------------------ M2 K1


def test_summary_tabs(conn):
    from chess_coach.lenses import cost

    _plan_fixture(conn)

    result = _summary(conn)

    # Items, not categories: the hasty_move ply with its aimless_plan review counts once in All.
    assert _tabs(result) == {"all": 2, "tactics": 1, "opening": 0, "plans": 2, "endgames": 0, "other": 0}
    # The plans row under All counts both aimless_plan reviews, as category_costs does.
    assert _field(_summary_row(result, "plans"), "mistakes") == 2
    costs = cost.category_costs(conn, 1, Settings(), since=SINCE, time_class="rapid")
    assert costs["aimless_plan"].mistakes == 2


# ------------------------------------------------------------ M2 K2


def test_summary_rows(conn):
    first = _game(conn, "s1", "2026-11-10T12:00:00Z")
    _mistake(conn, first, 21, "hasty_move", win_drop=20.0)
    second = _game(conn, "s2", "2026-11-12T12:00:00Z")
    _mistake(conn, second, 21, "hasty_move", win_drop=10.0)
    third = _game(conn, "s3", "2026-11-14T12:00:00Z")
    _mistake(conn, third, 21, "missed_own_chance", win_drop=10.0)
    # A fourth analysed game with no mistake: it only adds to the base.
    fourth = _game(conn, "s4", "2026-11-16T12:00:00Z")
    _move(conn, fourth, 21, win_drop=1.0)

    everything = _summary(conn)
    assert _field(everything, "games") == 4
    assert _row_keys(everything) == ["tactics"]
    tactics = _summary_row(everything, "tactics")
    # (30 + 10) win% lost over 4 analysed games.
    assert _field(tactics, "cost_per_game") == pytest.approx(10.0)
    assert _field(tactics, "share") == pytest.approx(1.0)

    by_lens = _summary(conn, lens="tactics")
    assert _row_keys(by_lens) == ["hasty_move", "missed_own_chance"]
    hasty = _summary_row(by_lens, "hasty_move")
    assert (_field(hasty, "cost_per_game"), _field(hasty, "share")) == (pytest.approx(7.5), pytest.approx(1.0))
    missed = _summary_row(by_lens, "missed_own_chance")
    assert (_field(missed, "cost_per_game"), _field(missed, "share")) == (pytest.approx(2.5), pytest.approx(1 / 3))


# ------------------------------------------------------------ M2 K3


def test_summary_empty(conn):
    zero_tabs = {key: 0 for key in TAB_KEYS}

    # No analysed game in the scope: a zero base, no division error.
    nothing = _summary(conn)
    assert _field(nothing, "games") == 0
    assert _tabs(nothing) == zero_tabs
    assert _rows(nothing) == []

    # Analysed games, but no mistake.
    clean = _game(conn, "clean", "2026-11-20T12:00:00Z")
    _move(conn, clean, 21, win_drop=2.0, time_spent=4.0)
    no_mistakes = _summary(conn)
    assert _field(no_mistakes, "games") == 1
    assert _tabs(no_mistakes) == zero_tabs
    assert _rows(no_mistakes) == []
    assert _rows(_summary(conn, lens="tactics")) == []

    # A blitz scope where every cost is 0: a rule row with a NULL drop, and a plan review on that same ply.
    blitz = _game(conn, "zero", "2026-11-22T12:00:00Z", time_class="blitz")
    _mistake(conn, blitz, 21, "hasty_move", win_drop=None)
    _note(conn, blitz, 21)
    _review(conn, blitz, 21, "aimless_plan")

    zero_cost = _summary(conn, time_class="blitz")
    assert _field(zero_cost, "games") == 1
    assert sorted(_row_keys(zero_cost)) == ["plans", "tactics"]
    for row in _rows(zero_cost):
        assert _field(row, "cost_per_game") == pytest.approx(0.0)
        assert _field(row, "share") == 0
    plans = _summary(conn, time_class="blitz", lens="plans")
    assert _row_keys(plans) == ["aimless_plan"]
    assert _field(_summary_row(plans, "aimless_plan"), "share") == 0


# ------------------------------------------------------------ plan 060: motif rows (AC-08)


def _tagged(game_id, ply, win_drop, missed=(), allowed=(), categories=None):
    return {"game_id": game_id, "ply": ply, "win_drop": win_drop,
            "categories": categories if categories is not None else [{"key": "hasty_move", "lens": "tactics"}],
            "motifs": {"missed": list(missed), "allowed": list(allowed)}}


def test_motif_summary():
    items = [
        _tagged(1, 21, 30.0, missed=["fork", "pin"]),  # two tags: in both rows
        _tagged(2, 23, 10.0, missed=["fork"], allowed=["mate"]),
        _tagged(2, 25, 20.0, allowed=["mate"]),
        _tagged(3, 27, 50.0),  # no tags: in no row
        _tagged(3, 31, 12.5, categories=[{"key": "aimless_plan", "lens": "plans"}]),  # plan-only
    ]

    rows = mistakes.motif_summary(items, 4)

    assert [(row["set"], row["key"], row["mistakes"], row["games"]) for row in rows] == [
        ("missed", "fork", 2, 2),
        # Equal costs: the set, then the key.
        ("allowed", "mate", 2, 1),
        ("missed", "pin", 1, 1),
    ]
    assert [row["cost_per_game"] for row in rows] == pytest.approx([10.0, 7.5, 7.5])
    assert [row["share"] for row in rows] == pytest.approx([1.0, 0.75, 0.75])


def test_motif_summary_without_tags():
    assert mistakes.motif_summary([_tagged(1, 21, 30.0), _tagged(2, 23, 10.0)], 2) == []


# ------------------------------------------------------------ strength and material filters (plan 062 M6)

# The player is White unless said otherwise; the material is the player's, in pawns.
LEVEL = START
WHITE_PAWN_DOWN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPP1/RNBQKBNR w KQkq - 0 1"
WHITE_KNIGHT_UP = "r1bqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
BLACK_TO_MOVE_WHITE_PAWN_DOWN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPP1/RNBQKBNR b KQkq - 0 1"


def _rate(conn, game_id, player, opponent):
    conn.execute("UPDATE games SET player_rating = ?, opponent_rating = ? WHERE id = ?", (player, opponent, game_id))
    conn.commit()


def _tagged_mistake(conn, game_id, ply, category, missed=(), **move):
    """A player's move with a mistakes row whose details hold missed motif tags."""
    move.setdefault("quality", "mistake")
    move.setdefault("win_drop", 20.0)
    _move(conn, game_id, ply, **move)
    _row(conn, game_id, ply, category, {"win_drop": move["win_drop"], "phase": "middlegame",
                                        "motifs": {"missed": list(missed), "allowed": []}})


def _strength_fixture(conn):
    """Games of a 1500 player against 1399, 1400, 1600 and 1601, and two games missing a rating."""
    found = {}
    for day, name, player, opponent in ((10, "weaker", 1500, 1399), (11, "low_edge", 1500, 1400),
                                        (12, "high_edge", 1500, 1600), (13, "stronger", 1500, 1601),
                                        (14, "no_opponent", 1500, None), (15, "no_player", None, 1700)):
        game_id = _game(conn, name, f"2026-11-{day:02d}T12:00:00Z")
        _rate(conn, game_id, player, opponent)
        _tagged_mistake(conn, game_id, 21, "hasty_move", missed=("fork",))
        found[name] = game_id
    # The stronger game also holds a plans mistake without a motif.
    _tagged_mistake(conn, found["stronger"], 31, "bad_exchange")
    return found


def test_list_strength(conn):
    """Plan 062 AC-08: weaker below player − band, stronger above player + band, similar within; both ratings."""
    ids = _strength_fixture(conn)
    settings = Settings()
    settings.set("games.opponent_band", 100)

    assert _keys(_list(conn, settings, strength="weaker")) == [(ids["weaker"], 21)]
    assert _keys(_list(conn, settings, strength="similar")) == [(ids["high_edge"], 21), (ids["low_edge"], 21)]
    assert _keys(_list(conn, settings, strength="stronger")) == [(ids["stronger"], 21), (ids["stronger"], 31)]
    assert _field(_list(conn, settings, strength="stronger"), "total") == 2

    # ANDed with the lens, the category and the motif filters.
    assert _keys(_list(conn, settings, strength="stronger", lens="tactics")) == [(ids["stronger"], 21)]
    assert _keys(_list(conn, settings, strength="stronger", category="bad_exchange")) == [(ids["stronger"], 31)]
    assert _keys(_list(conn, settings, strength="stronger", motif=("missed", "fork"))) == [(ids["stronger"], 21)]
    assert _keys(_list(conn, settings, strength="weaker", lens="plans")) == []

    # The band is the setting.
    settings.set("games.opponent_band", 1)
    assert _keys(_list(conn, settings, strength="similar")) == []
    assert _keys(_list(conn, settings, strength="weaker")) == [(ids["low_edge"], 21), (ids["weaker"], 21)]
    assert _keys(_list(conn, settings, strength="stronger")) == [
        (ids["stronger"], 21), (ids["stronger"], 31), (ids["high_edge"], 21)]


def _material_fixture(conn):
    """One item each: White level, White a pawn down, White a knight up, Black a pawn up, and a plan-only item."""
    found = {}
    for day, name, color, fen in ((10, "level", "white", LEVEL), (11, "down", "white", WHITE_PAWN_DOWN),
                                  (12, "up", "white", WHITE_KNIGHT_UP),
                                  (13, "black_up", "black", BLACK_TO_MOVE_WHITE_PAWN_DOWN)):
        game_id = _game(conn, name, f"2026-11-{day:02d}T12:00:00Z", color=color)
        _rate(conn, game_id, 1500, 1500 if name != "up" else 1700)
        uci = "g8f6" if color == "black" else "g1f3"
        _tagged_mistake(conn, game_id, 22 if color == "black" else 21, "hasty_move", color=color, uci=uci,
                        san="Nf6" if color == "black" else "Nf3", fen=fen)
        found[name] = game_id
    return found


def test_list_material(conn):
    """Plan 062 AC-09: up from `mistakes.material_level_pawns`, down from minus that, level in between."""
    ids = _material_fixture(conn)
    settings = Settings()
    assert settings.get("mistakes.material_level_pawns") == 1

    assert _keys(_list(conn, settings, material="up")) == [(ids["black_up"], 22), (ids["up"], 21)]
    assert _keys(_list(conn, settings, material="down")) == [(ids["down"], 21)]
    assert _keys(_list(conn, settings, material="level")) == [(ids["level"], 21)]

    # ANDed with the strength filter.
    assert _keys(_list(conn, settings, material="up", strength="stronger")) == [(ids["up"], 21)]
    assert _keys(_list(conn, settings, material="down", strength="stronger")) == []
    assert _keys(_list(conn, settings, material="up", lens="tactics", category="hasty_move")) == [
        (ids["black_up"], 22), (ids["up"], 21)]

    # AC-07: a level of 3 pawns makes a pawn level and leaves the knight up.
    settings.set("mistakes.material_level_pawns", 3)
    assert _keys(_list(conn, settings, material="up")) == [(ids["up"], 21)]
    assert _keys(_list(conn, settings, material="down")) == []
    assert _keys(_list(conn, settings, material="level")) == [
        (ids["black_up"], 22), (ids["down"], 21), (ids["level"], 21)]
    settings.set("mistakes.material_level_pawns", 4)
    assert _keys(_list(conn, settings, material="up")) == []


def test_list_unknown_filters(conn):
    """Plan 062 AC-11 at the list: a value outside the filter's values filters nothing."""
    _strength_fixture(conn)
    everything = _keys(_list(conn))
    assert len(everything) == 7
    assert _keys(_list(conn, strength="equal")) == everything
    assert _keys(_list(conn, material="2")) == everything
