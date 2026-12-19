"""Plan 088 (AC-32): the Games list's own poll never wins over the player's newer request, in a real browser.

The pages are the app's own `/games` answers, rendered in this process from a temporary data folder with a sync of
the account running (so the list polls) and served at the running site's address, so htmx and the stylesheets come
from `coach serve`. A poll request is held unanswered; meanwhile the player turns the page, changes a filter or the
Update event refreshes the list. The newer request must win: the held poll's late answer changes nothing. And a poll
due while the player's request is in flight is not sent at all.
"""

from __future__ import annotations

import os
import time
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

BASE_URL = "http://127.0.0.1:8765"
WAIT_MS = 15000
POLL_SECONDS = 1
# A late poll answer that would replace the list if htmx still swapped it in.
STALE = '<div id="games-results" class="games__results" data-stale-poll></div>'
GAMES = (  # (source id, played at, time class): newest first on the list, one game per page
    ("new", "2026-12-01T10:00:00Z", "blitz"),
    ("mid", "2026-11-01T10:00:00Z", "blitz"),
    ("old", "2026-09-01T10:00:00Z", "rapid"),
)


def _seed(folder):
    """A current account with three games, one per page, polling every second while its sync runs."""
    settings = Settings.load()
    for key, value in (("app.first_run_done", True), ("app.auto_sync_on_start", False),
                       ("profiles.current", "lichess:alice"), ("games.page_size", 1),
                       ("ui.poll_seconds", POLL_SECONDS)):
        settings.set(key, value)
    settings.save()
    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        ids = {}
        for source_id, played_at, time_class in GAMES:
            ids[source_id] = conn.execute(
                "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
                " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn)"
                " VALUES (?, ?, ?, 'white', 'win', ?, '600+5', 1500, ?, 1500, 'Italian Game', '')",
                (profile_id, source_id, played_at, time_class, f"opp-{source_id}")).lastrowid
        conn.execute(
            "INSERT INTO jobs (kind, params_json, state, done, total, owner_pid, heartbeat_at, created_at, started_at)"
            " VALUES ('sync', ?, 'running', 0, 0, ?, datetime('now'), datetime('now'), datetime('now'))",
            (f'{{"profile_id": {profile_id}}}', os.getpid()))
        conn.commit()
    finally:
        conn.close()
    return ids


class _Games:
    """Serves `/games` from the in-process app; holds the list's own poll requests when told to."""

    def __init__(self, client, start_query):
        self.client = client
        self.start_query = start_query
        self.hold_polls = True
        self.hold_user = False
        self.held_polls = []
        self.held_user = []
        self.polls_sent = 0
        self.served = []

    def is_poll(self, request):
        # The poll element is `#games-poll`, so htmx names it in `HX-Trigger`; its `hx-vals` (poll, seen, ...)
        # join the list's own query, which must still be the page's.
        headers = request.headers
        query = [(key, value) for key, value in parse_qsl(urlsplit(request.url).query)
                 if key not in ("poll", "seen", "seen_count", "seen_pages")]
        return (headers.get("hx-request") == "true" and headers.get("hx-trigger") == "games-poll"
                and query == parse_qsl(self.start_query))

    def answer(self, route):
        request = route.request
        parts = urlsplit(request.url)
        headers = {name: value for name, value in request.headers.items()
                   if name.lower().startswith("hx-")}
        response = self.client.get(parts.path + (f"?{parts.query}" if parts.query else ""), headers=headers)
        kept = {name: value for name, value in response.headers.items()
                if name.lower() not in ("content-length", "content-encoding", "transfer-encoding")}
        route.fulfill(status=response.status_code, headers=kept, body=response.text)
        self.served.append((parts.query, request.headers.get("hx-trigger")))

    def __call__(self, route):
        request = route.request
        if self.is_poll(request):
            self.polls_sent += 1
            if self.hold_polls:
                self.held_polls.append(route)
                return
        elif request.headers.get("hx-request") == "true" and self.hold_user:
            self.held_user.append(route)
            return
        self.answer(route)

    def release_polls_stale(self):
        for route in self.held_polls:
            try:
                route.fulfill(status=200, content_type="text/html", body=STALE)
            except Exception:
                pass  # htmx already aborted it: the browser no longer waits for this answer
        self.held_polls = []


def _wait(page, condition, what):
    deadline = time.monotonic() + WAIT_MS / 1000
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        page.wait_for_timeout(100)


def _shown_games(page):
    return page.eval_on_selector_all(
        "#games-results a.games__opponent", "links => links.map(a => new URL(a.href).pathname)")


@pytest.fixture
def games_site(page, site, tmp_path, monkeypatch):
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    ids = _seed(folder)
    games = _Games(TestClient(create_app(folder), base_url=BASE_URL), "page=2")
    base = site.address.rstrip("/")
    page.route(f"{base}/games", games)
    page.route(f"{base}/games?*", games)
    page.goto(f"{base}/games?page=2")
    page.wait_for_selector("#games-results [data-games-poll]", state="attached", timeout=WAIT_MS)
    assert _shown_games(page) == [f"/games/{ids['mid']}"]
    return page, games, ids


@pytest.mark.parametrize("action", ["page link", "filter"])
def test_user_request_wins_over_poll_in_flight(games_site, action):
    page, games, ids = games_site
    _wait(page, lambda: games.held_polls, "a poll request")

    if action == "page link":
        page.locator("#games-results .games__pages a").last.click()  # the next page: the oldest game
    else:
        page.locator('input[name="time_class"][value="rapid"]').evaluate(
            "radio => { radio.checked = true; radio.dispatchEvent(new Event('change', {bubbles: true})); }")
    _wait(page, lambda: _shown_games(page) == [f"/games/{ids['old']}"], f"the list after the {action}")

    games.release_polls_stale()
    page.wait_for_timeout(POLL_SECONDS * 1000)

    assert page.locator("[data-stale-poll]").count() == 0
    assert _shown_games(page) == [f"/games/{ids['old']}"]


def test_update_refresh_wins_over_poll_in_flight(games_site):
    page, games, ids = games_site
    _wait(page, lambda: games.held_polls, "a poll request")

    page.evaluate("htmx.trigger(document.body, 'games-update')")
    _wait(page, lambda: ("page=2", "games-results") in games.served, "the Update refresh request")
    games.release_polls_stale()
    page.wait_for_timeout(POLL_SECONDS * 1000)

    assert page.locator("[data-stale-poll]").count() == 0
    assert _shown_games(page) == [f"/games/{ids['mid']}"]


def test_poll_waits_while_user_request_in_flight(games_site):
    page, games, ids = games_site
    games.hold_polls = False
    games.hold_user = True

    page.locator("#games-results .games__pages a").last.click()
    _wait(page, lambda: games.held_user, "the page request")
    sent = games.polls_sent
    page.wait_for_timeout(POLL_SECONDS * 3000)

    assert games.polls_sent == sent
    games.hold_user = False
    for route in games.held_user:
        games.answer(route)
    _wait(page, lambda: _shown_games(page) == [f"/games/{ids['old']}"], "the next page")
