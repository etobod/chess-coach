"""Plan 022 M3: repertoire upload on the settings page (criteria K1, K2, K3, K4)."""

import os
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 022 M3 fixes the routes, the forms and
# the storage; the rest follows tests/web/test_settings_page.py):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765;
# - each colour row is its own <form> with `action="/settings/repertoire/<color>"`
#   (or the same URL in `hx-post`), `enctype="multipart/form-data"` and one
#   `<input type="file">`; the upload posts that input under its own `name`;
# - Remove posts to `/settings/repertoire/<color>/clear`;
# - the group form holding `repertoire.max_file_kb` saves through `/settings/repertoire`;
# - the CSRF token is on the page in an element whose name contains "csrf"; a POST
#   carries it as that field, as `csrf_token` and in `X-CSRF-Token`; a POST
#   without it is refused with 403 (as in test_security.py);
# - a colour's "row" is the largest element around its form that does not also
#   hold the other colour's form; the line count is a standalone number in it;
# - an error is a non-empty element in the row with a class containing "error"
#   or "invalid", or with `role="alert"`;
# - the stored file is `<data dir>/repertoire/<color>.pgn`; the lenses job is a
#   `jobs` row of kind `lenses`.

BASE_URL = "http://127.0.0.1:8765"
SETTINGS_URL = "/settings"
GROUP_URL = "/settings/repertoire"
FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "repertoire_white.pgn"
WHITE_LINES = 4  # leaf variations in tests/fixtures/repertoire_white.pgn
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
CONTROL_TAGS = {"input", "select", "textarea", "button"}

BROKEN_PGN = b"""[Event "Broken repertoire"]
[Result "*"]

1. d4 d5 2. Qxd8 *
"""

# A readable PGN of about 3 KB: refused only for its size when the limit is 1 KB.
LARGE_PGN = (
    '[Event "Large repertoire"]\n[Result "*"]\n\n1. e4 { ' + "a" * 3000 + " } 1... e5 *\n"
).encode("ascii")

# A fixed upload date with no standalone digit 4 in any time zone (26-28 June 2025),
# so the line count is the only standalone "4" a row can show.
FIXED_MTIME = datetime(2025, 6, 27, 12, 0, tzinfo=timezone.utc).timestamp()


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _stored(data_dir, color="white"):
    return data_dir / "repertoire" / f"{color}.pgn"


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


def _lenses_job_count():
    conn = db.connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'lenses'").fetchone()[0]
    finally:
        conn.close()


class _Tree(HTMLParser):
    """Every element with its attributes, parent, text and the control names inside it."""

    def __init__(self):
        super().__init__()
        self.elements = []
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


def _control(elements, name):
    for index, element in enumerate(elements):
        if element["tag"] in CONTROL_TAGS and element["attrs"].get("name") == name:
            return index
    raise AssertionError(f"no control named {name!r} on the page")


def _csrf_token(html):
    for element in _tree(html):
        name = element["attrs"].get("name", "")
        if "csrf" in name.lower():
            token = element["attrs"].get("value") or element["attrs"].get("content")
            if token:
                return name, token
    raise AssertionError("no CSRF token found on the page")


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


def _flat(values):
    return {name: (value if len(value) != 1 else value[0]) for name, value in values.items()}


def _upload_url(color):
    return f"/settings/repertoire/{color}"


def _upload_form(elements, color):
    """Index of the form that uploads the `color` file."""
    url = _upload_url(color)
    for index, element in enumerate(elements):
        attrs = element["attrs"]
        if element["tag"] == "form" and url in (attrs.get("action"), attrs.get("hx-post")):
            return index
    raise AssertionError(f"no upload form for {color} ({url}) in the answer")


def _file_input(elements, form):
    for index, element in enumerate(elements):
        if (
            element["tag"] == "input"
            and element["attrs"].get("type", "").lower() == "file"
            and _form_of(elements, index) == form
        ):
            return index
    raise AssertionError("no file input in the upload form")


def _row(elements, color):
    """The largest element around the `color` form that does not hold the other colour's form."""
    other = "black" if color == "white" else "white"
    other_form = _upload_form(elements, other)
    holding_other = set(_ancestors(elements, other_form))
    row = _upload_form(elements, color)
    for ancestor in _ancestors(elements, row):
        if ancestor in holding_other:
            break
        row = ancestor
    return row


def _inside(elements, index, container):
    return index == container or container in set(_ancestors(elements, index))


def _row_text(html, color):
    elements = _tree(html)
    return _text(elements[_row(elements, color)])


def _shows_count(text, count):
    return re.search(rf"(?<![\d:]){count}(?![\d:])", text) is not None


def _row_errors(html, color):
    """Texts of the error markers inside the `color` row."""
    elements = _tree(html)
    row = _row(elements, color)
    found = []
    for index, element in enumerate(elements):
        attrs = element["attrs"]
        classes = attrs.get("class", "").lower()
        marked = "error" in classes or "invalid" in classes or attrs.get("role") == "alert"
        if marked and _text(element) and _inside(elements, index, row):
            found.append(_text(element))
    return found


def _upload(client, html, color, filename, data, htmx=False):
    """Submit the `color` upload form of `html` with `data` as the chosen file."""
    elements = _tree(html)
    form = _upload_form(elements, color)
    file_name = elements[_file_input(elements, form)]["attrs"].get("name")
    assert file_name, "the file input has no name"
    field, token = _csrf_token(html)
    values = _flat(_form_values(elements, form))
    values[field] = token
    values["csrf_token"] = token
    headers = {"X-CSRF-Token": token}
    if htmx:
        headers["HX-Request"] = "true"
    return client.post(
        _upload_url(color),
        data=values,
        files={file_name: (filename, data, "application/x-chess-pgn")},
        headers=headers,
        follow_redirects=False,
    )


def _settings_page(client):
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200, page.status_code
    return page.text


def test_upload(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    html = _settings_page(client)
    assert not _stored(data_dir).exists()
    assert _lenses_job_count() == 0

    response = _upload(client, html, "white", "repertoire_white.pgn", FIXTURE.read_bytes())

    assert response.status_code in (200, 303), response.status_code
    assert _stored(data_dir).read_bytes() == FIXTURE.read_bytes()
    assert _lenses_job_count() == 1

    os.utime(_stored(data_dir), (FIXED_MTIME, FIXED_MTIME))
    white = _row_text(_settings_page(client), "white")
    assert _shows_count(white, WHITE_LINES), white


def test_upload_errors(data_dir):
    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("repertoire.max_file_kb", 1)
    settings.save()
    client = _client(data_dir)
    stored = _stored(data_dir)

    first = _upload(client, _settings_page(client), "white", "repertoire_white.pgn", FIXTURE.read_bytes())
    assert first.status_code in (200, 303), first.status_code
    old = FIXTURE.read_bytes()
    assert stored.read_bytes() == old
    assert _row_errors(_settings_page(client), "white") == []

    for name, data in (("broken.pgn", BROKEN_PGN), ("large.pgn", LARGE_PGN)):
        # htmx: 200 with the section and the error in the White row.
        answer = _upload(client, _settings_page(client), "white", name, data, htmx=True)
        assert answer.status_code == 200, (name, answer.status_code)
        assert stored.read_bytes() == old, name
        elements = _tree(answer.text)
        _control(elements, "repertoire.max_file_kb")
        assert _row_errors(answer.text, "white"), (name, answer.text)

        # Plain form POST: 400 with the settings page and the error in the White row.
        answer = _upload(client, _settings_page(client), "white", name, data, htmx=False)
        assert answer.status_code == 400, (name, answer.status_code)
        assert stored.read_bytes() == old, name
        elements = _tree(answer.text)
        _control(elements, "repertoire.max_file_kb")
        assert _row_errors(answer.text, "white"), (name, answer.text)


def test_remove_and_csrf(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    stored = _stored(data_dir)
    html = _settings_page(client)
    no_file_row = _row_text(html, "white")
    clear_url = "/settings/repertoire/white/clear"

    uploaded = _upload(client, html, "white", "repertoire_white.pgn", FIXTURE.read_bytes())
    assert uploaded.status_code in (200, 303), uploaded.status_code
    assert stored.is_file()
    html = _settings_page(client)
    assert clear_url in html
    assert _row_text(html, "white") != no_file_row

    # Remove without the CSRF token: refused, the file stays.
    refused = client.post(clear_url, data={}, follow_redirects=False)
    assert refused.status_code == 403, refused.status_code
    assert stored.read_bytes() == FIXTURE.read_bytes()

    # Remove with the token: the file is gone and the row is back to "No file".
    field, token = _csrf_token(html)
    removed = client.post(
        clear_url,
        data={field: token, "csrf_token": token},
        headers={"X-CSRF-Token": token},
        follow_redirects=False,
    )
    assert removed.status_code in (200, 303), removed.status_code
    assert not stored.exists()
    assert _row_text(_settings_page(client), "white") == no_file_row

    # Upload without the CSRF token: refused, nothing is stored.
    refused_upload = client.post(
        _upload_url("white"),
        files={"file": ("repertoire_white.pgn", FIXTURE.read_bytes(), "application/x-chess-pgn")},
        follow_redirects=False,
    )
    assert refused_upload.status_code == 403, refused_upload.status_code
    assert not stored.exists()


def test_form_structure(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    html = _settings_page(client)
    elements = _tree(html)

    white_form = _upload_form(elements, "white")
    attrs = elements[white_form]["attrs"]
    assert attrs.get("action") == "/settings/repertoire/white"
    assert attrs.get("enctype", "").lower() == "multipart/form-data"
    file_input = _file_input(elements, white_form)

    group_form = _form_of(elements, _control(elements, "repertoire.max_file_kb"))
    assert group_form is not None
    form_ancestors = [a for a in _ancestors(elements, file_input) if elements[a]["tag"] == "form"]
    assert form_ancestors == [white_form]
    assert group_form != white_form
    assert white_form not in set(_ancestors(elements, group_form))

    # Save the group through htmx: the answer still holds both upload rows.
    values = _form_values(elements, group_form)
    values["repertoire.max_file_kb"] = ["2048"]
    field, token = _csrf_token(html)
    data = _flat(values)
    data[field] = token
    data["csrf_token"] = token
    saved = client.post(
        GROUP_URL,
        data=data,
        headers={"X-CSRF-Token": token, "HX-Request": "true"},
        follow_redirects=False,
    )
    assert saved.status_code == 200, saved.status_code
    assert Settings.load().get("repertoire.max_file_kb") == 2048
    answer = _tree(saved.text)
    for color in ("white", "black"):
        form = _upload_form(answer, color)
        _file_input(answer, form)
