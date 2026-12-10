import json

import httpx
import pytest

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.sources import http, lichess

USERNAME = "alice"


# API assumptions kept in one place (the milestone does not fix them):
# - the profile passed to `import_games` is the `profiles` row as a mapping
#   with `id`, `source` and `username`;
# - `db` is the open connection from `chess_coach.db.connect()`;
# - the client is `http.PoliteClient(settings, conn, transport=..., sleep=...)`
#   as in tests/test_http.py;
# - the result exposes `new`, `skipped`, `failed`, `missing_fields` either as
#   attributes or as mapping keys.
def _profile(conn):
    cursor = conn.execute(
        "INSERT INTO profiles (source, username) VALUES ('lichess', ?)", (USERNAME,)
    )
    conn.commit()
    return {"id": cursor.lastrowid, "source": "lichess", "username": USERNAME}


def _client(settings, conn, handler):
    return http.PoliteClient(
        settings,
        conn,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: None,
    )


def _run(profile, conn, settings, handler):
    client = _client(settings, conn, handler)
    return lichess.import_games(profile, conn, client, settings)


def _count(result, name):
    if isinstance(result, dict):
        return result[name]
    return getattr(result, name)


def _settings(time_classes, max_games=0):
    settings = Settings.load()
    settings.set("import.time_classes", time_classes)
    settings.set("import.max_games", max_games)
    settings.save()
    return settings


def _load(fixtures_dir, name):
    text = (fixtures_dir / name).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _fake_lichess(games, calls):
    """A stand-in for the Lichess export: filters by perfType, since, until
    (both inclusive, ms on createdAt) and max, newest games first."""

    def handler(request):
        calls.append(request)
        if not request.url.path.startswith(f"/api/games/user/{USERNAME}"):
            return httpx.Response(404)
        params = request.url.params
        selected = list(games)
        perf = params.get("perfType")
        if perf:
            wanted = perf.split(",")
            selected = [g for g in selected if g["perf"] in wanted]
        if params.get("since") is not None:
            selected = [g for g in selected if g["createdAt"] >= int(params["since"])]
        if params.get("until") is not None:
            selected = [g for g in selected if g["createdAt"] <= int(params["until"])]
        selected.sort(key=lambda g: g["createdAt"], reverse=True)
        if params.get("max") is not None:
            selected = selected[: int(params["max"])]
        body = "".join(json.dumps(g) + "\n" for g in selected)
        return httpx.Response(
            200, text=body, headers={"Content-Type": "application/x-ndjson"}
        )

    return handler


def _empty_stream(calls):
    def handler(request):
        calls.append(request)
        return httpx.Response(
            200, text="", headers={"Content-Type": "application/x-ndjson"}
        )

    return handler


def _perf_requests(calls, perf):
    return [c for c in calls if c.url.params.get("perfType") == perf]


def _games(conn, profile):
    rows = conn.execute(
        "SELECT source_game_id, time_class, termination FROM games WHERE profile_id = ?",
        (profile["id"],),
    ).fetchall()
    return {row[0]: {"time_class": row[1], "termination": row[2]} for row in rows}


def _moves(conn, profile, source_game_id):
    rows = conn.execute(
        "SELECT m.san, m.clock_after FROM moves m JOIN games g ON g.id = m.game_id"
        " WHERE g.profile_id = ? AND g.source_game_id = ? ORDER BY m.ply",
        (profile["id"], source_game_id),
    ).fetchall()
    return [(row[0], row[1]) for row in rows]


def _game(game_id, created_at, status, winner, perf="rapid", moves="1. e4 e5 2. Nf3 Nc6"):
    result = {"white": "1-0", "black": "0-1"}.get(winner)
    if result is None:
        result = "*" if status in ("aborted", "noStart", "unknownFinish") else "1/2-1/2"
    headers = (
        f'[Event "Rated {perf} game"]\n[Site "https://lichess.org/{game_id}"]\n'
        f'[White "{USERNAME}"]\n[Black "zed"]\n[Result "{result}"]\n'
        '[Variant "Standard"]\n'
    )
    game = {
        "id": game_id,
        "rated": True,
        "variant": "standard",
        "speed": perf,
        "perf": perf,
        "createdAt": created_at,
        "lastMoveAt": created_at + 600000,
        "status": status,
        "players": {
            "white": {"user": {"name": USERNAME, "id": USERNAME}, "rating": 1500},
            "black": {"user": {"name": "zed", "id": "zed"}, "rating": 1500},
        },
        "opening": {"eco": "C44", "name": "King's Knight Opening", "ply": 4},
    }
    if winner:
        game["winner"] = winner
    if perf == "correspondence":
        game["daysPerTurn"] = 3
        game["pgn"] = headers + f'[TimeControl "-"]\n\n{moves} {result}\n\n\n'
    else:
        game["clock"] = {"initial": 600, "increment": 5, "totalTime": 800}
        game["pgn"] = headers + f'[TimeControl "600+5"]\n\n{moves} {result}\n\n\n'
    return game


def test_import_stream(data_dir, fixtures_dir):
    conn = db.connect()
    try:
        profile = _profile(conn)
        settings = _settings(["rapid", "daily"])
        correspondence = _game(
            "eeee0005", 1795060000000, "resign", "white", perf="correspondence"
        )
        games = _load(fixtures_dir, "lichess_export.ndjson") + [correspondence]
        calls = []

        result = _run(profile, conn, settings, _fake_lichess(games, calls))

        stored = _games(conn, profile)
        assert set(stored) == {"aaaa0001", "bbbb0002", "eeee0005"}
        assert "cccc0003" not in stored  # the aborted game
        assert stored["aaaa0001"]["time_class"] == "rapid"
        assert stored["bbbb0002"]["time_class"] == "rapid"
        assert stored["eeee0005"]["time_class"] == "daily"
        assert _count(result, "new") == 3
        assert _count(result, "skipped") == 1
        assert _count(result, "failed") == 0
        # The rapid game without [%clk] is a gap; the daily game is not.
        assert dict(_count(result, "missing_fields")) == {"clk": 1}

        # The game with [%clk]: every ply with its clock, in seconds.
        with_clock = _moves(conn, profile, "aaaa0001")
        assert [san for san, _ in with_clock] == [
            "e4", "e5", "Bc4", "Nc6", "Qh5", "Nf6", "Qxf7#",
        ]
        assert [clock for _, clock in with_clock] == pytest.approx(
            [603, 602, 598, 595, 590, 581, 587]
        )

        # The game without [%clk]: moves stored, no clocks.
        without_clock = _moves(conn, profile, "bbbb0002")
        assert [san for san, _ in without_clock] == [
            "d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5", "Be7",
        ]
        assert [clock for _, clock in without_clock] == [None] * 8
    finally:
        conn.close()


def test_clocks_dropped_by_unreadable_time_control_are_missing(data_dir):
    # A rapid game with [%clk] comments but no readable TimeControl: its moves
    # are stored without clocks, so the clock gap must be counted.
    settings = _settings(["rapid"])
    conn = db.connect()
    try:
        profile = _profile(conn)
        game = _game("tcnone01", 1_000_000, "mate", "white")
        game["pgn"] = game["pgn"].replace('[TimeControl "600+5"]', '[TimeControl "-"]').replace(
            "1. e4 e5 2. Nf3 Nc6",
            "1. e4 { [%clk 0:10:00] } e5 { [%clk 0:10:00] } 2. Nf3 { [%clk 0:09:58] } Nc6 { [%clk 0:09:57] }",
        )
        result = _run(profile, conn, settings, _fake_lichess([game], []))
        assert [clock for _, clock in _moves(conn, profile, "tcnone01")] == [None] * 4
        assert dict(_count(result, "missing_fields")) == {"clk": 1}
    finally:
        conn.close()


def test_since_on_second_run(data_dir, fixtures_dir):
    conn = db.connect()
    try:
        profile = _profile(conn)
        settings = _settings(["rapid"])
        games = _load(fixtures_dir, "lichess_export.ndjson")
        first_calls = []
        _run(profile, conn, settings, _fake_lichess(games, first_calls))
        stored_before = _games(conn, profile)
        assert set(stored_before) == {"aaaa0001", "bbbb0002"}
        newest_stored = max(
            g["createdAt"] for g in games if g["id"] in stored_before
        )

        second_calls = []
        result = _run(profile, conn, settings, _empty_stream(second_calls))

        since_values = [
            int(c.url.params["since"])
            for c in _perf_requests(second_calls, "rapid")
            if c.url.params.get("since") is not None
        ]
        assert since_values, "the second run made no request with `since`"
        # Strictly after the newest stored game, and no later than 1 ms after
        # it (Lichess `since` is inclusive), so no game in between is lost.
        assert all(value == newest_stored + 1 for value in since_values)
        assert _count(result, "new") == 0
        assert _games(conn, profile) == stored_before
    finally:
        conn.close()


STATUS_TERMINATIONS = {
    "mate": ("white", "checkmated"),
    "resign": ("black", "resigned"),
    "outoftime": ("white", "timeout"),
    "timeout": ("black", "abandoned"),
    "draw": (None, "draw"),
    "stalemate": (None, "stalemate"),
    "cheat": ("white", "cheat"),
    "unknownFinish": (None, "unknown"),
}
SKIPPED_STATUSES = {"aborted": None, "noStart": None, "variantEnd": "white"}


def test_status_mapping(data_dir):
    conn = db.connect()
    try:
        profile = _profile(conn)
        settings = _settings(["rapid"])
        games = []
        created_at = 1795200000000
        for status, (winner, _) in STATUS_TERMINATIONS.items():
            games.append(_game(f"st-{status}", created_at, status, winner))
            created_at -= 1000000
        for status, winner in SKIPPED_STATUSES.items():
            games.append(_game(f"st-{status}", created_at, status, winner))
            created_at -= 1000000
        calls = []

        result = _run(profile, conn, settings, _fake_lichess(games, calls))

        stored = _games(conn, profile)
        assert {
            game_id: row["termination"] for game_id, row in stored.items()
        } == {
            f"st-{status}": termination
            for status, (_, termination) in STATUS_TERMINATIONS.items()
        }
        for status in SKIPPED_STATUSES:
            assert f"st-{status}" not in stored
        assert _count(result, "new") == len(STATUS_TERMINATIONS)
        assert _count(result, "skipped") == len(SKIPPED_STATUSES)
    finally:
        conn.close()


def test_new_time_class_backfills(data_dir, fixtures_dir):
    conn = db.connect()
    try:
        profile = _profile(conn)
        games = _load(fixtures_dir, "lichess_export.ndjson") + _load(
            fixtures_dir, "lichess_blitz.ndjson"
        )
        settings = _settings(["rapid"])
        first_calls = []
        _run(profile, conn, settings, _fake_lichess(games, first_calls))
        assert "dddd0004" not in _games(conn, profile)
        assert _perf_requests(first_calls, "blitz") == []

        settings.set("import.time_classes", ["rapid", "blitz"])
        settings.save()
        second_calls = []
        result = _run(profile, conn, settings, _fake_lichess(games, second_calls))

        assert _perf_requests(second_calls, "blitz") != []
        stored = _games(conn, profile)
        assert "dddd0004" in stored
        assert stored["dddd0004"]["time_class"] == "blitz"
        assert _count(result, "new") == 1
    finally:
        conn.close()


def test_max_games_then_raise(data_dir, fixtures_dir):
    conn = db.connect()
    try:
        profile = _profile(conn)
        games = _load(fixtures_dir, "lichess_export.ndjson") + _load(
            fixtures_dir, "lichess_blitz.ndjson"
        )
        created = {g["id"]: g["createdAt"] for g in games}
        settings = _settings(["rapid", "blitz"], max_games=1)
        first_calls = []
        _run(profile, conn, settings, _fake_lichess(games, first_calls))

        stored = _games(conn, profile)
        per_class = {}
        for row in stored.values():
            per_class[row["time_class"]] = per_class.get(row["time_class"], 0) + 1
        assert per_class == {"rapid": 1, "blitz": 1}
        oldest_rapid = min(
            created[game_id]
            for game_id, row in stored.items()
            if row["time_class"] == "rapid"
        )

        settings.set("import.max_games", 0)
        settings.save()
        second_calls = []
        _run(profile, conn, settings, _fake_lichess(games, second_calls))

        until_values = [
            int(c.url.params["until"])
            for c in _perf_requests(second_calls, "rapid")
            if c.url.params.get("until") is not None
        ]
        assert until_values, "the second run made no rapid request with `until`"
        # The plan: `until` = oldest - 1, just before the oldest stored game.
        assert until_values[0] == oldest_rapid - 1
    finally:
        conn.close()


def _fake_lichess_with_ongoing(games, calls):
    """As `_fake_lichess`, but games still being played are listed only when
    the request asks for them with `ongoing=true`, as the real export does."""
    with_ongoing = _fake_lichess(games, calls)
    finished_only = _fake_lichess(
        [g for g in games if g["status"] not in ("created", "started")], calls
    )

    def handler(request):
        if request.url.params.get("ongoing") == "true":
            return with_ongoing(request)
        return finished_only(request)

    return handler


def test_class_without_games_imports_later_games(data_dir):
    settings = _settings(["rapid"])
    conn = db.connect()
    try:
        profile = _profile(conn)
        _run(profile, conn, settings, _empty_stream([]))
        later = [_game("late0001", 5_000_000, "mate", "white")]
        result = _run(profile, conn, settings, _fake_lichess(later, []))
        assert _count(result, "new") == 1
        assert set(_games(conn, profile)) == {"late0001"}
    finally:
        conn.close()


def test_game_finished_after_newer_game(data_dir):
    settings = _settings(["daily"])
    conn = db.connect()
    try:
        profile = _profile(conn)
        older = _game("open0001", 1_000_000, "started", None, perf="correspondence")
        newer = _game("done0002", 2_000_000, "mate", "white", perf="correspondence")
        _run(profile, conn, settings, _fake_lichess_with_ongoing([older, newer], []))
        assert set(_games(conn, profile)) == {"done0002"}

        older = dict(older, status="resign", winner="white")
        result = _run(profile, conn, settings, _fake_lichess_with_ongoing([older, newer], []))
        assert _count(result, "new") == 1
        assert set(_games(conn, profile)) == {"open0001", "done0002"}
    finally:
        conn.close()


def test_insufficient_material_claim_is_a_draw():
    row = lichess.map_game(_game("claim001", 1_000_000, "insufficientMaterialClaim", None), USERNAME)
    assert row is not None
    assert (row.result, row.termination) == ("draw", "insufficient")


def test_ongoing_game_kept_when_a_later_request_fails(data_dir):
    settings = _settings(["daily"], max_games=2)
    conn = db.connect()
    try:
        profile = _profile(conn)
        newer = _game("done0003", 3_000_000, "mate", "white", perf="correspondence")
        playing = _game("open0002", 2_000_000, "started", None, perf="correspondence")
        older = _game("done0001", 1_000_000, "resign", "white", perf="correspondence")
        games = [newer, playing, older]
        failing = []
        fake = _fake_lichess_with_ongoing(games, [])

        def handler(request):
            if failing and request.url.params.get("until") is not None:
                return httpx.Response(500)
            return fake(request)

        failing.append(True)
        with pytest.raises(http.HttpError):
            _run(profile, conn, settings, handler)
        assert set(_games(conn, profile)) == {"done0003"}

        games[1] = dict(playing, status="resign", winner="white")
        failing.clear()
        _run(profile, conn, settings, handler)
        assert "open0002" in _games(conn, profile)
    finally:
        conn.close()
