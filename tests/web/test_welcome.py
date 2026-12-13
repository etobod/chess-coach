"""Plan 007 M5: the first-run welcome screen (criteria K1, K2, K3)."""

import html as html_module
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from chess_coach import db, i18n
from chess_coach.engine import setup as engine_setup
from chess_coach.settings import Settings
from chess_coach.sources import http
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 007 M5 fixes the route `/welcome`, the
# setting `import.contact`, the job kinds and that nicks go through the account
# check of plan 005's `profiles.py`):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765 (as in test_layout.py);
# - the CSRF token is on the page, in a hidden input or a meta tag whose name
#   contains "csrf"; a POST carries it as that form field, as `csrf_token`,
#   and in the `X-CSRF-Token` header (as in test_layout.py);
# - the welcome form is the <form> holding the chess.com nick input: a text-like
#   input whose name contains "chesscom" (or "chess_com", "chess-com", "chess.com");
#   the Lichess nick input's name contains "lichess"; the contact input is named
#   `import.contact` (dotted setting key, as on the settings page) or contains "contact";
# - the form posts to its `hx-post` or `action` (empty means `/welcome`), or to the
#   `hx-post`/`formaction` of a submit button inside it that is not "Skip";
# - "Skip" is an element (button, input, link or form) with "skip" in one of its
#   attributes other than class/style; it posts to its own `hx-post`/`formaction`/
#   `action`, else to its form's URL, with its form's values, its own name/value
#   and its `hx-vals`;
# - an error is shown by `aria-invalid="true"` on a control, or by a non-empty
#   element whose class contains "error" or "invalid", or with `role="alert"`;
#   when the answer is a redirect, the error is on the page it points to;
# - the empty state of `/games` is a link to the settings page (`/settings…`)
#   inside <main>, outside any <nav>;
# - all HTTP of the account check goes through `PoliteClient` (as in
#   tests/test_cli_sync.py), swapped here for an `httpx.MockTransport`;
# - jobs are read from the `jobs` table (`kind`, `params_json` with `profile_id`),
#   in any state, since a worker may already have picked them up.

BASE_URL = "http://127.0.0.1:8765"
WELCOME_URL = "/welcome"
CONTACT = "player@example.org"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
CONTROL_TAGS = {"input", "select", "textarea", "button"}
TEXT_TYPES = {"text", "email", "url", "search", "tel", ""}
CHESSCOM_MARKERS = ("chesscom", "chess_com", "chess-com", "chess.com")
REDIRECTS = (301, 302, 303, 307, 308)


# ------------------------------------------------------------------ helpers


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _chesscom_handler(request):
    """chess.com knows only `alice`; Lichess knows nobody; nothing else answers."""
    parts = urlsplit(str(request.url))
    path = parts.path.rstrip("/").lower()
    if parts.netloc == "api.chess.com" and path.startswith("/pub/player/alice"):
        if path == "/pub/player/alice":
            return httpx.Response(
                200,
                json={
                    "username": "alice",
                    "player_id": 1001,
                    "url": "https://www.chess.com/member/alice",
                    "status": "basic",
                },
            )
        if path == "/pub/player/alice/games/archives":
            return httpx.Response(200, json={"archives": []})
        return httpx.Response(200, json={"games": []})
    return httpx.Response(404, json={"message": "not found"})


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


def _jobs():
    conn = db.connect()
    try:
        rows = conn.execute("SELECT kind, params_json FROM jobs").fetchall()
    finally:
        conn.close()
    return [(kind, json.loads(params or "{}")) for kind, params in rows]


def _profile_jobs(kind):
    return [params.get("profile_id") for job_kind, params in _jobs() if job_kind == kind]


class _Tree(HTMLParser):
    """Every element with its attributes, parent, text and the control names inside it."""

    def __init__(self):
        super().__init__()
        self.elements = []  # {"tag", "attrs", "parent", "text": [], "names": set()}
        self._stack = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        parent = self._stack[-1] if self._stack else None
        index = len(self.elements)
        self.elements.append(
            {"tag": tag, "attrs": attrs, "parent": parent, "text": [], "names": set()}
        )
        if tag in CONTROL_TAGS and attrs.get("name"):
            for open_index in self._stack:
                self.elements[open_index]["names"].add(attrs["name"])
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


def _is_text_input(element):
    if element["tag"] != "input":
        return False
    return element["attrs"].get("type", "").lower() in TEXT_TYPES


def _input_named(elements, predicate, what):
    for index, element in enumerate(elements):
        if _is_text_input(element) and predicate(element["attrs"].get("name", "").lower()):
            return index
    raise AssertionError(f"no {what} input on the page")


def _chesscom_input(elements):
    return _input_named(
        elements, lambda name: any(m in name for m in CHESSCOM_MARKERS), "chess.com nick"
    )


def _lichess_input(elements):
    return _input_named(elements, lambda name: "lichess" in name, "Lichess nick")


def _contact_input(elements):
    for index, element in enumerate(elements):
        if _is_text_input(element) and element["attrs"].get("name") == "import.contact":
            return index
    return _input_named(elements, lambda name: "contact" in name, "contact")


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
            if "skip" in json.dumps(element["attrs"]).lower():
                continue
            url = element["attrs"].get("hx-post") or element["attrs"].get("formaction")
            if url:
                return url
    return WELCOME_URL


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
        url or WELCOME_URL, data=data, headers={"X-CSRF-Token": token}, follow_redirects=False
    )


def _submit_welcome(client, chesscom="", contact="", lichess=None):
    """Fill the welcome form and press its save button."""
    page = client.get(WELCOME_URL)
    assert page.status_code == 200, page.status_code
    elements = _tree(page.text)
    nick = _chesscom_input(elements)
    form = _form_of(elements, nick)
    assert form is not None, "the chess.com nick is not inside a form"
    values = _form_values(elements, form)
    values[elements[nick]["attrs"]["name"]] = [chesscom]
    values[elements[_contact_input(elements)]["attrs"]["name"]] = [contact]
    if lichess is not None:
        values[elements[_lichess_input(elements)]["attrs"]["name"]] = [lichess]
    return _post(client, _form_url(elements, form), page.text, values)


def _skip_action(elements):
    """(url, values) of the "Skip" action of the welcome screen."""
    for index, element in enumerate(elements):
        if element["tag"] not in ("button", "input", "a", "form"):
            continue
        attrs = element["attrs"]
        own = {name: value for name, value in attrs.items() if name not in ("class", "style")}
        if not any("skip" in f"{name}={value}".lower() for name, value in own.items()):
            continue
        form = index if element["tag"] == "form" else _form_of(elements, index)
        url = attrs.get("hx-post") or attrs.get("formaction") or attrs.get("action")
        values = {}
        if form is not None:
            values = _form_values(elements, form)
            url = url or _form_url(elements, form)
        if element["tag"] in ("button", "input") and attrs.get("name"):
            values[attrs["name"]] = [attrs.get("value", "")]
        if attrs.get("hx-vals"):
            for name, value in json.loads(attrs["hx-vals"]).items():
                values[name] = [str(value)]
        if element["tag"] == "a" and not url:
            url = attrs.get("href")
        return url or WELCOME_URL, values
    raise AssertionError("no Skip action on the welcome page")


def _shown_page(client, response):
    """The HTML the player sees after a post: the answer, or the page it redirects to."""
    if response.status_code in REDIRECTS:
        follow = client.get(response.headers["location"])
        return follow.text
    return response.text


def _shows_error(html):
    for element in _tree(html):
        attrs = element["attrs"]
        if element["tag"] in CONTROL_TAGS and attrs.get("aria-invalid") == "true":
            return True
        classes = attrs.get("class", "").lower()
        if ("error" in classes or "invalid" in classes or attrs.get("role") == "alert") and _text(
            element
        ):
            return True
    return False


def _settings_links_in_main(html):
    elements = _tree(html)
    links = []
    for index, element in enumerate(elements):
        if element["tag"] != "a":
            continue
        href = element["attrs"].get("href", "")
        if not urlsplit(href).path.startswith("/settings"):
            continue
        tags = [elements[a]["tag"] for a in _ancestors(elements, index)]
        if "main" in tags and "nav" not in tags:
            links.append(href)
    return links


# -------------------------------------------------------------------- tests


def test_first_run_redirect(data_dir):
    client = _client(data_dir)

    response = client.get("/", follow_redirects=False)

    assert response.status_code in REDIRECTS, response.status_code
    assert urlsplit(response.headers["location"]).path == WELCOME_URL

    welcome = client.get(WELCOME_URL)
    assert welcome.status_code == 200


def test_skip_then_empty_state(data_dir, monkeypatch):
    _mock_http(monkeypatch, _chesscom_handler)
    client = _client(data_dir)
    page = client.get(WELCOME_URL)
    assert page.status_code == 200
    assert not Settings.load().get("app.first_run_done")

    url, values = _skip_action(_tree(page.text))
    response = _post(client, url, page.text, values)

    assert response.status_code in (200,) + REDIRECTS, response.status_code
    assert Settings.load().get("app.first_run_done") is True
    assert _profile_rows() == []

    games = client.get("/games", follow_redirects=False)
    assert games.status_code == 200, games.status_code
    assert _settings_links_in_main(games.text), "no link to settings in the empty state"


def test_nick_checked(data_dir, monkeypatch):
    requested = _mock_http(monkeypatch, _chesscom_handler)
    client = _client(data_dir)

    # A chess.com nick without a contact is refused with the explanation.
    refused = _submit_welcome(client, chesscom="alice", contact="")

    assert _shows_error(_shown_page(client, refused)), refused.text
    assert _profile_rows() == []
    assert _profile_jobs("sync") == []
    assert _profile_jobs("analyze") == []

    # An unknown nick (404 from chess.com) is shown as an error and creates nothing.
    unknown = _submit_welcome(client, chesscom="ghostplayer", contact=CONTACT)

    assert any(
        "api.chess.com" in url and "ghostplayer" in url.lower() for url in requested
    ), requested
    assert _shows_error(_shown_page(client, unknown)), unknown.text
    assert _profile_rows() == []
    assert _profile_jobs("sync") == []
    assert _profile_jobs("analyze") == []

    # A valid nick with a contact (200 from chess.com) creates the profile,
    # saves the contact and queues `sync` and `analyze` for it.
    saved = _submit_welcome(client, chesscom="alice", contact=CONTACT)

    assert saved.status_code in (200,) + REDIRECTS, saved.status_code
    rows = _profile_rows()
    assert [(source, username) for _, source, username in rows] == [("chesscom", "alice")]
    profile_id = rows[0][0]
    assert Settings.load().get("import.contact") == CONTACT
    assert _profile_jobs("sync") == [profile_id]
    assert _profile_jobs("analyze") == [profile_id]


# ------------------------------------------------------------------ plan 072: a failed step's advice


def _start_with_steps(data_dir, monkeypatch, language):
    """Go through the welcome form with chess.com `alice`; the wizard holds setup_engine, sync and analyze."""
    _mock_http(monkeypatch, _chesscom_handler)
    monkeypatch.setattr(engine_setup, "find_engine", lambda *args, **kwargs: None)
    settings = Settings.load()
    settings.set("ui.language", language)
    settings.save()
    client = _client(data_dir)
    saved = _submit_welcome(client, chesscom="alice", contact=CONTACT)
    assert saved.status_code in (200,) + REDIRECTS, saved.status_code
    assert sorted(kind for kind, _ in _jobs()) == ["analyze", "setup_engine", "sync"]
    return client


def _set_job(kind, state, cause=None):
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE jobs SET state = ?, stats_json = ?, finished_at = datetime('now') WHERE kind = ?",
            (state, None if cause is None else json.dumps({"cause": cause}), kind),
        )
        conn.commit()
    finally:
        conn.close()


def _steps(html):
    """Each wizard step as (state, its HTML)."""
    starts = [(m.start(), m.group(1)) for m in re.finditer(r'<div class="step step--(\w+)"', html)]
    assert starts, "no wizard steps on the page"
    ends = [start for start, _ in starts[1:]] + [html.index('class="welcome__note"')]
    return [(state, html[start:end]) for (start, state), end in zip(starts, ends)]


def _visible(html):
    return " ".join(html_module.unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _jobs_links(html):
    """The text of every link to the Jobs page."""
    return [_text(e).strip() for e in _tree(html) if e["tag"] == "a" and e["attrs"].get("href") == "/jobs"]


def _jobs_page_advice(client):
    """The advice the Jobs page shows, one per failed job."""
    page = client.get("/jobs")
    assert page.status_code == 200, page.status_code
    return [" ".join(html_module.unescape(text).split())
            for text in re.findall(r'<span class="jobs__next">(.*?)</span>', page.text, re.S)]


def _fits_template(text, language, key):
    """`text` has the shape of the catalogue entry `key`: its fixed parts, in order, with fields between."""
    fixed = re.split(r"\{\w+\}", i18n.catalogue(language)[key])
    return re.fullmatch(".+?".join(re.escape(part) for part in fixed), text) is not None


def _longest_fixed_part(language, key):
    return max(re.split(r"\{\w+\}", i18n.catalogue(language)[key]), key=len)


def _wizard_pages(client):
    full = client.get("/welcome/progress")
    fragment = client.get("/welcome/progress", headers={"HX-Request": "true"})
    assert full.status_code == 200 and fragment.status_code == 200
    return {"full": full.text, "fragment": fragment.text}


ADVICE_KEYS = ["jobs.next.engine_build", "jobs.next.engine", "jobs.next.other"]


@pytest.mark.parametrize("language", ["en", "pl"])
@pytest.mark.parametrize("kind, cause, key", [
    ("setup_engine", "engine_build", "jobs.next.engine_build"),
    ("analyze", "engine", "jobs.next.engine"),
    ("setup_engine", None, "jobs.next.other"),
    ("analyze", None, "jobs.next.other"),
])
def test_failed_step_shows_the_jobs_page_advice(data_dir, monkeypatch, language, kind, cause, key):
    client = _start_with_steps(data_dir, monkeypatch, language)
    for other in ("setup_engine", "sync", "analyze"):
        _set_job(other, "done")
    _set_job(kind, "failed", cause)

    advice = _jobs_page_advice(client)
    assert len(advice) == 1, advice
    assert _fits_template(advice[0], language, key), (advice[0], key)
    label = i18n.t("nav.jobs", language)

    for name, html in _wizard_pages(client).items():
        steps = _steps(html)
        assert sorted(state for state, _ in steps) == ["done", "done", "failed"], name
        for state, step in steps:
            if state == "failed":
                assert advice[0] in _visible(step), (name, _visible(step))
                assert _jobs_links(step) == [label], name
            else:
                assert advice[0] not in _visible(step), name
                assert _jobs_links(step) == [], name


@pytest.mark.parametrize("language", ["en", "pl"])
@pytest.mark.parametrize("state", ["queued", "running", "done", "cancelled"])
def test_step_that_did_not_fail_shows_no_advice(data_dir, monkeypatch, language, state):
    client = _start_with_steps(data_dir, monkeypatch, language)
    for kind in ("setup_engine", "sync", "analyze"):
        _set_job(kind, state, "engine_build")

    for name, html in _wizard_pages(client).items():
        steps = _steps(html)
        assert [s for s, _ in steps] == [state] * 3, name
        for _, step in steps:
            assert _jobs_links(step) == [], name
            text = _visible(step)
            assert not any(_longest_fixed_part(language, key) in text for key in ADVICE_KEYS), (name, text)
