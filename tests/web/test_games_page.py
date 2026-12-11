"""Games list page (plan 017 M2, K1-K4)."""

import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (the milestone fixes the route `/games`,
# the query parameters as filters, `back` and `games.page_size`, not the markup):
# - filters are the query parameters `time_class`, `result`, `opening`,
#   `since`/date and `strength`; the page number is the query parameter `page`;
# - a pagination link is an <a> in <main> whose `href` (or `hx-get`) has
#   `page=2` in its query;
# - each game row links its opponent to `/games/<id>`, with the opponent's name
#   in the link text; with filters set the link has `?back=<encoded query>`;
# - an htmx request carries `HX-Request: true` and gets only the table
#   fragment: no <html> document and no <nav>;
# - the current profile is `profiles.current` = `<source>:<nick>`;
# - the count line "N of M games, K analysed" shows N, M and K as numbers in
#   that order, outside <nav>; its wording is not checked;
# - the link that clears the filters is an <a> in <main>, outside <nav>, whose
#   `href` is `/games` with no query.
# Games are inserted straight into the `games` table (as in tests/test_games.py),
# so nothing reaches the network; the app is created without entering the
# client as a context manager, so no startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
GAME_LINK = re.compile(r"^/games/(\d+)$")


# ------------------------------------------------------------------ helpers


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _settings(**values):
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    for key, value in values.items():
        settings.set(key.replace("__", "."), value)
    settings.save()


def _insert_game(conn, profile_id, source_id, *, played_at, time_class, result,
                 opening="Italian Game", opponent_rating=1500, analyzed=False):
    cursor = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
        " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
        " analyzed_at, analysis_engine_key)"
        " VALUES (?, ?, ?, 'white', ?, ?, '600+5', 1500, ?, ?, ?, '', ?, ?)",
        (profile_id, source_id, played_at, result, time_class, f"opp-{source_id}",
         opponent_rating, opening,
         "2026-12-01T00:00:00Z" if analyzed else None, "k" if analyzed else None),
    )
    return cursor.lastrowid


def _profile_with_games(specs):
    """A current profile `lichess:alice` with one game per spec; returns {key: id}."""
    _settings(profiles__current="lichess:alice")
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')"
        ).lastrowid
        ids = {}
        for key, spec in specs.items():
            ids[key] = _insert_game(conn, profile_id, key, **spec)
        conn.commit()
    finally:
        conn.close()
    return ids


THREE_GAMES = {
    "old": dict(played_at="2026-09-01T10:00:00Z", time_class="rapid", result="win",
                opening="Italian Game", opponent_rating=1300),
    "mid": dict(played_at="2026-11-01T10:00:00Z", time_class="blitz", result="loss",
                opening="Sicilian Defense", opponent_rating=1700),
    "new": dict(played_at="2026-12-01T10:00:00Z", time_class="blitz", result="draw",
                opening="Italian Game", opponent_rating=1550, analyzed=True),
}


class _Page(HTMLParser):
    """Links with their ancestors and text, and the text outside <nav>."""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.links = []  # {"href", "hx-get", "in_main", "in_nav", "text"}
        self.text = []  # text outside <nav>, <script> and <style>
        self._open_links = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "a":
            link = {
                "href": attrs.get("href", ""),
                "hx-get": attrs.get("hx-get", ""),
                "in_main": "main" in self.stack,
                "in_nav": "nav" in self.stack,
                "text": [],
            }
            self.links.append(link)
            self._open_links.append(link)
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS and self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        if tag == "a" and self._open_links:
            self._open_links.pop()
        if tag in self.stack:
            while self.stack:
                if self.stack.pop() == tag:
                    break

    def handle_data(self, data):
        for link in self._open_links:
            link["text"].append(data)
        if not any(t in self.stack for t in ("nav", "script", "style")):
            self.text.append(data)


def _parse(html):
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _game_links(html):
    """{game id: [(href, link text), ...]} for every link to `/games/<id>` outside <nav>."""
    found = {}
    for link in _parse(html).links:
        if link["in_nav"]:
            continue
        match = GAME_LINK.match(urlsplit(link["href"]).path)
        if match:
            text = " ".join("".join(link["text"]).split())
            found.setdefault(int(match.group(1)), []).append((link["href"], text))
    return found


def _main_links(html):
    return [link for link in _parse(html).links if link["in_main"] and not link["in_nav"]]


def _visible_text(html):
    return " ".join(" ".join(_parse(html).text).split())


def _count_line_shown(html, shown, total, analysed):
    pattern = rf"(?<!\d){shown}\D{{1,40}}?(?<!\d){total}(?!\d)\D{{1,40}}?(?<!\d){analysed}(?!\d)"
    return re.search(pattern, _visible_text(html)) is not None


# -------------------------------------------------------------------- tests


def test_list_renders(data_dir):
    ids = _profile_with_games(THREE_GAMES)
    client = _client(data_dir)

    page = client.get("/games")

    assert page.status_code == 200, page.status_code
    links = _game_links(page.text)
    assert set(links) == set(ids.values()), links
    for key, game_id in ids.items():
        assert any(f"opp-{key}" in text for _href, text in links[game_id]), links[game_id]
    # "3 of 3 games, 1 analysed"
    assert _count_line_shown(page.text, 3, 3, 1), _visible_text(page.text)

    filtered = client.get("/games", params={"time_class": "blitz", "opening": "Italian Game"})

    assert filtered.status_code == 200, filtered.status_code
    links = _game_links(filtered.text)
    assert set(links) == {ids["new"]}, links
    for href, _text in links[ids["new"]]:
        query = parse_qs(urlsplit(href).query)
        assert "back" in query, href
        back = parse_qs(query["back"][0])
        assert back.get("time_class") == ["blitz"], (href, back)
        assert back.get("opening") == ["Italian Game"], (href, back)


def test_filters_from_query(data_dir):
    games = dict(THREE_GAMES)
    games["rapidloss"] = dict(played_at="2026-10-01T10:00:00Z", time_class="rapid",
                              result="loss", opening="French Defense")
    ids = _profile_with_games(games)
    client = _client(data_dir)
    query = "/games?time_class=blitz&result=loss"

    page = client.get(query)

    assert page.status_code == 200, page.status_code
    assert "<html" in page.text.lower()
    assert set(_game_links(page.text)) == {ids["mid"]}

    fragment = client.get(query, headers={"HX-Request": "true"})

    assert fragment.status_code == 200, fragment.status_code
    assert "<html" not in fragment.text.lower(), fragment.text[:200]
    assert "<nav" not in fragment.text.lower(), fragment.text[:200]
    assert set(_game_links(fragment.text)) == {ids["mid"]}


def test_no_match(data_dir):
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)

    page = client.get("/games", params={"time_class": "rapid", "result": "draw"})

    assert page.status_code == 200, page.status_code
    assert _game_links(page.text) == {}
    clear = [
        link["href"] for link in _main_links(page.text)
        if urlsplit(link["href"]).path == "/games" and not urlsplit(link["href"]).query
    ]
    assert clear, [link["href"] for link in _main_links(page.text)]


def test_pagination(data_dir):
    ids = _profile_with_games(THREE_GAMES)
    _settings(profiles__current="lichess:alice", games__page_size=2)
    client = _client(data_dir)

    first = client.get("/games")

    assert first.status_code == 200, first.status_code
    assert set(_game_links(first.text)) == {ids["new"], ids["mid"]}
    next_urls = []
    for link in _main_links(first.text):
        for url in (link["href"], link["hx-get"]):
            if url and parse_qs(urlsplit(url).query).get("page") == ["2"]:
                next_urls.append(urljoin(BASE_URL + "/games", url))
    assert next_urls, [(link["href"], link["hx-get"]) for link in _main_links(first.text)]

    second = client.get(next_urls[0])

    assert second.status_code == 200, second.status_code
    assert set(_game_links(second.text)) == {ids["old"]}


def test_page_past_end_shows_last_page(data_dir):
    ids = _profile_with_games(THREE_GAMES)
    _settings(profiles__current="lichess:alice", games__page_size=2)
    client = _client(data_dir)

    for page in ("5", "99999999999999999999"):
        response = client.get(f"/games?page={page}")
        assert response.status_code == 200, (page, response.status_code)
        assert set(_game_links(response.text)) == {ids["old"]}, page


def test_history_restore_gets_full_page(data_dir):
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)

    fragment = client.get("/games?time_class=blitz", headers={"HX-Request": "true"})
    restored = client.get("/games?time_class=blitz",
                          headers={"HX-Request": "true", "HX-History-Restore-Request": "true"})

    assert "<nav" not in fragment.text
    assert "<html" in restored.text and "<nav" in restored.text
    assert "HX-Request" in fragment.headers["vary"]


def test_back_restores_chosen_filters(data_dir):
    # A history snapshot keeps markup, not the live radio state, so the filter
    # form opts out of it and Back renders the filters from the URL.
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)

    restored = client.get("/games?time_class=blitz",
                          headers={"HX-Request": "true", "HX-History-Restore-Request": "true"})

    form = restored.text.split('class="games__filters"', 1)[1].split(">", 1)[0]
    assert 'hx-history="false"' in form
    assert 'name="time_class" value="blitz" checked' in restored.text
