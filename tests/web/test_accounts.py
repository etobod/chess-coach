"""Plan 007 M5 K4: adding an account later, in the Accounts section of the settings page."""

from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx
from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.sources import http
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 007 M5 fixes an Accounts section on the
# settings page with add, remove and switch, and that nicks go through the
# account check of plan 005's `profiles.py`):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765 (as in test_layout.py);
# - the CSRF token is on the page, in a hidden input or a meta tag whose name
#   contains "csrf"; a POST carries it as that form field, as `csrf_token`,
#   and in the `X-CSRF-Token` header (as in test_layout.py);
# - the add-account form is a <form> inside <main> of `/settings` holding either
#   a text-like input whose name contains "lichess", or a source control (select
#   or radios whose name contains "source") offering `lichess` together with a
#   text-like input whose name contains "nick", "user" or "name";
# - it posts to its `hx-post` or `action` (empty means `/settings`), or to the
#   `hx-post`/`formaction` of a submit button inside it;
# - the top-bar switcher is the form (or htmx element) with a control named
#   `profiles.current`, whose values are `<source>:<nick>` (as in test_layout.py);
# - all HTTP of the account check goes through `PoliteClient` (as in
#   tests/test_cli_sync.py), swapped here for an `httpx.MockTransport`.
# The first profile is inserted straight into the `profiles` table and
# `app.first_run_done` is set, so the app is past its first run.

BASE_URL = "http://127.0.0.1:8765"
SETTINGS_URL = "/settings"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
CONTROL_TAGS = {"input", "select", "textarea", "button"}
TEXT_TYPES = {"text", "email", "url", "search", "tel", ""}
REDIRECTS = (301, 302, 303, 307, 308)


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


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
        conn.execute(f"INSERT INTO profiles ({names}) VALUES ({marks})", list(columns.values()))
        conn.commit()
    finally:
        conn.close()


def _lichess_handler(request):
    """Lichess knows only `bob`, with no games; nothing else answers."""
    parts = urlsplit(str(request.url))
    path = parts.path.rstrip("/").lower()
    if parts.netloc == "lichess.org" and path == "/api/user/bob":
        return httpx.Response(
            200, json={"id": "bob", "username": "bob", "url": "https://lichess.org/@/bob"}
        )
    if parts.netloc == "lichess.org" and path == "/api/games/user/bob":
        return httpx.Response(200, text="", headers={"Content-Type": "application/x-ndjson"})
    return httpx.Response(404, json={"error": "Not found"})


def _mock_http(monkeypatch, handler):
    """Every `PoliteClient` uses `handler`; any other request fails."""
    requested = []
    original_init = http.PoliteClient.__init__

    def recording(request):
        requested.append(str(request.url).split("?")[0])
        return handler(request)

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(recording)
        kwargs["sleep"] = lambda seconds: None
        original_init(self, *args, **kwargs)

    def no_network(self, request):
        raise AssertionError(f"real network request: {request.url}")

    monkeypatch.setattr(http.PoliteClient, "__init__", init)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    return requested


def _profile_rows():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT id, source, username FROM profiles").fetchall()
        return [(row[0], row[1], row[2].lower()) for row in rows]
    finally:
        conn.close()


class _Tree(HTMLParser):
    """Every element with its attributes, parent and text."""

    def __init__(self):
        super().__init__()
        self.elements = []  # {"tag", "attrs", "parent", "text": []}
        self._stack = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        parent = self._stack[-1] if self._stack else None
        index = len(self.elements)
        self.elements.append({"tag": tag, "attrs": attrs, "parent": parent, "text": []})
        if tag not in VOID_TAGS:
            self._stack.append(index)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS and self._stack:
            self._stack.pop()

    def handle_data(self, data):
        for open_index in self._stack:
            self.elements[open_index]["text"].append(data)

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


def _text(element):
    return " ".join("".join(element["text"]).split())


def _ancestors(elements, index):
    parent = elements[index]["parent"]
    while parent is not None:
        yield parent
        parent = elements[parent]["parent"]


def _form_of(elements, index):
    for ancestor in _ancestors(elements, index):
        if elements[ancestor]["tag"] == "form":
            return ancestor
    return None


def _in_main(elements, index):
    return any(elements[a]["tag"] == "main" for a in _ancestors(elements, index))


def _is_text_input(element):
    if element["tag"] != "input":
        return False
    return element["attrs"].get("type", "").lower() in TEXT_TYPES


def _csrf_token(html):
    for element in _tree(html):
        name = element["attrs"].get("name", "")
        if "csrf" in name.lower():
            token = element["attrs"].get("value") or element["attrs"].get("content")
            if token:
                return name, token
    raise AssertionError("no CSRF token found on the page")


def _form_url(elements, form):
    attrs = elements[form]["attrs"]
    url = attrs.get("hx-post") or attrs.get("action")
    if url:
        return url
    for index, element in enumerate(elements):
        if element["tag"] in ("button", "input") and _form_of(elements, index) == form:
            url = element["attrs"].get("hx-post") or element["attrs"].get("formaction")
            if url:
                return url
    return SETTINGS_URL


def _form_values(elements, form):
    """What a browser submits for `form` without pressing any named button."""
    values = {}

    def add(name, value):
        values.setdefault(name, []).append(value)

    for index, element in enumerate(elements):
        if _form_of(elements, index) != form:
            continue
        tag, attrs = element["tag"], element["attrs"]
        name = attrs.get("name")
        if not name or "disabled" in attrs:
            continue
        if tag == "input":
            kind = attrs.get("type", "text").lower()
            if kind in ("submit", "button", "reset", "image", "file"):
                continue
            if kind in ("checkbox", "radio"):
                if "checked" in attrs:
                    add(name, attrs.get("value", "on"))
                continue
            add(name, attrs.get("value", ""))
        elif tag == "textarea":
            add(name, "".join(element["text"]))
        elif tag == "select":
            options = [
                option
                for option in elements
                if option["tag"] == "option" and option["parent"] == index
            ]
            chosen = [option for option in options if "selected" in option["attrs"]]
            if not chosen and options and "multiple" not in attrs:
                chosen = options[:1]
            for option in chosen:
                add(name, option["attrs"].get("value", _text(option)))
    return values


def _post(client, url, html, values):
    field, token = _csrf_token(html)
    data = {name: (value if len(value) != 1 else value[0]) for name, value in values.items()}
    data[field] = token
    data["csrf_token"] = token
    return client.post(
        url or SETTINGS_URL, data=data, headers={"X-CSRF-Token": token}, follow_redirects=False
    )


def _source_offers_lichess(elements, form):
    """The name of a source control in `form` offering `lichess`, or None."""
    for index, element in enumerate(elements):
        if _form_of(elements, index) != form:
            continue
        name = element["attrs"].get("name", "")
        if "source" not in name.lower():
            continue
        if element["tag"] == "input" and element["attrs"].get("value") == "lichess":
            return name
        if element["tag"] == "select" and any(
            option["tag"] == "option"
            and option["parent"] == index
            and option["attrs"].get("value") == "lichess"
            for option in elements
        ):
            return name
    return None


def _add_lichess_account(client, nick):
    """Fill the Accounts add form of `/settings` with a Lichess nick and post it."""
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200, page.status_code
    elements = _tree(page.text)
    for index, element in enumerate(elements):
        if not _is_text_input(element) or not _in_main(elements, index):
            continue
        form = _form_of(elements, index)
        if form is None:
            continue
        name = element["attrs"].get("name", "")
        values = _form_values(elements, form)
        if "lichess" in name.lower():
            values[name] = [nick]
        else:
            source = _source_offers_lichess(elements, form)
            if source is None or not any(m in name.lower() for m in ("nick", "user", "name")):
                continue
            values[source] = ["lichess"]
            values[name] = [nick]
        return _post(client, _form_url(elements, form), page.text, values)
    raise AssertionError("no form to add a Lichess account in the settings page")


def _switcher_options(html):
    """Values offered by the top-bar profile switcher's `profiles.current` control."""
    elements = _tree(html)
    values = set()
    for index, element in enumerate(elements):
        attrs = element["attrs"]
        if element["tag"] in ("input", "button") and attrs.get("name") == "profiles.current":
            values.add(attrs.get("value"))
        if element["tag"] == "option":
            parent = element["parent"]
            if parent is not None and elements[parent]["attrs"].get("name") == "profiles.current":
                values.add(attrs.get("value", _text(element)))
    return values


def test_add_account_later(data_dir, monkeypatch):
    requested = _mock_http(monkeypatch, _lichess_handler)
    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.save()
    client = _client(data_dir)

    response = _add_lichess_account(client, "bob")

    assert response.status_code in (200,) + REDIRECTS, response.status_code
    assert any("lichess.org" in url and "bob" in url.lower() for url in requested), requested
    assert sorted((source, username) for _, source, username in _profile_rows()) == [
        ("chesscom", "alice"),
        ("lichess", "bob"),
    ]

    page = client.get("/")
    assert page.status_code == 200, page.status_code
    assert "lichess:bob" in _switcher_options(page.text)
