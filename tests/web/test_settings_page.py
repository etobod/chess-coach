"""Plan 007 M4: the settings page (criteria K1, K2, K3, K5)."""

import json
import os
from datetime import datetime, timezone
from html.parser import HTMLParser

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from chess_coach import db
from chess_coach.cli import app as cli_app
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 007 M4 fixes the route `/settings`,
# the field keys and that a group is saved through an htmx post):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765 (as in test_layout.py);
# - every field's control is named by its dotted key (`thresholds.blunder_pp`,
#   `engine.depth`, `ai.api_key`), as `profiles.current` is in the top bar;
# - each group is a <form>; it posts to its `hx-post` or `action` (empty means
#   `/settings`), or to the `hx-post`/`formaction` of a submit button inside it;
#   the test posts what a browser would: every named control's current value
#   (checked boxes and radios only, a select's selected option), with one value changed;
# - the CSRF token is on the page, in a hidden input or a meta tag whose name
#   contains "csrf"; a POST carries it as that form field, as `csrf_token`,
#   and in the `X-CSRF-Token` header (as in test_layout.py);
# - a field error is shown either by `aria-invalid="true"` on the field's control,
#   or by a non-empty element marked as an error (class containing "error" or
#   "invalid", or `role="alert"`) that the control points to through
#   `aria-describedby`/`aria-errormessage`, that names the key in an attribute,
#   or whose parent element holds this field's control and no other field;
# - the "Clear" action of a secret is an element (button, input, link or form)
#   with "clear" in one of its attributes other than class/style, that names
#   `ai.api_key` in its attributes or belongs to the form holding `ai.api_key`;
#   it posts to its own `hx-post`/`formaction`/`action`, else to its form's URL,
#   with its form's values, its own name/value and its `hx-vals`.
# Profiles are inserted straight into the `profiles` table, so no account check
# reaches the network and no page falls back to the first-run screen.

BASE_URL = "http://127.0.0.1:8765"
SETTINGS_URL = "/settings"
API_KEY = "sk-ant-test-Zq81Xv03Lm57Kp29Wd64"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
CONTROL_TAGS = {"input", "select", "textarea", "button"}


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


def _form_url(elements, form):
    attrs = elements[form]["attrs"]
    url = attrs.get("hx-post") or attrs.get("action")
    if url:
        return url
    for index, element in enumerate(elements):
        if element["tag"] in ("button", "input") and _form_of(elements, index) == form:
            if "clear" in json.dumps(element["attrs"]).lower():
                continue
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
                for option_index, option in enumerate(elements)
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


def _save_group(client, html, key, value):
    """Submit the group form holding `key`, with `key` set to `value`."""
    elements = _tree(html)
    form = _form_of(elements, _control(elements, key))
    assert form is not None, f"{key} is not inside a form"
    values = _form_values(elements, form)
    values[key] = [value]
    return _post(client, _form_url(elements, form), html, values)


def _is_error_marker(element):
    attrs = element["attrs"]
    classes = attrs.get("class", "").lower()
    return ("error" in classes or "invalid" in classes or attrs.get("role") == "alert") and bool(
        _text(element)
    )


def _has_field_error(html, key):
    elements = _tree(html)
    control = _control(elements, key)
    attrs = elements[control]["attrs"]
    if attrs.get("aria-invalid") == "true":
        return True
    referenced = set(
        (attrs.get("aria-describedby", "") + " " + attrs.get("aria-errormessage", "")).split()
    )
    variants = {key, key.replace(".", "-"), key.replace(".", "_")}
    for element in elements:
        if not _is_error_marker(element):
            continue
        if element["attrs"].get("id") in referenced:
            return True
        if any(
            variant in value
            for name, value in element["attrs"].items()
            if name not in ("class", "style")
            for variant in variants
        ):
            return True
        parent = element["parent"]
        if parent is not None:
            # The error sits in the field's own block: a wrapper holding this
            # field's control and no other field.
            fields = {name for name in elements[parent]["names"] if "csrf" not in name.lower()}
            if fields == {key}:
                return True
    return False


def _clear_action(elements, key):
    """(url, values) of the "Clear" action of the secret `key`."""
    holder = _form_of(elements, _control(elements, key))
    for index, element in enumerate(elements):
        if element["tag"] not in ("button", "input", "a", "form"):
            continue
        attrs = element["attrs"]
        if attrs.get("name") == key:
            continue  # the secret input itself is not its Clear action
        own = {name: value for name, value in attrs.items() if name not in ("class", "style")}
        if not any("clear" in f"{name}={value}".lower() for name, value in own.items()):
            continue
        form = index if element["tag"] == "form" else _form_of(elements, index)
        names_key = any(key in value for value in own.values()) or key in element["names"]
        if not (names_key or (form is not None and form == holder)):
            continue
        url = attrs.get("hx-post") or attrs.get("formaction") or attrs.get("action")
        values = {}
        if form is not None:
            values = _form_values(elements, form)
            url = url or _form_url(elements, form)
            if form == holder:
                # Pressing "Clear" does not type anything into the secret field.
                values[key] = [""]
        if element["tag"] in ("button", "input") and attrs.get("name"):
            values[attrs["name"]] = [attrs.get("value", "")]
        if attrs.get("hx-vals"):
            for name, value in json.loads(attrs["hx-vals"]).items():
                values[name] = [str(value)]
        return url or SETTINGS_URL, values
    raise AssertionError(f"no Clear action for {key} on the page")


def test_save_valid(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    assert Settings.load().get("thresholds.blunder_pp") == 30

    response = _save_group(client, page.text, "thresholds.blunder_pp", "25")

    assert response.status_code in (200, 303), response.status_code
    assert Settings.load().get("thresholds.blunder_pp") == 25

    shown = client.get(SETTINGS_URL)
    assert shown.status_code == 200
    elements = _tree(shown.text)
    assert elements[_control(elements, "thresholds.blunder_pp")]["attrs"].get("value") == "25"


def test_invalid_shows_error(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    assert Settings.load().get("engine.depth") == 18
    assert not _has_field_error(page.text, "engine.depth")

    response = _save_group(client, page.text, "engine.depth", "99")

    assert _has_field_error(response.text, "engine.depth"), response.text
    assert Settings.load().get("engine.depth") == 18

    shown = client.get(SETTINGS_URL)
    assert shown.status_code == 200
    elements = _tree(shown.text)
    assert elements[_control(elements, "engine.depth")]["attrs"].get("value") == "18"


def test_secret_not_rendered(data_dir):
    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("ai.api_key", API_KEY)
    settings.save()
    client = _client(data_dir)

    page = client.get(SETTINGS_URL)

    assert page.status_code == 200
    elements = _tree(page.text)
    control = elements[_control(elements, "ai.api_key")]
    assert control["attrs"].get("type", "").lower() == "password"
    assert control["attrs"].get("value", "") == ""
    assert API_KEY not in page.text
    # Not even a masked hint: the page says only "set" / "not set".
    assert API_KEY[-8:] not in page.text
    assert API_KEY[:12] not in page.text


def test_secret_kept_when_empty(data_dir):
    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("ai.api_key", API_KEY)
    settings.save()
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200

    saved = _save_group(client, page.text, "ai.api_key", "")

    assert saved.status_code in (200, 303), saved.status_code
    assert Settings.load().get("ai.api_key") == API_KEY

    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    url, values = _clear_action(_tree(page.text), "ai.api_key")

    cleared = _post(client, url, page.text, values)

    assert cleared.status_code in (200, 303), cleared.status_code
    assert Settings.load().get("ai.api_key") in ("", None)
    stored = data_dir / "settings.json"
    if stored.is_file():
        assert API_KEY not in stored.read_text(encoding="utf-8")


def test_all_fields_rendered(data_dir):
    from chess_coach.settings import FIELDS

    _add_profile("chesscom", "alice")
    page = _client(data_dir).get(SETTINGS_URL)
    assert page.status_code == 200
    elements = _tree(page.text)
    # A control of the field's own, inside a group form of the settings page (not the top bar).
    in_main = set()
    for index, element in enumerate(elements):
        name = element["attrs"].get("name")
        if element["tag"] in CONTROL_TAGS and name and any(
            elements[a]["tag"] == "main" for a in _ancestors(elements, index)
        ):
            in_main.add(name)
    assert sorted(field.key for field in FIELDS if field.key not in in_main) == []


# ------------------------------------------- plan 019 M4 K1: the lenses job

# API assumptions (plan 019 M4 fixes the job kind `lenses` with params `{}`,
# the `jobs` table of migration 0005 and the dedup rule, not the code that queues):
# - a queued job is a `jobs` row of kind `lenses` whose `params_json` is `{}`;
# - "while it runs" is the row in state `running`, held by this live process.


def _lenses_jobs():
    """Every `lenses` job as (id, params dict, state), in id order."""
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, params_json, state FROM jobs WHERE kind = 'lenses' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return [(row[0], json.loads(row[1]) if row[1] else {}, row[2]) for row in rows]


def _set_job_state(job_id, state):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = db.connect()
    try:
        if state == "running":
            conn.execute(
                "UPDATE jobs SET state = 'running', owner_pid = ?, started_at = ?,"
                " heartbeat_at = ? WHERE id = ?",
                (os.getpid(), now, now, job_id),
            )
        else:
            conn.execute(
                "UPDATE jobs SET state = ?, finished_at = ? WHERE id = ?", (state, now, job_id)
            )
        conn.commit()
    finally:
        conn.close()


def _value_on_page(html, key):
    elements = _tree(html)
    return elements[_control(elements, key)]["attrs"].get("value")


def test_thresholds_save_queues_lenses(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    assert _lenses_jobs() == []

    # Saved unchanged: no job.
    unchanged = _save_group(
        client, page.text, "thresholds.blunder_pp", _value_on_page(page.text, "thresholds.blunder_pp")
    )
    assert unchanged.status_code in (200, 303), unchanged.status_code
    assert _lenses_jobs() == []

    # Saved with a changed value: one job, with params {}.
    page = client.get(SETTINGS_URL)
    changed = _save_group(client, page.text, "thresholds.blunder_pp", "25")
    assert changed.status_code in (200, 303), changed.status_code
    assert Settings.load().get("thresholds.blunder_pp") == 25
    queued = _lenses_jobs()
    assert len(queued) == 1, queued
    first_id, params, state = queued[0]
    assert params == {}
    assert state == "queued"

    # Changed again while that job is still queued: no second job.
    page = client.get(SETTINGS_URL)
    again = _save_group(client, page.text, "thresholds.blunder_pp", "26")
    assert again.status_code in (200, 303), again.status_code
    assert Settings.load().get("thresholds.blunder_pp") == 26
    assert [job[0] for job in _lenses_jobs()] == [first_id]

    # Changed again while that job runs: a second job is queued.
    _set_job_state(first_id, "running")
    page = client.get(SETTINGS_URL)
    during_run = _save_group(client, page.text, "thresholds.blunder_pp", "27")
    assert during_run.status_code in (200, 303), during_run.status_code
    assert Settings.load().get("thresholds.blunder_pp") == 27
    jobs_now = _lenses_jobs()
    assert len(jobs_now) == 2, jobs_now
    assert jobs_now[0][0] == first_id
    assert jobs_now[1][1] == {}
    assert jobs_now[1][2] == "queued"

    # `coach settings set` with a thresholds key queues one too.
    for job_id, _params, _state in jobs_now:
        _set_job_state(job_id, "done")
    assert Settings.load().get("thresholds.fast_move_seconds") != 8
    result = CliRunner().invoke(cli_app, ["settings", "set", "thresholds.fast_move_seconds", "8"])
    assert result.exit_code == 0, result.output
    assert Settings.load().get("thresholds.fast_move_seconds") == 8
    after_cli = _lenses_jobs()
    assert len(after_cli) == 3, after_cli
    assert after_cli[2][1] == {}
    assert after_cli[2][2] == "queued"
