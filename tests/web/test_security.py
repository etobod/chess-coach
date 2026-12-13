from html.parser import HTMLParser

from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 007 M2 fixes only `create_app(data_dir)`):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765;
# - the CSRF token is on the page, in a hidden input or a meta tag whose name
#   contains "csrf"; a POST carries it both as that form field (and as
#   `csrf_token`) and in the `X-CSRF-Token` header;
# - the POST used is the profile switcher: the form (or htmx element) with a
#   control named `profiles.current`.
# Profiles are inserted straight into the `profiles` table, so no account
# check reaches the network.

BASE_URL = "http://127.0.0.1:8765"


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
        cursor = conn.execute(
            f"INSERT INTO profiles ({names}) VALUES ({marks})", list(columns.values())
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {k: (v if v is not None else "") for k, v in attrs}))


def _tags(html):
    parser = _Tags()
    parser.feed(html)
    parser.close()
    return parser.tags


def _csrf_token(html):
    for _tag, attrs in _tags(html):
        name = attrs.get("name", "")
        if "csrf" in name.lower():
            token = attrs.get("value") or attrs.get("content")
            if token:
                return name, token
    raise AssertionError("no CSRF token found on the page")


def _switcher_action(html):
    """The URL the profile switcher posts to."""
    form_action = None
    for tag, attrs in _tags(html):
        if tag == "form":
            form_action = attrs.get("action") or attrs.get("hx-post") or "/"
        if attrs.get("name") == "profiles.current":
            if attrs.get("hx-post"):
                return attrs["hx-post"]
            if form_action is not None:
                return form_action
    raise AssertionError("no profile switcher posting profiles.current on the page")


def test_foreign_host_refused(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)

    # The same request on the local host is served, so the refusal is the host's.
    assert client.get("/").status_code == 200

    response = client.get("/", headers={"Host": "evil.example"})

    assert response.status_code == 403


def test_csrf_required(data_dir):
    _add_profile("chesscom", "alice")
    _add_profile("lichess", "bob")
    client = _client(data_dir)
    page = client.get("/")
    assert page.status_code == 200
    action = _switcher_action(page.text)
    before = Settings.load().as_dict().get("profiles.current")

    refused = client.post(
        action, data={"profiles.current": "lichess:bob"}, follow_redirects=False
    )

    assert refused.status_code == 403
    assert Settings.load().as_dict().get("profiles.current") == before

    field, token = _csrf_token(page.text)
    accepted = client.post(
        action,
        data={"profiles.current": "lichess:bob", field: token, "csrf_token": token},
        headers={"X-CSRF-Token": token},
        follow_redirects=False,
    )

    assert accepted.status_code in (200, 303), accepted.status_code


# ------------------------------------------- plan 073 M6: the update routes of Settings › App (AC-12)

UPDATE_ROUTES = ("/settings/app/check", "/settings/app/update", "/settings/app/install")


def test_update_routes_need_token_and_local_host(data_dir, monkeypatch):
    from chess_coach import updates

    calls = []
    monkeypatch.setattr(updates, "check", lambda *args, **kwargs: calls.append("check") or {})
    monkeypatch.setattr(updates, "launch", lambda path: calls.append("launch"))
    client = _client(data_dir)
    page = client.get("/settings")
    assert page.status_code == 200
    field, token = _csrf_token(page.text)

    for route in UPDATE_ROUTES:
        without_token = client.post(route, data={}, follow_redirects=False)
        assert without_token.status_code == 403, route

        foreign = client.post(route, data={field: token, "csrf_token": token},
                              headers={"X-CSRF-Token": token, "Host": "evil.example"}, follow_redirects=False)
        assert foreign.status_code == 403, route

    assert calls == []
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'update_app'").fetchone()[0] == 0
    finally:
        conn.close()
