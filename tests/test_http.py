import threading
import time

import httpx
import pytest

import chess_coach
from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.sources import http

URL = "https://api.chess.com/pub/player/someone/games/2026/11"


# API assumptions kept in one place (the milestone does not fix them):
# - `PoliteClient(settings, conn, transport=..., sleep=...)` takes the loaded
#   settings, an open database connection (for `http_cache`), an httpx
#   transport and the injectable sleep function;
# - `get(url)` returns the `httpx.Response` of a successful request;
# - `get(url, conditional=True)` returns `http.NOT_MODIFIED` on a `304`.
def _client(handler, sleep, conn=None):
    settings = Settings.load()
    return http.PoliteClient(
        settings,
        conn,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
    )


def _body(result):
    return result.text


def _is_not_modified(result):
    return result is http.NOT_MODIFIED


def _settings_value(key):
    return Settings.load().as_dict()[key]


def test_requests_are_sequential(data_dir):
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    served = []

    def handler(request):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        # Real wait inside the transport, so overlapping calls would be seen.
        time.sleep(0.2)
        with lock:
            in_flight -= 1
            served.append(str(request.url))
        return httpx.Response(200, text="ok")

    client = _client(handler, sleep=lambda seconds: None)
    barrier = threading.Barrier(2)
    results = {}
    errors = []

    def worker(name):
        try:
            barrier.wait()
            results[name] = _body(client.get(f"{URL}?t={name}"))
        except Exception as exc:  # reported through the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert results == {"a": "ok", "b": "ok"}
    assert len(served) == 2
    assert max_in_flight == 1


def test_429_retry_and_give_up(data_dir):
    # One 429 with Retry-After: 5, then a 200.
    sleeps = []
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "5"}),
            httpx.Response(200, text="games-body"),
        ]
    )
    calls = []

    def handler(request):
        calls.append(request)
        return next(responses)

    client = _client(handler, sleep=sleeps.append)

    result = client.get(URL)

    assert _body(result) == "games-body"
    assert len(calls) == 2
    assert sleeps.count(5) == 1

    # Four 429s in a row: three retries, then RateLimited.
    max_retries = _settings_value("import.max_retries")
    assert max_retries == 3
    give_up_calls = []

    def always_429(request):
        give_up_calls.append(request)
        return httpx.Response(429)

    give_up_client = _client(always_429, sleep=lambda seconds: None)

    with pytest.raises(http.RateLimited):
        give_up_client.get(URL)
    assert len(give_up_calls) == 4


def test_conditional_get(data_dir):
    conn = db.connect()
    try:
        seen = []

        def handler(request):
            seen.append(request.headers)
            if request.headers.get("If-None-Match") == '"etag-1"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                text="archive",
                headers={
                    "ETag": '"etag-1"',
                    "Last-Modified": "Mon, 30 Nov 2026 10:00:00 GMT",
                },
            )

        client = _client(handler, sleep=lambda seconds: None, conn=conn)

        # Without `remember`: no validator is sent on the next conditional GET.
        first = client.get(URL, conditional=True)
        assert _body(first) == "archive"
        second = client.get(URL, conditional=True)
        assert _body(second) == "archive"
        assert "If-None-Match" not in seen[1]
        assert "If-Modified-Since" not in seen[1]

        # After `remember`: the stored ETag is sent and a 304 is "not modified".
        client.remember(URL, second)
        third = client.get(URL, conditional=True)
        assert seen[2]["If-None-Match"] == '"etag-1"'
        assert _is_not_modified(third)
    finally:
        conn.close()


def test_user_agent_from_settings(data_dir):
    seen = []

    def handler(request):
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, text="ok")

    settings = Settings.load()
    settings.set("import.contact", "player@example.org")
    settings.save()
    _client(handler, sleep=lambda seconds: None).get(URL)

    settings.set("import.contact", "")
    settings.save()
    _client(handler, sleep=lambda seconds: None).get(URL)

    assert len(seen) == 2
    with_contact, without_contact = seen
    assert with_contact.startswith(f"chess-coach/{chess_coach.__version__} ")
    assert "contact: player@example.org" in with_contact
    assert without_contact.startswith(f"chess-coach/{chess_coach.__version__} ")
    assert "contact:" not in without_contact
    assert "player@example.org" not in without_contact


def test_user_agent_with_non_ascii_contact(data_dir):
    seen = []

    def handler(request):
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, text="ok")

    settings = Settings.load()
    settings.set("import.contact", "Łukasz <l@x.pl>\n")
    settings.save()

    try:
        body = _body(_client(handler, sleep=lambda seconds: None).get(URL))
    except UnicodeError as exc:  # the header could not be encoded
        body = f"error: {exc}"
    assert body == "ok"
    assert len(seen) == 1
    assert "contact: %C5%81ukasz <l@x.pl>)" in seen[0]
