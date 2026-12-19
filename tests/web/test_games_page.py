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


# ---------------------------------------------------------- plan 088: the Update button and the live list
#
# API assumptions kept in one place (plan 088 M1-M2 fix the route `POST /games/update`, its `query` field,
# the `HX-Trigger: games-update` answer, `ui.poll_seconds` and `jobs.profile_busy`, not the rest of the markup):
# - the Update button is the one submit <button> of the form whose `hx-post` or `action` is `/games/update`;
#   "disabled" is its `disabled` attribute; the form carries the CSRF token as `csrf_token`;
# - the results root is the element with id `games-results`; its own refresh address is its `hx-get`, fired by
#   `games-update from:body`; the poll is a hidden child `[data-games-poll]` whose `hx-trigger` is
#   `every <n>s`, present only while the list polls (round 2 of the QA step split the poll from the root);
#   since plan 099 it is `id="games-poll"`, its `hx-vals` send `poll`, `seen`, `seen_count` and `seen_pages`, and
#   its answer is `204`, the out-of-band changes of `_games_poll.html`, or the whole results;
# - htmx `hx-sync` is inherited: an element's sync is its own `hx-sync` or the nearest ancestor's;
# - "an engine" is `engine_setup.find_engine(settings)` returning a path (replaced in the tests);
# - jobs are rows of the `jobs` table (as in tests/web/test_jobs_page.py).

import json  # noqa: E402
import os  # noqa: E402

import pytest  # noqa: E402

from chess_coach import i18n, jobs  # noqa: E402
from chess_coach.engine import setup as engine_setup  # noqa: E402

POLL = re.compile(r"\bevery\s+(\d+(?:\.\d+)?)s\b")
UPDATE_URL = "/games/update"


class _Tree(HTMLParser):
    """Every element with its attributes, parent and text."""

    def __init__(self):
        super().__init__()
        self.elements = []
        self._stack = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        parent = self._stack[-1] if self._stack else None
        self.elements.append({"tag": tag, "attrs": attrs, "parent": parent, "text": []})
        if tag not in VOID_TAGS:
            self._stack.append(len(self.elements) - 1)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS and self._stack:
            self._stack.pop()

    def handle_data(self, data):
        for index in self._stack:
            self.elements[index]["text"].append(data)

    def handle_endtag(self, tag):
        for depth in range(len(self._stack) - 1, -1, -1):
            if self.elements[self._stack[depth]]["tag"] == tag:
                del self._stack[depth:]
                return


def _tree(html):
    parser = _Tree()
    parser.feed(html)
    parser.close()
    return parser.elements


def _inside(elements, index, ancestor):
    parent = elements[index]["parent"]
    while parent is not None:
        if parent == ancestor:
            return True
        parent = elements[parent]["parent"]
    return False


def _text_of(element):
    return " ".join("".join(element["text"]).split())


def _update_forms(html):
    elements = _tree(html)
    return elements, [i for i, el in enumerate(elements) if el["tag"] == "form"
                      and UPDATE_URL in (el["attrs"].get("hx-post"), el["attrs"].get("action"))]


def _update_button(html):
    elements, forms = _update_forms(html)
    assert len(forms) == 1, forms
    buttons = [el for i, el in enumerate(elements) if el["tag"] == "button" and _inside(elements, i, forms[0])
               and el["attrs"].get("type", "submit") == "submit"]
    assert len(buttons) == 1, buttons
    return buttons[0]


def _form_fields(html):
    elements, forms = _update_forms(html)
    return {el["attrs"]["name"]: el["attrs"].get("value", "") for i, el in enumerate(elements)
            if el["tag"] == "input" and el["attrs"].get("name") and _inside(elements, i, forms[0])}


def _results_root(html):
    roots = [el for el in _tree(html) if el["attrs"].get("id") == "games-results"]
    assert len(roots) == 1, len(roots)
    return roots[0]["attrs"]


def _polls(html):
    """The poll periods of every element inside the results root (the root itself included)."""
    elements = _tree(html)
    roots = [i for i, el in enumerate(elements) if el["attrs"].get("id") == "games-results"]
    assert len(roots) == 1, len(roots)
    found = []
    for i, el in enumerate(elements):
        if i == roots[0] or _inside(elements, i, roots[0]):
            found += [float(s) for s in POLL.findall(el["attrs"].get("hx-trigger", ""))]
    return found


def _sync_of(elements, index):
    """The `hx-sync` that applies to an element: its own or the nearest ancestor's (htmx inheritance)."""
    while index is not None:
        value = elements[index]["attrs"].get("hx-sync")
        if value is not None:
            return value
        index = elements[index]["parent"]
    return None


def _jobs():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT kind, params_json, state FROM jobs ORDER BY id").fetchall()
    finally:
        conn.close()
    return [(kind, json.loads(params or "{}"), state) for kind, params, state in rows]


def _insert_job(kind, params, state):
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO jobs (kind, params_json, state, done, total, owner_pid, heartbeat_at, created_at, started_at)"
            " VALUES (?, ?, ?, 0, 0, ?, datetime('now'), datetime('now'), datetime('now'))",
            (kind, json.dumps(params), state, os.getpid() if state == "running" else None))
        conn.commit()
    finally:
        conn.close()


def _status_of(html, game_id):
    """The text of the status cell in the row that links to the game."""
    elements = _tree(html)
    for row_index, row in enumerate(elements):
        if row["tag"] != "tr":
            continue
        inner = [el for i, el in enumerate(elements) if _inside(elements, i, row_index)]
        if any(el["tag"] == "a" and urlsplit(el["attrs"].get("href", "")).path == f"/games/{game_id}"
               for el in inner):
            cells = [el for el in inner if el["tag"] == "td" and "games__c--status" in el["attrs"].get("class", "")]
            assert len(cells) == 1, cells
            return _text_of(cells[0])
    raise AssertionError(f"no row for game {game_id}")


def _set_job_states(state):
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = ?, finished_at = datetime('now')", (state,))
        conn.commit()
    finally:
        conn.close()


def _profile_id():
    conn = db.connect()
    try:
        return conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def engine(monkeypatch, tmp_path):
    path = tmp_path / "stockfish.exe"
    path.write_bytes(b"")
    monkeypatch.setattr(engine_setup, "find_engine", lambda settings: path)
    return path


@pytest.fixture
def no_engine(monkeypatch):
    monkeypatch.setattr(engine_setup, "find_engine", lambda settings: None)


def _click(client, page_html, htmx=True, query=None):
    fields = _form_fields(page_html)
    token = fields["csrf_token"]
    if query is not None:
        fields["query"] = query
    headers = {"X-CSRF-Token": token}
    if htmx:
        headers["HX-Request"] = "true"
    return client.post(UPDATE_URL, data=fields, headers=headers, follow_redirects=False)


def test_update_button_replaces_sync_now(data_dir, engine):
    """AC-19, AC-24: one button "Update" / "Aktualizuj" with the sync icon, no "Sync now"."""
    _profile_with_games(THREE_GAMES)
    for language, label in (("en", "Update"), ("pl", "Aktualizuj")):
        _settings(profiles__current="lichess:alice", ui__language=language)
        html = _client(data_dir).get("/games").text
        button = _update_button(html)
        assert _text_of(button) == label
        assert "disabled" not in button["attrs"]
        elements = _tree(html)
        assert any(el["tag"] == "svg" for i, el in enumerate(elements)
                   if _inside(elements, i, elements.index(button)))
        assert "/jobs/sync" not in html
        # Plan 093 removed the `jobs.sync_now` key, so its old labels are named here: a lookup of the
        # missing key would answer the key itself and prove nothing.
        assert "jobs.sync_now" not in i18n.catalogue(language)
        old_label = {"en": "Sync now", "pl": "Synchronizuj teraz"}[language]
        assert old_label not in _visible_text(html)


def test_update_queues_sync_and_analyze(data_dir, engine):
    """AC-19: a click queues a sync and an analysis of the current account and answers on the Games page."""
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)
    page = client.get("/games").text

    answer = _click(client, page)

    assert answer.status_code == 200, answer.status_code
    assert "<html" not in answer.text.lower()
    assert answer.headers.get("HX-Trigger") == "games-update"
    assert "/jobs" not in answer.headers.get("location", "")
    profile_id = _profile_id()
    assert sorted((kind, params["profile_id"], state) for kind, params, state in _jobs()) == [
        ("analyze", profile_id, "queued"), ("sync", profile_id, "queued")]
    # The answer's button is disabled while the jobs wait.
    assert "disabled" in _update_button(answer.text)["attrs"]


def test_update_plain_post_keeps_filters(data_dir, engine):
    """AC-19: without htmx the click comes back to the Games page with its filters and page."""
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)
    page = client.get("/games?time_class=blitz&page=1").text
    assert _form_fields(page)["query"] == "?time_class=blitz&page=1"

    kept = _click(client, page, htmx=False)
    _set_job_states("done")
    foreign = _click(client, page, htmx=False, query="//evil.example/x")

    assert kept.status_code == 303, kept.status_code
    assert kept.headers["location"] == "/games?time_class=blitz&page=1"
    assert foreign.status_code == 303, foreign.status_code
    assert foreign.headers["location"] == "/games"


def test_update_refused_without_token_or_account(data_dir, engine):
    """A POST without the CSRF token queues nothing; with no current account the route answers 400."""
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)
    page = client.get("/games").text

    refused = client.post(UPDATE_URL, data={"query": ""}, headers={"HX-Request": "true"}, follow_redirects=False)

    assert refused.status_code == 403, refused.status_code
    assert _jobs() == []
    conn = db.connect()
    try:
        conn.execute("DELETE FROM games")
        conn.execute("DELETE FROM profiles")
        conn.commit()
    finally:
        conn.close()
    no_account = _click(client, page)
    assert no_account.status_code == 400, no_account.status_code
    assert _jobs() == []


def test_update_no_duplicate_jobs(data_dir, engine):
    """AC-12, AC-20: with an analysis of the account running, a click queues the sync and one analysis to
    follow it (the running one cannot see the games the sync brings); a second click doubles neither."""
    _profile_with_games(THREE_GAMES)
    profile_id = _profile_id()
    client = _client(data_dir)
    page = client.get("/games").text
    # An analysis with other params (as `coach analyze --last 5` queues) is running.
    _insert_job("analyze", {"profile_id": profile_id, "last": 5}, "running")

    _click(client, page)
    _click(client, page)

    plain = {"profile_id": profile_id}
    assert _jobs() == [("analyze", {"profile_id": profile_id, "last": 5}, "running"),
                       ("sync", plain, "queued"), ("analyze", plain, "queued")]


def test_update_keeps_one_queued_analysis(data_dir, engine):
    """AC-12, AC-20: an analysis queued before the click's sync, with other params, chose its games before the
    sync ran, so it is not the follow-up: the click queues the sync and one plain analysis after it; a second
    click doubles neither."""
    _profile_with_games(THREE_GAMES)
    profile_id = _profile_id()
    client = _client(data_dir)
    page = client.get("/games").text
    _insert_job("analyze", {"profile_id": profile_id, "last": 5}, "queued")

    _click(client, page)
    _click(client, page)

    plain = {"profile_id": profile_id}
    assert _jobs() == [("analyze", {"profile_id": profile_id, "last": 5}, "queued"),
                       ("sync", plain, "queued"), ("analyze", plain, "queued")]


def _clear_jobs():
    conn = db.connect()
    try:
        conn.execute("DELETE FROM jobs")
        conn.commit()
    finally:
        conn.close()


def test_update_follows_newest_sync(data_dir, engine):
    """AC-12, AC-20: the follow-up is a plain analysis queued after the newest queued or running sync; with one
    there the click queues nothing, otherwise it queues that analysis alone, never a second sync."""
    _profile_with_games(THREE_GAMES)
    profile_id = _profile_id()
    plain = {"profile_id": profile_id}
    client = _client(data_dir)
    page = client.get("/games").text
    cases = [
        # (jobs before the click, the jobs the click adds)
        ([("sync", plain, "queued"), ("analyze", plain, "queued")], []),
        ([("sync", plain, "running"), ("analyze", plain, "queued")], []),
        ([("sync", plain, "running")], [("analyze", plain, "queued")]),
        ([("sync", plain, "queued")], [("analyze", plain, "queued")]),
        # A plain analysis older than the sync does not see its games.
        ([("analyze", plain, "queued"), ("sync", plain, "queued")], [("analyze", plain, "queued")]),
        # Only the newest sync counts.
        ([("sync", plain, "running"), ("analyze", plain, "queued"), ("sync", plain, "queued")],
         [("analyze", plain, "queued")]),
        # An analysis after the sync but with other params is not the plain follow-up.
        ([("sync", plain, "queued"), ("analyze", {**plain, "last": 5}, "queued")], [("analyze", plain, "queued")]),
    ]
    for before, added in cases:
        _clear_jobs()
        for kind, params, state in before:
            _insert_job(kind, params, state)

        _click(client, page)
        _click(client, page)

        assert _jobs() == before + added, before


def test_update_no_engine_syncs_only(data_dir, no_engine):
    """AC-25: with no engine the click queues the sync only and the page says why, with a link to Settings."""
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)
    page = client.get("/games").text

    answer = _click(client, page)

    assert [kind for kind, _params, _state in _jobs()] == ["sync"]
    for html in (page, answer.text, client.get("/games").text):
        elements = _tree(html)
        boxes = [i for i, el in enumerate(elements) if el["attrs"].get("id") == "games-update"]
        assert boxes, html[:200]
        links = [el["attrs"].get("href", "") for i, el in enumerate(elements)
                 if el["tag"] == "a" and _inside(elements, i, boxes[0])]
        assert any(urlsplit(href).path == "/settings" for href in links), links
        assert _text_of(elements[boxes[0]]) != _text_of(_update_button(html))


def test_update_engine_note_absent_with_engine(data_dir, engine):
    """AC-25: with an engine the Update box has no Settings link."""
    _profile_with_games(THREE_GAMES)
    html = _client(data_dir).get("/games").text
    elements = _tree(html)
    box = [i for i, el in enumerate(elements) if el["attrs"].get("id") == "games-update"][0]
    assert [el for i, el in enumerate(elements) if el["tag"] == "a" and _inside(elements, i, box)] == []


JOBS_UPDATE_URL = "/jobs/update"


def _jobs_update_forms(html):
    elements = _tree(html)
    forms = [i for i, el in enumerate(elements) if el["tag"] == "form"
             and urlsplit(el["attrs"].get("action") or el["attrs"].get("hx-post") or "").path == JOBS_UPDATE_URL]
    return elements, forms


def test_jobs_page_one_update_button(data_dir, engine):
    """Plan 093 AC-01 (rewrites plan 083's AC-21 test, as plan 093's Risks say): the Jobs page has one
    "Update" / "Aktualizuj" button and no sync or analyze form; a click queues what Update on Games queues
    and answers with the Jobs page; without the CSRF token it is refused."""
    _profile_with_games(THREE_GAMES)
    profile_id = _profile_id()
    for language, label in (("en", "Update"), ("pl", "Aktualizuj")):
        _settings(profiles__current="lichess:alice", ui__language=language)
        html = _client(data_dir).get("/jobs").text
        elements, forms = _jobs_update_forms(html)
        assert len(forms) == 1, forms
        buttons = [el for i, el in enumerate(elements) if el["tag"] == "button" and _inside(elements, i, forms[0])
                   and el["attrs"].get("type", "submit") == "submit"]
        assert [_text_of(button) for button in buttons] == [label]
        actions = {urlsplit(el["attrs"].get("action") or el["attrs"].get("hx-post") or "").path
                   for el in elements if el["tag"] == "form"}
        assert "/jobs/sync" not in actions and "/jobs/analyze" not in actions

    _settings(profiles__current="lichess:alice", ui__language="en")
    client = _client(data_dir)
    html = client.get("/jobs").text
    elements, forms = _jobs_update_forms(html)
    token = [el["attrs"]["value"] for i, el in enumerate(elements)
             if el["attrs"].get("name") == "csrf_token" and _inside(elements, i, forms[0])][0]

    refused = client.post(JOBS_UPDATE_URL, data={}, follow_redirects=False)
    assert refused.status_code == 403, refused.status_code
    assert _jobs() == []

    answer = client.post(JOBS_UPDATE_URL, data={"csrf_token": token}, headers={"X-CSRF-Token": token},
                         follow_redirects=False)
    assert answer.status_code == 303, answer.status_code
    assert urlsplit(answer.headers["location"]).path == "/jobs"
    from_jobs = _jobs()
    plain = {"profile_id": profile_id}
    assert from_jobs == [("sync", plain, "queued"), ("analyze", plain, "queued")]

    # The same click on Games, from no jobs, queues the same jobs.
    _clear_jobs()
    _click(client, client.get("/games").text)
    assert _jobs() == from_jobs

    # A second click on Jobs while they wait queues nothing more, as on Games.
    client.post(JOBS_UPDATE_URL, data={"csrf_token": token}, headers={"X-CSRF-Token": token},
                follow_redirects=False)
    assert _jobs() == from_jobs


def test_jobs_old_routes_gone(data_dir, engine):
    """Plan 093 AC-01: the old sync and analyze routes of the Jobs page queue nothing."""
    _profile_with_games(THREE_GAMES)
    client = _client(data_dir)
    html = client.get("/jobs").text
    elements = _tree(html)
    token = [el["attrs"]["value"] for el in elements if el["attrs"].get("name") == "csrf_token"][0]
    for url in ("/jobs/sync", "/jobs/analyze"):
        answer = client.post(url, data={"csrf_token": token}, headers={"X-CSRF-Token": token},
                             follow_redirects=False)
        assert answer.status_code in (404, 405), (url, answer.status_code)
    assert _jobs() == []


def test_list_polls_only_while_busy(data_dir, engine):
    """AC-22, AC-24: the list polls every `ui.poll_seconds` while a sync or analysis of the account waits or
    runs; with none, or with only its explain, drills and lenses jobs, it does not poll and the button is on."""
    _profile_with_games(THREE_GAMES)
    _settings(profiles__current="lichess:alice", ui__poll_seconds=7, jobs__poll_seconds=3)
    profile_id = _profile_id()
    client = _client(data_dir)

    idle = client.get("/games").text
    assert _polls(idle) == []
    assert "disabled" not in _update_button(idle)["attrs"]

    for kind in ("explain", "drills", "lenses"):
        _insert_job(kind, {"profile_id": profile_id}, "running" if kind == "lenses" else "queued")
    other = client.get("/games").text
    assert _polls(other) == []
    assert "disabled" not in _update_button(other)["attrs"]

    for kind, state in (("sync", "queued"), ("analyze", "running")):
        _set_job_states("done")
        _insert_job(kind, {"profile_id": profile_id}, state)
        for html in (client.get("/games").text, client.get("/games", headers={"HX-Request": "true"}).text):
            assert _polls(html) == [7.0], (kind, _results_root(html))
            # The poll is its own hidden element; the root only answers the Update event.
            polls = [el["attrs"] for el in _tree(html) if "data-games-poll" in el["attrs"]]
            assert len(polls) == 1, polls
            assert POLL.search(polls[0].get("hx-trigger", "")) and "hidden" in polls[0]
            assert not POLL.search(_results_root(html).get("hx-trigger", ""))
            button = _update_button(html)
            assert "disabled" in button["attrs"]
            assert _text_of(button) == "Update"

    # The jobs end: the next answer stops polling and turns the button on again, same label.
    _set_job_states("done")
    ended = client.get("/games", headers={"HX-Request": "true"}).text
    assert _polls(ended) == []
    assert [el for el in _tree(ended) if "data-games-poll" in el["attrs"]] == []
    assert "disabled" not in _update_button(ended)["attrs"]
    assert _text_of(_update_button(ended)) == "Update"


def test_list_requests_share_one_sync(data_dir, engine):
    """AC-32, AC-33: the Update refresh of the results root, the page links and the filters form share
    `hx-sync="closest .games:replace"` (the newest user action wins), and the poll yields to them
    (`closest .games:drop`), in the whole page and in the list's own htmx answer."""
    _profile_with_games(THREE_GAMES)
    _settings(profiles__current="lichess:alice", games__page_size=1)
    _insert_job("sync", {"profile_id": _profile_id()}, "running")
    client = _client(data_dir)
    replace, drop = "closest .games:replace", "closest .games:drop"

    for headers in ({}, {"HX-Request": "true"}):
        html = client.get("/games?page=2", headers=headers).text
        elements = _tree(html)
        roots = [i for i, el in enumerate(elements) if el["attrs"].get("id") == "games-results"]
        assert len(roots) == 1, len(roots)
        root = roots[0]
        assert "games-update from:body" in elements[root]["attrs"].get("hx-trigger", "")
        assert _sync_of(elements, root) == replace

        # The previous and next links (the first page's link has no `page` parameter).
        navs = [i for i, el in enumerate(elements) if el["attrs"].get("role") == "navigation"
                and _inside(elements, i, root)]
        assert len(navs) == 1, navs
        links = [i for i, el in enumerate(elements) if el["tag"] == "a" and el["attrs"].get("hx-get")
                 and _inside(elements, i, navs[0])]
        assert len(links) == 2, [elements[i]["attrs"] for i in links]
        assert [_sync_of(elements, i) for i in links] == [replace, replace]

        polls = [i for i, el in enumerate(elements) if "data-games-poll" in el["attrs"]]
        assert len(polls) == 1, polls
        assert _sync_of(elements, polls[0]) == drop

        if not headers:
            forms = [i for i, el in enumerate(elements)
                     if el["tag"] == "form" and "games__filters" in el["attrs"].get("class", "")]
            assert len(forms) == 1, forms
            assert _sync_of(elements, forms[0]) == replace
            # `closest .games` is one element for all of them.
            blocks = [i for i, el in enumerate(elements) if "games" in el["attrs"].get("class", "").split()]
            assert len(blocks) == 1, blocks
            assert all(_inside(elements, i, blocks[0]) for i in [root, forms[0], polls[0], *links])


def test_list_refresh_keeps_filters_and_shows_progress(data_dir, engine):
    """AC-23: a synced game shows in the next refresh before its analysis, then turns "Analysed", with the
    filters and the page number kept."""
    ids = _profile_with_games(THREE_GAMES)
    _settings(profiles__current="lichess:alice", games__page_size=2)
    profile_id = _profile_id()
    client = _client(data_dir)
    _insert_job("sync", {"profile_id": profile_id}, "running")
    page = client.get("/games?time_class=blitz&page=1").text
    refresh = _results_root(page)["hx-get"]
    assert urlsplit(refresh).path == "/games"
    assert parse_qs(urlsplit(refresh).query) == {"time_class": ["blitz"], "page": ["1"]}

    # The sync stores a newer blitz game, not analysed yet.
    conn = db.connect()
    try:
        fresh = _insert_game(conn, profile_id, "fresh", played_at="2026-12-10T10:00:00Z",
                             time_class="blitz", result="win")
        conn.commit()
    finally:
        conn.close()
    first = client.get(refresh, headers={"HX-Request": "true"}).text
    assert fresh in _game_links(first) and ids["new"] in _game_links(first)
    assert ids["old"] not in _game_links(first)
    assert _status_of(first, fresh) == i18n.translator("en")("games.status.pending")
    assert parse_qs(urlsplit(_results_root(first)["hx-get"]).query) == {"time_class": ["blitz"], "page": ["1"]}

    conn = db.connect()
    try:
        conn.execute("UPDATE games SET analyzed_at = '2026-12-10T11:00:00Z', analysis_engine_key = 'k'"
                     " WHERE id = ?", (fresh,))
        conn.commit()
    finally:
        conn.close()
    later = client.get(refresh, headers={"HX-Request": "true"}).text
    assert _status_of(later, fresh) == i18n.translator("en")("games.status.analysed")
    assert parse_qs(urlsplit(_results_root(later)["hx-get"]).query) == {"time_class": ["blitz"], "page": ["1"]}


def test_empty_account_refresh_brings_whole_block(data_dir, engine):
    """M2: a page with no games yet refreshes the whole games block, so the first games bring the filters."""
    _profile_with_games({})
    client = _client(data_dir)
    page = client.get("/games").text
    refresh = _results_root(page)["hx-get"]
    assert parse_qs(urlsplit(refresh).query).get("full") == ["1"]

    conn = db.connect()
    try:
        _insert_game(conn, _profile_id(), "first", played_at="2026-12-10T10:00:00Z", time_class="blitz",
                     result="win")
        conn.commit()
    finally:
        conn.close()
    whole = client.get(refresh, headers={"HX-Request": "true"}).text
    assert 'class="games__filters"' in whole
    assert len(_game_links(whole)) == 1
    assert "full" not in parse_qs(urlsplit(_results_root(whole)["hx-get"]).query)


# ---------------------------------------------------------- plan 099: the poll changes only what changed
#
# API assumptions kept in one place (plan 099 M6 fixes them): the poll element `[data-games-poll]` carries the
# page's state in `hx-vals` (JSON: `poll`, `seen`, `seen_count`, `seen_pages`), sent with its `hx-get` address
# as query values; rows are `<tr id="game-row-<id>">` in the page's `<tbody id="games-tbody">`.

ROW_ID = re.compile(r"^game-row-(\d+)$")


def _poll_request(client, html):
    """The request the page's poll element sends: its address with its `hx-vals`, as an htmx request."""
    polls = [el["attrs"] for el in _tree(html) if "data-games-poll" in el["attrs"]]
    assert len(polls) == 1, polls
    url = polls[0]["hx-get"]
    params = [(key, value) for key, values in parse_qs(urlsplit(url).query).items() for value in values]
    params += list(json.loads(polls[0]["hx-vals"]).items())
    return client.get(urlsplit(url).path, params=params, headers={"HX-Request": "true"})


def _rows(html):
    """[(game id, attrs, index)] of every `<tr id="game-row-<id>">`."""
    found = []
    for index, el in enumerate(_tree(html)):
        match = ROW_ID.match(el["attrs"].get("id", ""))
        if el["tag"] == "tr" and match:
            found.append((int(match.group(1)), el["attrs"], index))
    return found


def _by_id(elements, element_id):
    return [el for el in elements if el["attrs"].get("id") == element_id]


def _analyse(game_id):
    conn = db.connect()
    try:
        conn.execute("UPDATE games SET analyzed_at = '2026-12-10T11:00:00Z', analysis_engine_key = 'k'"
                     " WHERE id = ?", (game_id,))
        conn.commit()
    finally:
        conn.close()


def test_poll_answers_nothing_when_nothing_changed(data_dir, engine):
    """Plan 099 AC-05: while the job runs and nothing on the page changed, the poll answers 204 with no body."""
    _profile_with_games(THREE_GAMES)
    _insert_job("sync", {"profile_id": _profile_id()}, "running")
    client = _client(data_dir)
    page = client.get("/games").text
    tbodies = [el for el in _tree(page) if el["tag"] == "tbody"]
    assert [el["attrs"].get("id") for el in tbodies] == ["games-tbody"]

    for _tick in range(3):
        answer = _poll_request(client, page)
        assert answer.status_code == 204, answer.status_code
        assert answer.content == b""


def test_poll_sends_only_the_analysed_row(data_dir, engine):
    """Plan 099 AC-05: with one game newly analysed the poll answers 200, `HX-Reswap: none`, exactly one
    out-of-band row (that game's), the out-of-band `#games-count` and the refreshed poll element."""
    ids = _profile_with_games(THREE_GAMES)
    _insert_job("analyze", {"profile_id": _profile_id()}, "running")
    client = _client(data_dir)
    page = client.get("/games").text
    _analyse(ids["mid"])

    answer = _poll_request(client, page)

    assert answer.status_code == 200, answer.status_code
    assert answer.headers.get("HX-Reswap") == "none"
    rows = _rows(answer.text)
    assert [(game_id, attrs.get("hx-swap-oob")) for game_id, attrs, _ in rows] == [(ids["mid"], "true")]
    assert _status_of(answer.text, ids["mid"]) == i18n.translator("en")("games.status.analysed")
    elements = _tree(answer.text)
    counts = _by_id(elements, "games-count")
    assert len(counts) == 1 and counts[0]["attrs"].get("hx-swap-oob"), counts
    assert _count_line_shown(answer.text, 3, 3, 2), _visible_text(answer.text)
    polls = _by_id(elements, "games-poll")
    assert len(polls) == 1, polls
    poll = polls[0]["attrs"]
    assert poll.get("hx-swap-oob") == "true" and POLL.search(poll.get("hx-trigger", ""))
    assert "games-results" not in [el["attrs"].get("id") for el in elements]

    # The refreshed poll carries the new state: the next tick with nothing new answers 204.
    later = client.get("/games", params=[*json.loads(poll["hx-vals"]).items()], headers={"HX-Request": "true"})
    assert later.status_code == 204, later.status_code


def test_poll_inserts_a_synced_game_at_the_top(data_dir, engine):
    """Plan 099 AC-05: a game a sync adds at the top comes as one whole `<tr id="game-row-<id>">` inside
    `<template><tbody hx-swap-oob="afterbegin:#games-tbody">`, and the row pushed off the page is deleted; the
    other rows are not in the answer."""
    ids = _profile_with_games(THREE_GAMES)
    _settings(profiles__current="lichess:alice", games__page_size=2)
    profile_id = _profile_id()
    _insert_job("sync", {"profile_id": profile_id}, "running")
    client = _client(data_dir)
    page = client.get("/games").text
    assert [game_id for game_id, _, _ in _rows(page)] == [ids["new"], ids["mid"]]
    conn = db.connect()
    try:
        fresh = _insert_game(conn, profile_id, "fresh", played_at="2026-12-10T10:00:00Z",
                             time_class="blitz", result="win")
        conn.commit()
    finally:
        conn.close()

    answer = _poll_request(client, page)

    assert answer.status_code == 200, answer.status_code
    assert answer.headers.get("HX-Reswap") == "none"
    elements = _tree(answer.text)
    rows = _rows(answer.text)
    assert sorted(game_id for game_id, _, _ in rows) == sorted([fresh, ids["mid"]]), rows
    inserted = [(attrs, index) for game_id, attrs, index in rows if game_id == fresh]
    assert len(inserted) == 1
    attrs, index = inserted[0]
    assert "hx-swap-oob" not in attrs
    body = elements[index]["parent"]
    assert elements[body]["tag"] == "tbody"
    assert elements[body]["attrs"].get("hx-swap-oob") == "afterbegin:#games-tbody"
    assert elements[elements[body]["parent"]]["tag"] == "template"
    # The whole row, its cells included.
    assert [el["tag"] for el in elements if el["parent"] == index].count("td") >= 1
    assert fresh in _game_links(answer.text)
    deleted = [attrs for game_id, attrs, _ in rows if game_id == ids["mid"]]
    assert [attrs.get("hx-swap-oob") for attrs in deleted] == ["delete"]
    assert ids["new"] not in _game_links(answer.text)


def test_poll_other_change_answers_whole_results(data_dir, engine):
    """Plan 099 AC-05: when the page's games differ from `seen` in another way (one removed, a changed order),
    the poll answers the whole results fragment."""
    ids = _profile_with_games(THREE_GAMES)
    _insert_job("sync", {"profile_id": _profile_id()}, "running")
    client = _client(data_dir)
    page = client.get("/games").text

    conn = db.connect()
    try:
        conn.execute("DELETE FROM games WHERE id = ?", (ids["mid"],))
        conn.commit()
    finally:
        conn.close()
    removed = _poll_request(client, page)
    assert removed.status_code == 200, removed.status_code
    assert "HX-Reswap" not in removed.headers
    assert len(_by_id(_tree(removed.text), "games-results")) == 1
    assert set(_game_links(removed.text)) == {ids["new"], ids["old"]}

    page = client.get("/games").text
    conn = db.connect()
    try:
        conn.execute("UPDATE games SET played_at = '2026-12-20T10:00:00Z' WHERE id = ?", (ids["old"],))
        conn.commit()
    finally:
        conn.close()
    reordered = _poll_request(client, page)
    assert reordered.status_code == 200, reordered.status_code
    assert "HX-Reswap" not in reordered.headers
    assert len(_by_id(_tree(reordered.text), "games-results")) == 1
    assert [game_id for game_id, _, _ in _rows(reordered.text)] == [ids["old"], ids["new"]]


def test_poll_on_an_emptied_page_answers_whole_results(data_dir, engine):
    """Plan 099 AC-05: when the only game of a filtered page leaves it while a job runs, the poll answers the
    whole results fragment with the "no games match" note and its Clear button, not out-of-band row deletes."""
    ids = _profile_with_games(THREE_GAMES)
    _insert_job("sync", {"profile_id": _profile_id()}, "running")
    client = _client(data_dir)
    page = client.get("/games", params={"time_class": "rapid"}).text
    assert [game_id for game_id, _, _ in _rows(page)] == [ids["old"]]

    conn = db.connect()
    try:
        conn.execute("UPDATE games SET time_class = 'bullet' WHERE id = ?", (ids["old"],))
        conn.commit()
    finally:
        conn.close()
    answer = _poll_request(client, page)

    assert answer.status_code == 200, answer.status_code
    assert "HX-Reswap" not in answer.headers
    elements = _tree(answer.text)
    assert len(_by_id(elements, "games-results")) == 1
    assert _rows(answer.text) == []
    assert not any(el["attrs"].get("hx-swap-oob") == "delete" and ROW_ID.match(el["attrs"].get("id", ""))
                   for el in elements)
    tr = i18n.translator("en")
    shown = _visible_text(answer.text)
    assert tr("games.no_match") in shown, shown
    assert tr("games.no_match_hint") in shown, shown
    clear = [link for link in _parse(answer.text).links if urlsplit(link["href"]).path == "/games"
             and not urlsplit(link["href"]).query]
    assert [" ".join("".join(link["text"]).split()) for link in clear] == [tr("games.clear")], clear


def test_poll_stops_when_jobs_end(data_dir, engine):
    """Plan 099 AC-06: when the account's jobs end, the poll answer deletes the poll element and enables the
    Update button out of band; it holds no poll any more."""
    _profile_with_games(THREE_GAMES)
    _insert_job("analyze", {"profile_id": _profile_id()}, "running")
    client = _client(data_dir)
    page = client.get("/games").text
    assert "disabled" in _update_button(page)["attrs"]
    _set_job_states("done")

    answer = _poll_request(client, page)

    assert answer.status_code == 200, answer.status_code
    elements = _tree(answer.text)
    polls = _by_id(elements, "games-poll")
    assert [el["attrs"].get("hx-swap-oob") for el in polls] == ["delete"]
    assert not any(POLL.search(el["attrs"].get("hx-trigger", "")) for el in elements)
    boxes = _by_id(elements, "games-update")
    assert len(boxes) == 1 and boxes[0]["attrs"].get("hx-swap-oob") == "true", boxes
    button = _update_button(answer.text)
    assert "disabled" not in button["attrs"]


def test_empty_list_names_update(data_dir, engine):
    """Plan 099 AC-09: the empty Games list text names "Update" / "Aktualizuj", no longer "Sync now" /
    "Synchronizuj teraz"."""
    _profile_with_games({})
    for language, label, old in (("en", "Update", "Sync now"), ("pl", "Aktualizuj", "Synchronizuj teraz")):
        _settings(profiles__current="lichess:alice", ui__language=language)
        text = i18n.catalogue(language)["games.none.text"]
        assert label in text and old not in text, text
        shown = _visible_text(_client(data_dir).get("/games").text)
        assert " ".join(text.split()) in shown
        assert old not in shown


def test_since_keeps_exactly_n_days():
    """Plan 099 AC-11: "30d" and "90d" keep exactly the 30 and 90 days ending today."""
    import datetime as dt

    from chess_coach.web import games_view

    today = dt.date(2026, 12, 31)
    assert games_view.since("30d", today) == "2026-12-02"
    assert games_view.since("90d", today) == "2026-10-03"
