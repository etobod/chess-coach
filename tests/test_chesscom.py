import copy
import io
import json
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime

import chess.pgn
import httpx
import pytest

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.sources import chesscom, http

FIXTURE_FILES = {
    "archives": "chesscom_archives.json",
    "2026/10": "chesscom_2026_10.json",
    "2026/11": "chesscom_2026_11.json",
}

USERNAME = "alice"
ARCHIVES_PATH = f"/pub/player/{USERNAME}/games/archives"
OCTOBER = "2026/10"
NOVEMBER = "2026/11"

# Game URLs of the hand-written fixtures.
OCT_RAPID = "https://www.chess.com/game/live/150000000001"
OCT_BLITZ = "https://www.chess.com/game/live/150000000002"
NOV_WON = "https://www.chess.com/game/live/150000000003"  # rapid, no clocks
NOV_BLITZ = "https://www.chess.com/game/live/150000000004"
NOV_LOST = "https://www.chess.com/game/live/150000000005"  # rapid, newest
NOV_LATE = "https://www.chess.com/game/live/150000000006"  # built in memory

ALL_URLS = [OCT_RAPID, OCT_BLITZ, NOV_WON, NOV_BLITZ, NOV_LOST, NOV_LATE]

LATE_NOVEMBER = date(2026, 11, 28)

# A rapid November game the player finishes after an earlier import.
LATE_GAME = {
    "url": NOV_LATE,
    "pgn": (
        '[Event "Live Chess"]\n[Site "Chess.com"]\n[Date "2026.11.29"]\n'
        '[Round "-"]\n[White "alice"]\n[Black "gina"]\n[Result "1-0"]\n'
        '[Timezone "UTC"]\n[ECO "C41"]\n'
        '[ECOUrl "https://www.chess.com/openings/Philidor-Defense"]\n'
        '[UTCDate "2026.11.29"]\n[UTCTime "17:50:00"]\n[WhiteElo "1520"]\n'
        '[BlackElo "1505"]\n[TimeControl "600"]\n'
        '[Termination "alice won by resignation"]\n[StartTime "17:50:00"]\n'
        '[EndDate "2026.11.29"]\n[EndTime "18:00:00"]\n'
        '[Link "https://www.chess.com/game/live/150000000006"]\n\n'
        "1. e4 {[%clk 0:09:58]} 1... e5 {[%clk 0:09:57.5]} "
        "2. Nf3 {[%clk 0:09:54.2]} 2... d6 {[%clk 0:09:50.1]} "
        "3. d4 {[%clk 0:09:49.9]} 3... exd4 {[%clk 0:09:44]} "
        "4. Nxd4 {[%clk 0:09:46.3]} 4... Nf6 {[%clk 0:09:37.8]} "
        "5. Nc3 {[%clk 0:09:40]} 5... Be7 {[%clk 0:09:30.2]} 1-0\n"
    ),
    "time_control": "600",
    "end_time": 1795975200,
    "rated": True,
    "time_class": "rapid",
    "rules": "chess",
    "white": {"rating": 1520, "result": "win", "username": "alice"},
    "black": {"rating": 1505, "result": "resigned", "username": "gina"},
}


def _load_fixture(fixtures_dir, name):
    return json.loads((fixtures_dir / FIXTURE_FILES[name]).read_text(encoding="utf-8"))


class FakeChessCom:
    """chess.com PubAPI behind an httpx.MockTransport.

    Month archives carry an ETag and a Last-Modified that change whenever the
    month's content changes; a conditional request whose validator matches the
    current content gets a 304. Every request is recorded.
    """

    def __init__(self, fixtures_dir):
        self.archives = _load_fixture(fixtures_dir, "archives")
        self.months = {
            OCTOBER: _load_fixture(fixtures_dir, OCTOBER),
            NOVEMBER: _load_fixture(fixtures_dir, NOVEMBER),
        }
        self.versions = {month: 1 for month in self.months}
        self.requests = []

    def add_game(self, month, game):
        self.months[month]["games"].append(copy.deepcopy(game))
        self.versions[month] += 1

    def _validators(self, month):
        version = self.versions[month]
        etag = f'"{month.replace("/", "-")}-v{version}"'
        moment = datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(hours=version)
        return etag, format_datetime(moment, usegmt=True)

    def handler(self, request):
        path = request.url.path
        if_none_match = request.headers.get("If-None-Match")
        if_modified_since = request.headers.get("If-Modified-Since")
        conditional = if_none_match is not None or if_modified_since is not None

        if path == ARCHIVES_PATH:
            response = httpx.Response(200, json=self.archives)
            self.requests.append((path, conditional, response.status_code))
            return response

        for month in self.months:
            if path == f"/pub/player/{USERNAME}/games/{month}":
                etag, last_modified = self._validators(month)
                if if_none_match is not None:
                    not_modified = if_none_match == etag
                elif if_modified_since is not None:
                    not_modified = if_modified_since == last_modified
                else:
                    not_modified = False
                headers = {"ETag": etag, "Last-Modified": last_modified}
                if not_modified:
                    response = httpx.Response(304, headers=headers)
                else:
                    response = httpx.Response(
                        200, json=self.months[month], headers=headers
                    )
                self.requests.append((path, conditional, response.status_code))
                return response

        self.requests.append((path, conditional, 404))
        return httpx.Response(404, json={"code": 0, "message": "not found"})

    def month_requests(self, month):
        """(conditional, status) of every request made for the month."""
        path = f"/pub/player/{USERNAME}/games/{month}"
        return [(cond, status) for p, cond, status in self.requests if p == path]


# API assumptions kept in one place (the milestone does not fix them):
# - the profile passed to `import_games` is the `profiles` row as read from
#   the connection `db.connect()` returns;
# - `PoliteClient(settings, conn, transport=..., sleep=...)` as in test_http.py;
# - the result exposes `new`, `skipped`, `failed` and `missing_fields`
#   (a mapping of field name to count) as attributes;
# - a stored game is found by its `url` column or by its `source_game_id`
#   (the game URL or the number at its end).
def _settings(contact="tester@example.org", time_classes=("rapid",), max_games=0):
    settings = Settings.load()
    settings.set("import.contact", contact)
    settings.set("import.time_classes", list(time_classes))
    settings.set("import.max_games", max_games)
    settings.save()
    return settings


def _connect_with_profile():
    conn = db.connect()
    conn.execute(
        "INSERT INTO profiles (source, username) VALUES (?, ?)", ("chesscom", USERNAME)
    )
    conn.commit()
    profile = conn.execute(
        "SELECT * FROM profiles WHERE source = ? AND username = ?",
        ("chesscom", USERNAME),
    ).fetchone()
    return conn, profile


def _run(conn, profile, settings, server, today):
    client = http.PoliteClient(
        settings,
        conn,
        transport=httpx.MockTransport(server.handler),
        sleep=lambda seconds: None,
    )
    return chesscom.import_games(profile, conn, client, settings, today=today)


def _rows(conn, sql, params=()):
    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _fixture_url(row):
    for url in ALL_URLS:
        number = url.rsplit("/", 1)[1]
        if row["url"] == url or row["source_game_id"] in (url, number):
            return url
    raise AssertionError(f"stored game matches no fixture game: {row}")


def _stored(conn):
    """Fixture URL -> stored `games` row."""
    rows = _rows(conn, "SELECT * FROM games")
    stored = {_fixture_url(row): row for row in rows}
    assert len(stored) == len(rows)
    return stored


def _urls(conn, time_class=None):
    return {
        url
        for url, row in _stored(conn).items()
        if time_class is None or row["time_class"] == time_class
    }


def _expected_sans(pgn_text):
    game = chess.pgn.read_game(io.StringIO(pgn_text))
    board = game.board()
    sans = []
    for move in game.mainline_moves():
        sans.append(board.san(move))
        board.push(move)
    return sans


def _fixture_games(server):
    return {
        game["url"]: game
        for month in server.months.values()
        for game in month["games"]
    }


def test_import_months(data_dir, fixtures_dir):
    server = FakeChessCom(fixtures_dir)
    settings = _settings()
    conn, profile = _connect_with_profile()
    try:
        result = _run(conn, profile, settings, server, LATE_NOVEMBER)

        assert result.new == 3
        assert result.skipped == 2
        assert result.failed == 0
        assert dict(result.missing_fields) == {"clk": 1}

        stored = _stored(conn)
        assert set(stored) == {OCT_RAPID, NOV_WON, NOV_LOST}
        assert {row["time_class"] for row in stored.values()} == {"rapid"}

        games = _fixture_games(server)
        for url, row in stored.items():
            moves = _rows(
                conn,
                "SELECT ply, san, clock_after FROM moves WHERE game_id = ? ORDER BY ply",
                (row["id"],),
            )
            assert [move["san"] for move in moves] == _expected_sans(games[url]["pgn"]), url
    finally:
        conn.close()


def test_second_run_fetches_nothing_new(data_dir, fixtures_dir):
    server = FakeChessCom(fixtures_dir)
    settings = _settings()
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, LATE_NOVEMBER)
        before = _urls(conn)
        server.requests.clear()

        result = _run(conn, profile, settings, server, LATE_NOVEMBER)

        # October ended before the first run fetched it: complete, not asked.
        assert server.month_requests(OCTOBER) == []
        # November is the current month: asked again, conditionally.
        november = server.month_requests(NOVEMBER)
        assert len(november) == 1
        assert november[0][0] is True
        assert result.new == 0
        assert _urls(conn) == before
    finally:
        conn.close()


def test_month_completed_after_it_ends(data_dir, fixtures_dir, tmp_path, monkeypatch):
    # A rapid game is added to November after run 1.
    server = FakeChessCom(fixtures_dir)
    settings = _settings()
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, date(2026, 11, 25))
        assert _urls(conn) == {OCT_RAPID, NOV_WON, NOV_LOST}

        server.add_game(NOVEMBER, LATE_GAME)
        server.requests.clear()
        result = _run(conn, profile, settings, server, date(2026, 12, 3))
        assert len(server.month_requests(NOVEMBER)) >= 1
        assert result.new == 1
        assert _urls(conn) == {OCT_RAPID, NOV_WON, NOV_LOST, NOV_LATE}
        assert _stored(conn)[NOV_LATE]["time_class"] == "rapid"

        server.requests.clear()
        _run(conn, profile, settings, server, date(2026, 12, 5))
        assert server.month_requests(NOVEMBER) == []
    finally:
        conn.close()

    # No new game: the December fetch of November gets a 304 and completes it.
    monkeypatch.setenv("CHESS_COACH_DATA", str(tmp_path / "no_new_game"))
    server = FakeChessCom(fixtures_dir)
    settings = _settings()
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, date(2026, 11, 25))

        server.requests.clear()
        result = _run(conn, profile, settings, server, date(2026, 12, 3))
        assert server.month_requests(NOVEMBER) == [(True, 304)]
        assert result.new == 0

        server.requests.clear()
        _run(conn, profile, settings, server, date(2026, 12, 5))
        assert server.month_requests(NOVEMBER) == []
        assert _urls(conn) == {OCT_RAPID, NOV_WON, NOV_LOST}
    finally:
        conn.close()


def test_field_mapping(data_dir, fixtures_dir):
    server = FakeChessCom(fixtures_dir)
    settings = _settings()
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, LATE_NOVEMBER)
        stored = _stored(conn)
        assert {NOV_LOST, NOV_WON} <= set(stored)

        lost = stored[NOV_LOST]
        assert lost["color"] == "white"
        assert lost["result"] == "loss"
        assert lost["termination"] == "resigned"
        assert lost["opponent_rating"] == 1550

        won = stored[NOV_WON]
        assert won["result"] == "win"
        assert won["termination"] == "timeout"
    finally:
        conn.close()


def test_max_games_then_raise(data_dir, fixtures_dir):
    server = FakeChessCom(fixtures_dir)
    settings = _settings(max_games=1)
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, LATE_NOVEMBER)
        assert _urls(conn) == {NOV_LOST}

        settings.set("import.max_games", 0)
        settings.save()
        result = _run(conn, profile, settings, server, LATE_NOVEMBER)

        assert result.new == 2
        assert _urls(conn) == {NOV_LOST, NOV_WON, OCT_RAPID}
    finally:
        conn.close()


def test_new_time_class_backfills(data_dir, fixtures_dir, tmp_path, monkeypatch):
    # No game limit: switching on blitz brings October's blitz game too.
    server = FakeChessCom(fixtures_dir)
    settings = _settings(time_classes=("rapid",))
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, LATE_NOVEMBER)
        assert _urls(conn, "blitz") == set()

        settings.set("import.time_classes", ["rapid", "blitz"])
        settings.save()
        _run(conn, profile, settings, server, LATE_NOVEMBER)

        assert _urls(conn, "blitz") == {OCT_BLITZ, NOV_BLITZ}
        assert _urls(conn, "rapid") == {OCT_RAPID, NOV_WON, NOV_LOST}
    finally:
        conn.close()

    # max_games=1 with the rapid limit already reached: the newest blitz game
    # still comes in.
    monkeypatch.setenv("CHESS_COACH_DATA", str(tmp_path / "limited"))
    server = FakeChessCom(fixtures_dir)
    settings = _settings(time_classes=("rapid",), max_games=1)
    conn, profile = _connect_with_profile()
    try:
        _run(conn, profile, settings, server, LATE_NOVEMBER)
        assert _urls(conn) == {NOV_LOST}

        settings.set("import.time_classes", ["rapid", "blitz"])
        settings.save()
        _run(conn, profile, settings, server, LATE_NOVEMBER)

        assert _urls(conn, "blitz") == {NOV_BLITZ}
        assert _urls(conn, "rapid") == {NOV_LOST}
    finally:
        conn.close()


def test_contact_required(data_dir, fixtures_dir):
    server = FakeChessCom(fixtures_dir)
    settings = _settings(contact="")
    conn, profile = _connect_with_profile()
    try:
        with pytest.raises(chesscom.ContactMissing):
            _run(conn, profile, settings, server, LATE_NOVEMBER)
        assert server.requests == []
    finally:
        conn.close()
