import re
from html.parser import HTMLParser
from unittest import mock

from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 007 M2 fixes only `create_app(data_dir)`):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765;
# - the CSRF token is on the page, in a hidden input or a meta tag whose name
#   contains "csrf"; a POST carries it both as that form field (and as
#   `csrf_token`) and in the `X-CSRF-Token` header;
# - the shutdown hook called by `POST /quit` is the callable `app.state.shutdown`;
# - the profile switcher is the form (or htmx element) with a control named
#   `profiles.current`; the current profile's control carries `selected`,
#   `checked`, `aria-current`, or `aria-pressed`/`aria-selected="true"`.
# Profiles are inserted straight into the `profiles` table, so no account
# check reaches the network; having one also keeps `/` off the first-run
# welcome screen of a later milestone.

BASE_URL = "http://127.0.0.1:8765"
NAV_ENTRIES = 9  # Dashboard, Games, Mistakes, Openings, Endgames, Train, Report, Jobs, Settings
SHUTDOWN_ATTR = "shutdown"


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(data_dir)
    return app, TestClient(app, base_url=BASE_URL)


def _add_profile(source, username):
    """Insert one profile row, filling every other required column."""
    conn = db.connect()
    try:
        columns = {"source": source, "username": username}
        for _cid, name, col_type, notnull, default, pk in conn.execute(
            "PRAGMA table_info(profiles)"
        ).fetchall():
            if name in columns or pk or not notnull or default is not None:
                continue
            kind = (col_type or "").upper()
            if "INT" in kind:
                columns[name] = 0
            elif "REAL" in kind or "FLOA" in kind or "DOUB" in kind:
                columns[name] = 0.0
            else:
                columns[name] = "x"
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cursor = conn.execute(
            f"INSERT INTO profiles ({names}) VALUES ({marks})", list(columns.values())
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


class _Page(HTMLParser):
    """Collects the page's tags, its forms and the controls inside them."""

    def __init__(self):
        super().__init__()
        self.tags = []  # (tag, attrs)
        self.forms = []  # {"action", "attrs", "controls": [(tag, attrs)]}
        self.navs = []  # list of hrefs per <nav>
        self._form = None
        self._select = None
        self._nav_depth = 0
        self._nav = None

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        self.tags.append((tag, attrs))
        if tag == "nav":
            self._nav_depth += 1
            if self._nav is None:
                self._nav = []
        if tag == "a" and self._nav is not None and attrs.get("href"):
            self._nav.append(attrs["href"])
        if tag == "form":
            self._form = {
                "action": attrs.get("action") or attrs.get("hx-post") or "",
                "attrs": attrs,
                "controls": [],
            }
            self.forms.append(self._form)
            return
        if tag in ("input", "select", "button", "option"):
            if tag == "option" and self._select is not None:
                attrs = dict(attrs, name=self._select.get("name", ""))
            if self._form is not None:
                self._form["controls"].append((tag, attrs))
            elif tag != "option" and attrs.get("hx-post"):
                # An htmx control outside any form posts by itself.
                self.forms.append(
                    {"action": attrs["hx-post"], "attrs": attrs, "controls": [(tag, attrs)]}
                )
            elif tag == "option" and self._select is not None and self.forms:
                standalone = self.forms[-1]
                if standalone["attrs"] is self._select:
                    standalone["controls"].append((tag, attrs))
        if tag == "select":
            self._select = attrs

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        if tag == "select":
            self._select = None
        if tag == "nav" and self._nav_depth:
            self._nav_depth -= 1
            if self._nav_depth == 0:
                self.navs.append(self._nav)
                self._nav = None


def _parse(html):
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _csrf_token(html):
    for tag, attrs in _parse(html).tags:
        name = attrs.get("name", "")
        if "csrf" in name.lower():
            token = attrs.get("value") or attrs.get("content")
            if token:
                return name, token
    raise AssertionError("no CSRF token found on the page")


def _post(client, url, html, data=None):
    field, token = _csrf_token(html)
    form = dict(data or {})
    form[field] = token
    form.setdefault("csrf_token", token)
    return client.post(
        url or "/", data=form, headers={"X-CSRF-Token": token}, follow_redirects=False
    )


def _switcher(html):
    for form in _parse(html).forms:
        if any(attrs.get("name") == "profiles.current" for _, attrs in form["controls"]):
            return form
    raise AssertionError("no profile switcher posting profiles.current on the page")


def _is_marked(attrs):
    return (
        "selected" in attrs
        or "checked" in attrs
        or ("aria-current" in attrs and attrs["aria-current"] != "false")
        or attrs.get("aria-pressed") == "true"
        or attrs.get("aria-selected") == "true"
    )


def _marked_values(form):
    return {
        attrs.get("value")
        for tag, attrs in form["controls"]
        if attrs.get("name") == "profiles.current" and _is_marked(attrs)
    }


def _theme(html):
    match = re.search(r"<html\b[^>]*\bdata-theme=\"([^\"]*)\"", html, re.IGNORECASE)
    assert match, "no data-theme on <html>"
    return match.group(1)


def test_layout_and_theme(data_dir):
    _add_profile("chesscom", "alice")
    _app, client = _client(data_dir)

    response = client.get("/")

    assert response.status_code == 200
    navs = _parse(response.text).navs
    assert any(len(set(hrefs)) >= NAV_ENTRIES for hrefs in navs), navs
    assert _theme(response.text) == "dark"

    settings = Settings.load()
    settings.set("ui.theme", "light")
    settings.save()

    _app, client = _client(data_dir)
    response = client.get("/")

    assert response.status_code == 200
    assert _theme(response.text) == "light"


def test_quit_stops_server(data_dir):
    _add_profile("chesscom", "alice")
    app, client = _client(data_dir)
    hook = mock.Mock()
    setattr(app.state, SHUTDOWN_ATTR, hook)
    page = client.get("/")
    assert page.status_code == 200

    response = _post(client, "/quit", page.text)

    assert response.status_code in (200, 303), response.status_code
    hook.assert_called_once()


def test_switch_profile(data_dir):
    _add_profile("chesscom", "alice")
    _add_profile("lichess", "bob")
    _app, client = _client(data_dir)
    page = client.get("/")
    assert page.status_code == 200
    switcher = _switcher(page.text)

    # `profiles.current` holds `<source>:<nick>` (settings.py).
    response = _post(client, switcher["action"], page.text, {"profiles.current": "lichess:bob"})

    assert response.status_code in (200, 303), response.status_code
    assert Settings.load().get("profiles.current") == "lichess:bob"

    next_page = client.get("/")
    assert next_page.status_code == 200
    assert _marked_values(_switcher(next_page.text)) == {"lichess:bob"}
    assert "chesscom:alice" not in _marked_values(_switcher(next_page.text))


def test_all_nav_pages_render(data_dir):
    _add_profile("chesscom", "alice")
    _app, client = _client(data_dir)
    navs = _parse(client.get("/").text).navs
    hrefs = max(navs, key=lambda hrefs: len(set(hrefs)), default=[])
    assert len(set(hrefs)) >= NAV_ENTRIES, navs

    for href in sorted(set(hrefs)):
        response = client.get(href)
        assert response.status_code == 200, (href, response.status_code)
        assert _theme(response.text) == "dark", href


def test_quit_page_names_launcher(data_dir):
    """Plan 050 AC-15: the stopped page names `coach-app`, not `coach serve`, in both languages."""
    _add_profile("chesscom", "alice")
    texts = {}
    for language in ("en", "pl"):
        settings = Settings.load()
        settings.set("ui.language", language)
        settings.save()
        app, client = _client(data_dir)
        setattr(app.state, SHUTDOWN_ATTR, mock.Mock())
        page = client.get("/")

        response = _post(client, "/quit", page.text)

        assert response.status_code == 200, response.status_code
        assert "<code>coach-app</code>" in response.text
        assert "coach serve" not in response.text
        texts[language] = response.text
    assert texts["en"] != texts["pl"]


# ------------------------------------------- plan 087: the AI budget bar

BAR_PAGES = ("/", "/games", "/mistakes", "/train", "/report", "/settings")


class _Bar(HTMLParser):
    """The `#budget-bar` element of a page: whether it is there, its text, links and buttons."""

    def __init__(self):
        super().__init__()
        self.found = 0
        self.text = []
        self.hrefs = []
        self.buttons = 0
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._depth:
            if tag not in ("br", "img", "input"):
                self._depth += 1
            if tag == "a":
                self.hrefs.append(attrs.get("href"))
            if tag == "button":
                self.buttons += 1
        elif attrs.get("id") == "budget-bar":
            self.found += 1
            self._depth = 1

    def handle_endtag(self, tag):
        if self._depth:
            self._depth -= 1

    def handle_data(self, data):
        if self._depth and data.strip():
            self.text.append(data.strip())


def _bar(html):
    bar = _Bar()
    bar.feed(html)
    bar.close()
    return bar


def _spend(cost):
    from datetime import datetime

    from chess_coach.ai import spend
    from chess_coach.ai.client import Usage

    conn = db.connect()
    try:
        usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, cost, "claude-haiku-5-5", 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()


def _budget(action, amount):
    settings = Settings.load()
    settings.set("ai.budget_action", action)
    settings.set("ai.monthly_budget_usd", amount)
    settings.save()


def test_budget_bar_on_every_page(data_dir):
    """AC-02: over the budget with Info or Stop, every page shows the bar with both amounts and a link to
    the AI section, and no close button; Info and Stop say different things."""
    _add_profile("chesscom", "alice")
    _spend(5.25)
    texts = {}
    for action in ("info", "stop"):
        _budget(action, 5.0)
        _app, client = _client(data_dir)
        for path in BAR_PAGES:
            response = client.get(path)
            assert response.status_code == 200, (action, path)
            bar = _bar(response.text)
            assert bar.found == 1, (action, path)
            text = " ".join(bar.text)
            assert "5.25" in text and "5.00" in text, (action, path, text)
            assert "/settings#group-ai" in bar.hrefs, (action, path, bar.hrefs)
            assert bar.buttons == 0, (action, path)
            texts[action] = text
    assert texts["info"] != texts["stop"]


def test_no_budget_bar_with_nothing_or_under_budget(data_dir):
    """AC-02: with Nothing, or under the budget, no page shows the bar."""
    _add_profile("chesscom", "alice")
    _spend(2.0)
    for action, amount in (("nothing", 1.0), ("stop", 5.0), ("info", 5.0)):
        _budget(action, amount)
        _app, client = _client(data_dir)
        for path in BAR_PAGES:
            response = client.get(path)
            assert response.status_code == 200, (action, path)
            bar = _bar(response.text)
            assert bar.text == [] and bar.hrefs == [], (action, amount, path, bar.text)


def test_budget_bar_gone_after_change_without_restart(data_dir):
    """AC-04: raising the amount, or choosing Nothing, takes the bar away on the next page, same app."""
    _add_profile("chesscom", "alice")
    _spend(5.25)
    _budget("stop", 5.0)
    _app, client = _client(data_dir)
    assert _bar(client.get("/games").text).text

    _budget("stop", 10.0)
    assert _bar(client.get("/games").text).text == []

    _budget("info", 5.0)
    assert _bar(client.get("/games").text).text
    _budget("nothing", 5.0)
    assert _bar(client.get("/games").text).text == []
