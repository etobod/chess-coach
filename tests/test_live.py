"""Live check of both imports against the real chess.com and Lichess services.

Marked `live` and skipped unless CHESS_COACH_LIVE=1. The chess.com part needs a
real contact in CHESS_COACH_CONTACT (sent in the User-Agent); the value is only
set on the in-memory settings and never saved to a file.
"""

import os

import httpx
import pytest

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.sources import chesscom, http, lichess

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("CHESS_COACH_LIVE") != "1",
        reason="live check against the real services: set CHESS_COACH_LIVE=1",
    ),
]

ALL_TIME_CLASSES = ["bullet", "blitz", "rapid", "classical", "daily"]
CHESSCOM_ACCOUNT = "erik"
LICHESS_ACCOUNT = "thibault"
LICHESS_GAMES = 5


# API assumptions kept in one place, as in tests/test_chesscom.py and
# tests/test_lichess.py:
# - `http.PoliteClient(settings, conn, transport=...)`; the real sleep is kept,
#   so the configured gap and 429 waits apply;
# - chess.com `import_games(profile_row, conn, client, settings)` with the
#   `profiles` row as read from the connection; Lichess `import_games` with a
#   mapping holding `id`, `source` and `username`;
# - the result exposes `new` and `missing_fields` (field name -> count) as
#   attributes or mapping keys.
class _NewestMonthOnly(httpx.BaseTransport):
    """The real network, with the chess.com archive list cut to its last entry.

    chess.com lists only months that hold games, so the last entry is the
    newest non-empty month: the import fetches that month and nothing older.
    """

    def __init__(self):
        self._inner = httpx.HTTPTransport()

    def handle_request(self, request):
        response = self._inner.handle_request(request)
        if request.url.path.endswith("/games/archives") and response.status_code == 200:
            response.read()
            archives = response.json().get("archives", [])
            response.close()
            return httpx.Response(
                200, json={"archives": archives[-1:]}, request=request
            )
        return response

    def close(self):
        self._inner.close()


def _field(result, name):
    if isinstance(result, dict):
        return result[name]
    return getattr(result, name)


def _missing(result):
    """Mapped fields reported missing, without zero counts."""
    return {name: count for name, count in dict(_field(result, "missing_fields")).items() if count}


def _insert_profile(conn, source, username):
    cursor = conn.execute(
        "INSERT INTO profiles (source, username) VALUES (?, ?)", (source, username)
    )
    conn.commit()
    return cursor.lastrowid


def _stored_games(conn, profile_id):
    return conn.execute(
        "SELECT COUNT(*) FROM games WHERE profile_id = ?", (profile_id,)
    ).fetchone()[0]


def _stored_non_daily_games(conn, profile_id):
    return conn.execute(
        "SELECT COUNT(*) FROM games WHERE profile_id = ? AND time_class != 'daily'",
        (profile_id,),
    ).fetchone()[0]


def test_live_sources(data_dir):
    contact = os.environ.get("CHESS_COACH_CONTACT", "").strip()
    settings = Settings.load()
    settings.set("import.time_classes", list(ALL_TIME_CLASSES))
    if contact:
        settings.set("import.contact", contact)

    conn = db.connect()
    try:
        # Lichess: the newest games of a public account (runs without a contact).
        settings.set("import.max_games", LICHESS_GAMES)
        lichess_id = _insert_profile(conn, "lichess", LICHESS_ACCOUNT)
        lichess_profile = {"id": lichess_id, "source": "lichess", "username": LICHESS_ACCOUNT}
        client = http.PoliteClient(settings, conn, transport=httpx.HTTPTransport())
        lichess_result = lichess.import_games(lichess_profile, conn, client, settings)

        assert _stored_games(conn, lichess_id) >= 1
        assert _field(lichess_result, "new") >= 1
        assert _field(lichess_result, "failed") == 0
        # Lichess sometimes serves a non-daily game without move times (e.g. the
        # classical game x400tz6N), so `clk` may be missing occasionally: at most
        # for half of the stored non-daily games. Daily games are never counted.
        lichess_missing = _missing(lichess_result)
        assert {name: count for name, count in lichess_missing.items() if name != "clk"} == {}
        assert lichess_missing.get("clk", 0) * 2 <= _stored_non_daily_games(conn, lichess_id)

        if not contact:
            pytest.skip(
                "CHESS_COACH_CONTACT is not set: the chess.com part was not run "
                "(no request goes out without a real contact)"
            )

        # chess.com: the newest non-empty month of a public account, all of it.
        settings.set("import.max_games", 0)
        chesscom_id = _insert_profile(conn, "chesscom", CHESSCOM_ACCOUNT)
        chesscom_profile = conn.execute(
            "SELECT * FROM profiles WHERE id = ?", (chesscom_id,)
        ).fetchone()
        client = http.PoliteClient(settings, conn, transport=_NewestMonthOnly())
        chesscom_result = chesscom.import_games(chesscom_profile, conn, client, settings)

        assert _stored_games(conn, chesscom_id) >= 1
        assert _field(chesscom_result, "new") >= 1
        assert _field(chesscom_result, "failed") == 0
        assert _missing(chesscom_result) == {}
    finally:
        conn.close()
