"""Plan 099: the Games list and the job line follow running jobs without redrawing what did not change, in a real
browser.

The pages are the app's own answers, rendered in this process from a temporary data folder with an analysis
running (so the list and the job line poll) and served at the running site's address, so htmx and the stylesheets
come from `coach serve`. Rows and the spinner are kept as DOM node references in the page; a node that a swap
replaced is no longer the one found by its id.
"""

from __future__ import annotations

import os
import re
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from chess_coach import db, i18n
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

BASE_URL = "http://127.0.0.1:8765"
WAIT_MS = 15000
POLL_SECONDS = 1
GAMES_POLL = "games-poll"  # the id of the Games list's poll element, sent by htmx as `HX-Trigger`
GAMES = (  # (source id, played at, analysed): newest first on the list
    ("new", "2026-12-01T10:00:00Z", True),
    ("mid", "2026-11-01T10:00:00Z", False),
    ("old", "2026-09-01T10:00:00Z", False),
)


def _seed(language, page_size, done, total):
    """A current account with three games and a running analysis of `done` of `total`; returns {key: id}."""
    settings = Settings.load()
    for key, value in (("app.first_run_done", True), ("app.auto_sync_on_start", False),
                       ("profiles.current", "lichess:alice"), ("games.page_size", page_size),
                       ("ui.poll_seconds", POLL_SECONDS), ("jobs.poll_seconds", POLL_SECONDS),
                       ("ui.language", language)):
        settings.set(key, value)
    settings.save()
    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        ids = {}
        for source_id, played_at, analysed in GAMES:
            ids[source_id] = conn.execute(
                "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
                " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
                " analyzed_at, analysis_engine_key)"
                " VALUES (?, ?, ?, 'white', 'win', 'blitz', '600+5', 1500, ?, 1500, 'Italian Game', '', ?, ?)",
                (profile_id, source_id, played_at, f"opp-{source_id}",
                 "2026-12-01T11:00:00Z" if analysed else None, "k" if analysed else None)).lastrowid
        ids["job"] = conn.execute(
            "INSERT INTO jobs (kind, params_json, state, done, total, owner_pid, heartbeat_at, created_at, started_at)"
            " VALUES ('analyze', ?, 'running', ?, ?, ?, datetime('now'), datetime('now'), datetime('now'))",
            (f'{{"profile_id": {profile_id}}}', done, total, os.getpid())).lastrowid
        conn.commit()
    finally:
        conn.close()
    return ids


def _write(sql, *params):
    conn = db.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


class _App:
    """Serves the routed requests from the in-process app; holds the ones `hold` picks."""

    def __init__(self, client):
        self.client = client
        self.hold = lambda request: False
        self.held = []
        self.served = []  # (path, HX-Trigger, status)

    def answer(self, route):
        request = route.request
        parts = urlsplit(request.url)
        headers = {name: value for name, value in request.headers.items() if name.lower().startswith("hx-")}
        response = self.client.get(parts.path + (f"?{parts.query}" if parts.query else ""), headers=headers)
        kept = {name: value for name, value in response.headers.items()
                if name.lower() not in ("content-length", "content-encoding", "transfer-encoding")}
        route.fulfill(status=response.status_code, headers=kept, body=response.content)
        self.served.append((parts.path, request.headers.get("hx-trigger"), response.status_code))

    def __call__(self, route):
        if self.hold(route.request):
            self.held.append(route)
            return
        self.answer(route)

    def count(self, path, trigger=None):
        return len([s for s in self.served if s[0] == path and (trigger is None or s[1] == trigger)])


def _wait(page, condition, what):
    deadline = time.monotonic() + WAIT_MS / 1000
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        page.wait_for_timeout(100)


def _open(page, site, tmp_path, monkeypatch, language="en", page_size=50, done=0, total=0):
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    ids = _seed(language, page_size, done, total)
    app = _App(TestClient(create_app(folder), base_url=BASE_URL))
    base = site.address.rstrip("/")
    for pattern in ("/games", "/games?*", "/jobs/line", "/jobs/line?*"):
        page.route(f"{base}{pattern}", app)
    page.emulate_media(reduced_motion="reduce")
    page.goto(f"{base}/games")
    page.wait_for_selector("[data-games-poll]", state="attached", timeout=WAIT_MS)
    return app, ids


KEEP_ROWS = """() => {
    window.__rows = {};
    for (const row of document.querySelectorAll('#games-tbody tr[id^="game-row-"]')) window.__rows[row.id] = row;
    window.__results = document.getElementById('games-results');
    window.__tbody = document.getElementById('games-tbody');
}"""
SAME_ROWS = """() => Object.entries(window.__rows)
    .filter(([id, row]) => document.getElementById(id) === row).map(([id]) => id)"""


def test_poll_ticks_keep_every_row_node(page, site, tmp_path, monkeypatch):
    """Plan 099 AC-01: poll ticks with nothing new replace no row; a finished analysis replaces only that game's
    row and changes the count line, while the other rows, the table body and the results stay the same nodes."""
    app, ids = _open(page, site, tmp_path, monkeypatch)
    rows = {f"game-row-{ids[key]}" for key in ("new", "mid", "old")}
    page.evaluate(KEEP_ROWS)
    assert set(page.evaluate("() => Object.keys(window.__rows)")) == rows

    start = app.count("/games", GAMES_POLL)
    _wait(page, lambda: app.count("/games", GAMES_POLL) >= start + 2, "two poll ticks")
    assert set(page.evaluate(SAME_ROWS)) == rows
    count_before = " ".join(page.text_content("#games-count").split())

    _write("UPDATE games SET analyzed_at = '2026-12-10T11:00:00Z', analysis_engine_key = 'k' WHERE id = ?",
           ids["mid"])
    analysed = i18n.translator("en")("games.status.analysed")
    status = f"#game-row-{ids['mid']} .games__c--status"
    _wait(page, lambda: analysed in (page.text_content(status) or ""), "the analysed row")

    assert set(page.evaluate(SAME_ROWS)) == rows - {f"game-row-{ids['mid']}"}
    assert page.evaluate("() => document.getElementById('games-results') === window.__results")
    assert page.evaluate("() => document.getElementById('games-tbody') === window.__tbody")
    count_after = " ".join(page.text_content("#games-count").split())
    assert count_after != count_before
    assert re.search(r"(?<!\d)3\D+3\D+2(?!\d)", count_after), count_after


def test_jobline_spinner_stays_while_progress_follows(page, site, tmp_path, monkeypatch):
    """Plan 099 AC-02: while the same analysis runs, the job line's spinner stays the same node, and its text
    ("3 z 4") and bar follow the job's progress."""
    app, ids = _open(page, site, tmp_path, monkeypatch, language="pl", done=2, total=4)
    page.wait_for_selector("#jobline .spinner", state="attached", timeout=WAIT_MS)
    page.evaluate("() => { window.__spinner = document.querySelector('#jobline .spinner'); }")
    assert re.search(r"(?<!\d)2 z 4(?!\d)", page.text_content("#jobline-text"))

    _write("UPDATE jobs SET done = 3 WHERE id = ?", ids["job"])
    _wait(page, lambda: re.search(r"(?<!\d)3 z 4(?!\d)", page.text_content("#jobline-text") or ""),
          "the job line text 3 z 4")
    start = app.count("/jobs/line")
    _wait(page, lambda: app.count("/jobs/line") >= start + 1, "one more job line tick")

    assert page.evaluate("() => document.querySelector('#jobline .spinner') === window.__spinner")
    assert page.get_attribute("#jobline-bar", "value") == "3"
    assert page.get_attribute("#jobline-bar", "max") == "4"


def _opacity(page):
    return float(page.evaluate("() => getComputedStyle(document.getElementById('games-results')).opacity"))


def test_poll_in_flight_does_not_dim_the_list(page, site, tmp_path, monkeypatch):
    """Plan 099 AC-07: a poll in flight leaves the results at full opacity; the player's page request dims them."""
    app, ids = _open(page, site, tmp_path, monkeypatch, page_size=1)
    app.hold = lambda request: request.headers.get("hx-trigger") == GAMES_POLL
    _wait(page, lambda: app.held, "a poll request")
    page.wait_for_timeout(200)
    assert page.locator("#games-results .htmx-request[data-games-poll]").count() == 1
    assert _opacity(page) == 1.0

    app.hold = lambda request: (urlsplit(request.url).path == "/games"
                                and request.headers.get("hx-request") == "true")
    page.locator("#games-results .games__pages a").last.click()
    _wait(page, lambda: len(app.held) >= 2, "the page request")
    page.wait_for_timeout(200)
    assert _opacity(page) < 1.0

    app.hold = lambda request: False
    for route in app.held:
        try:
            app.answer(route)
        except Exception:
            pass  # htmx already dropped that poll: the browser no longer waits for it
    app.held = []


def test_browser_session_writes_no_update_state(page, site):
    """Plan 099 AC-13: the browser layer's seeded folder has the update check off, and pages opened on it leave
    no `update.json` behind."""
    import json

    settings = json.loads((site.folder / "settings.json").read_text(encoding="utf-8"))
    assert settings["app.check_updates"] is False
    page.goto(site.address)
    page.goto(site.address.rstrip("/") + "/settings")
    page.wait_for_load_state("networkidle")
    assert not (site.folder / "update.json").exists()


@pytest.fixture(autouse=True)
def _no_routes_left(page):
    yield
    page.unroute_all(behavior="ignoreErrors")
