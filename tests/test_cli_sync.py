import re

import httpx
import pytest
from typer.testing import CliRunner

from chess_coach import db
from chess_coach.cli import app
from chess_coach.settings import Settings
from chess_coach.sources import http

runner = CliRunner()

ARCHIVES_URL = "https://api.chess.com/pub/player/{nick}/games/archives"
MONTH_URL = "https://api.chess.com/pub/player/{nick}/games/{year}/{month}"
LICHESS_USER_URL = "https://lichess.org/api/user/{nick}"


# API assumptions kept in one place (the milestone does not fix them):
# - all HTTP goes through `PoliteClient(settings, conn, transport=..., sleep=...)`
#   (see tests/test_http.py), so the tests swap in an `httpx.MockTransport` and a
#   sleep that does not wait by wrapping `PoliteClient.__init__`;
# - any request that bypasses it fails instead of reaching the network.
def _mock_http(monkeypatch, handler):
    original_init = http.PoliteClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["sleep"] = lambda seconds: None
        original_init(self, *args, **kwargs)

    def no_network(self, request):
        raise AssertionError(f"real network request: {request.url}")

    monkeypatch.setattr(http.PoliteClient, "__init__", init)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)


def _set_contact(value):
    settings = Settings.load()
    settings.set("import.contact", value)
    settings.save()


def _profile_rows():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT id, source, username FROM profiles").fetchall()
        return [tuple(row) for row in rows]
    finally:
        conn.close()


def _moves_game_column():
    """The `moves` column referencing `games` and the `games` column it points to."""
    conn = db.connect()
    try:
        return next(
            (row[3], row[4] or "id")
            for row in conn.execute("PRAGMA foreign_key_list(moves)").fetchall()
            if row[2] == "games"
        )
    finally:
        conn.close()


def _count(sql, *params):
    conn = db.connect()
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


# Small hand-written chess.com responses: one rapid game in October,
# one rapid and one blitz game in November 2026 (default classes: rapid only).
RAPID_NOVEMBER_PGN = """[Event "Live Chess"]
[Site "Chess.com"]
[Date "2026.11.15"]
[White "alice"]
[Black "opponent1"]
[Result "1-0"]
[TimeControl "600"]
[Termination "alice won by checkmate"]

1. e4 {[%clk 0:09:58]} 1... e5 {[%clk 0:09:57]} 2. Qh5 {[%clk 0:09:50]} 2... Nc6 {[%clk 0:09:45]} 3. Bc4 {[%clk 0:09:40]} 3... Nf6 {[%clk 0:09:30]} 4. Qxf7# {[%clk 0:09:35]} 1-0
"""

BLITZ_NOVEMBER_PGN = """[Event "Live Chess"]
[Site "Chess.com"]
[Date "2026.11.16"]
[White "opponent2"]
[Black "alice"]
[Result "0-1"]
[TimeControl "180"]
[Termination "alice won by resignation"]

1. f3 {[%clk 0:02:59]} 1... e5 {[%clk 0:02:58]} 2. g4 {[%clk 0:02:55]} 2... Qh4# {[%clk 0:02:50]} 0-1
"""

RAPID_OCTOBER_PGN = """[Event "Live Chess"]
[Site "Chess.com"]
[Date "2026.10.20"]
[White "opponent3"]
[Black "alice"]
[Result "1-0"]
[TimeControl "600"]
[Termination "opponent3 won by resignation"]

1. d4 {[%clk 0:09:59]} 1... d5 {[%clk 0:09:58]} 2. c4 {[%clk 0:09:55]} 1-0
"""


def _game(url, pgn, time_class, time_control, end_time, white, black):
    return {
        "url": url,
        "pgn": pgn,
        "time_control": time_control,
        "end_time": end_time,
        "rated": True,
        "time_class": time_class,
        "rules": "chess",
        "white": white,
        "black": black,
    }


def _player(username, rating, result):
    return {"username": username, "rating": rating, "result": result}


NOVEMBER = {
    "games": [
        _game(
            "https://www.chess.com/game/live/1001",
            RAPID_NOVEMBER_PGN,
            "rapid",
            "600",
            1794744000,
            _player("alice", 1500, "win"),
            _player("opponent1", 1480, "checkmated"),
        ),
        _game(
            "https://www.chess.com/game/live/1002",
            BLITZ_NOVEMBER_PGN,
            "blitz",
            "180",
            1794830400,
            _player("opponent2", 1400, "checkmated"),
            _player("alice", 1450, "win"),
        ),
    ]
}

OCTOBER = {
    "games": [
        _game(
            "https://www.chess.com/game/live/901",
            RAPID_OCTOBER_PGN,
            "rapid",
            "600",
            1792497600,
            _player("opponent3", 1520, "win"),
            _player("alice", 1490, "resigned"),
        ),
    ]
}


def _chesscom_alice(request):
    url = str(request.url).split("?")[0]
    if url == ARCHIVES_URL.format(nick="alice"):
        return httpx.Response(
            200,
            json={
                "archives": [
                    MONTH_URL.format(nick="alice", year="2026", month="10"),
                    MONTH_URL.format(nick="alice", year="2026", month="11"),
                ]
            },
        )
    if url == MONTH_URL.format(nick="alice", year="2026", month="10"):
        return httpx.Response(200, json=OCTOBER)
    if url == MONTH_URL.format(nick="alice", year="2026", month="11"):
        return httpx.Response(200, json=NOVEMBER)
    return httpx.Response(404, json={"message": "not found"})


def test_sync_new_profile(data_dir, monkeypatch):
    _set_contact("player@example.org")
    _mock_http(monkeypatch, _chesscom_alice)

    result = runner.invoke(app, ["sync", "--profile", "chesscom:alice"])

    assert result.exit_code == 0, result.output

    # The profile was created on chess.com.
    rows = _profile_rows()
    assert [(source, username.lower()) for _, source, username in rows] == [
        ("chesscom", "alice")
    ]
    profile_id = rows[0][0]

    # The two rapid games were imported with their moves; the blitz one was not.
    assert _count("SELECT COUNT(*) FROM games WHERE profile_id = ?", profile_id) == 2
    move_fk, game_key = _moves_game_column()
    for source_game_id in ("1001", "901"):
        assert (
            _count(
                f"SELECT COUNT(*) FROM moves WHERE {move_fk} IN "
                f"(SELECT {game_key} FROM games WHERE source_game_id LIKE ?)",
                f"%{source_game_id}",
            )
            > 0
        )

    # The output names the profile and the count of new games.
    assert "alice" in result.output
    assert re.search(r"\b2\b", result.output), result.output


def test_unknown_account(data_dir, monkeypatch):
    _set_contact("player@example.org")
    requested = []

    def handler(request):
        requested.append(str(request.url).split("?")[0])
        return httpx.Response(404, json={"message": "not found"})

    _mock_http(monkeypatch, handler)

    # chess.com: the archive list answers 404.
    chesscom = runner.invoke(app, ["sync", "--profile", "chesscom:ghostplayer"])

    assert chesscom.exit_code == 1, chesscom.output
    assert ARCHIVES_URL.format(nick="ghostplayer") in requested
    assert "ghostplayer" in chesscom.output
    assert "chesscom" in chesscom.output.lower() or "chess.com" in chesscom.output.lower()
    assert _profile_rows() == []

    # Lichess: the user endpoint answers 404.
    lichess = runner.invoke(app, ["sync", "--profile", "lichess:ghostplayer"])

    assert lichess.exit_code == 1, lichess.output
    assert LICHESS_USER_URL.format(nick="ghostplayer") in requested
    assert "ghostplayer" in lichess.output
    assert "lichess" in lichess.output.lower()
    assert _profile_rows() == []


def test_contact_missing_message(data_dir, monkeypatch):
    _set_contact("")
    _mock_http(monkeypatch, _chesscom_alice)

    result = runner.invoke(app, ["sync", "--profile", "chesscom:alice"])

    assert result.exit_code == 1, result.output
    assert "import.contact" in result.output


@pytest.mark.parametrize("body", ["<html>maintenance</html>", "[]", '"maintenance"'])
def test_unreadable_answer_does_not_stop_other_profiles(data_dir, monkeypatch, body):
    from chess_coach import profiles

    _set_contact("player@example.org")
    broken = []

    def handler(request):
        if not broken:
            return _chesscom_alice(request)
        if request.url.host == "api.chess.com":
            # A maintenance page, or JSON of the wrong shape.
            return httpx.Response(200, text=body)
        return httpx.Response(200, text="", headers={"Content-Type": "application/x-ndjson"})

    _mock_http(monkeypatch, handler)
    assert runner.invoke(app, ["sync", "--profile", "chesscom:alice"]).exit_code == 0
    conn = db.connect()
    try:
        profiles.add_profile("lichess", "bob", conn)
    finally:
        conn.close()

    broken.append(True)
    result = runner.invoke(app, ["sync"])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "chesscom:alice: error" in result.output
    assert "lichess:bob: new 0" in result.output
