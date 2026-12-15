"""Plan 007 M4: the settings page (criteria K1, K2, K3, K5)."""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

import pytest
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


# ------------------------------------- plan 025 M6: spend and models in settings

# API assumptions (plan 025 M6 fixes the spend line from `month_spend` and the
# budget, and the model choice from `ai_models.json`; M1/M2 fix the rest):
# - the budget is the setting `ai.monthly_budget_usd`; spend rows are written with
#   `spend.record(conn, usage, cost, model, game_id, ply, at=...)` (as in test_ai_spend.py);
# - the AI section is the largest element holding the `ai.model` control whose
#   controls are all `ai.*` fields (or a CSRF token); the spend line is inside it;
# - amounts are shown as numbers with a `.` or `,` decimal separator; the exact
#   wording and currency sign are not checked;
# - the model choice is the <select> named `ai.model`, one <option> per model,
#   each option's `value` the model id; an option's text holds the model's label
#   and its input and output price per million tokens.


def _numbers(text):
    """Every number in `text`, as floats (a decimal comma counts as a point)."""
    return [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", text)]


def _has_number(numbers, value):
    return any(abs(n - value) < 1e-9 for n in numbers)


def _ai_section(elements):
    best = None
    for ancestor in _ancestors(elements, _control(elements, "ai.model")):
        names = {n for n in elements[ancestor]["names"] if "csrf" not in n.lower()}
        if all(n.startswith("ai.") for n in names):
            best = ancestor
        else:
            break
    assert best is not None
    return best


def _options(elements, select):
    return [e for e in elements if e["tag"] == "option" and e["parent"] == select]


def _shipped_models():
    shipped = json.loads(
        resources.files("chess_coach").joinpath("ai_models.json").read_text(encoding="utf-8")
    )
    return shipped["models"]


def _label_of(entry):
    if "label" in entry:
        return entry["label"]
    others = [v for k, v in entry.items() if k != "id" and isinstance(v, str)]
    assert len(others) == 1, entry
    return others[0]


def test_ai_month_spend(data_dir):
    from chess_coach.ai import spend
    from chess_coach.ai.client import Usage

    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("ai.monthly_budget_usd", 12.5)
    settings.save()

    now = datetime.now().astimezone()
    last_month = (now.replace(day=1, hour=12, minute=0, second=0, microsecond=0)
                  - timedelta(days=1))
    usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
    conn = db.connect()
    try:
        spend.record(conn, usage, 1.25, "claude-haiku-5-5", 1, 3, at=now)
        spend.record(conn, usage, 2.5, "claude-haiku-5-5", 1, 5, at=now)
        spend.record(conn, usage, 4.0, "claude-haiku-5-5", 1, 7, at=last_month)
        conn.commit()
    finally:
        conn.close()

    page = _client(data_dir).get(SETTINGS_URL)

    assert page.status_code == 200
    elements = _tree(page.text)
    section = _ai_section(elements)
    text = _text(elements[section])
    # The model options' prices are not part of the spend line.
    for option in _options(elements, _control(elements, "ai.model")):
        text = text.replace(_text(option), " ")
    numbers = _numbers(text)
    assert _has_number(numbers, 3.75), text  # this month: 1.25 + 2.5
    assert _has_number(numbers, 12.5), text  # the budget
    assert not _has_number(numbers, 7.75), text  # last month's 4.0 is not added in


def test_ai_model_choices(data_dir):
    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("ai.model", "claude-sonnet-5-5")
    settings.save()

    page = _client(data_dir).get(SETTINGS_URL)

    assert page.status_code == 200
    elements = _tree(page.text)
    select = _control(elements, "ai.model")
    assert elements[select]["tag"] == "select"
    options = _options(elements, select)
    shipped = _shipped_models()
    assert [o["attrs"].get("value") for o in options] == [m["id"] for m in shipped]
    for option, entry in zip(options, shipped):
        text = _text(option)
        label = _label_of(entry)
        assert label in text, (label, text)
        numbers = _numbers(text.replace(label, " "))
        assert _has_number(numbers, float(entry["input_usd_per_mtok"])), (entry, text)
        assert _has_number(numbers, float(entry["output_usd_per_mtok"])), (entry, text)
    selected = [o["attrs"].get("value") for o in options if "selected" in o["attrs"]]
    assert selected == ["claude-sonnet-5-5"]


# ------------------------------------- plan 025 final review: settings changes queue an explain job


def _explain_jobs():
    """Every `explain` job as (id, state), in id order."""
    conn = db.connect()
    try:
        return conn.execute("SELECT id, state FROM jobs WHERE kind = 'explain' ORDER BY id").fetchall()
    finally:
        conn.close()


def test_explain_queued_on_settings_save(data_dir):
    _add_profile("chesscom", "alice")
    client = _client(data_dir)

    # An unrelated group saved with a change: no explain job.
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "thresholds.blunder_pp", "25")
    assert saved.status_code in (200, 303), saved.status_code
    assert _explain_jobs() == []

    # Entering the key queues one.
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ai.api_key", "sk-new")
    assert saved.status_code in (200, 303), saved.status_code
    assert Settings.load().get("ai.api_key") == "sk-new"
    first = _explain_jobs()
    assert [state for _, state in first] == ["queued"]

    # Plan 093 AC-02, AC-05 (rewrites "another language or model queues one", as plan 093's Risks say).
    # While it runs, a new key adds no queued job: the running one takes the trigger in.
    _set_job_state(first[0][0], "running")
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ai.api_key", "sk-newer")
    assert saved.status_code in (200, 303), saved.status_code
    assert [state for _, state in _explain_jobs()] == ["running"]
    _set_job_state(first[0][0], "done")

    # With no job active: the language (web) and the model (web and CLI) queue none.
    language = Settings.load().get("ui.language")
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ui.language", "pl" if language != "pl" else "en")
    assert saved.status_code in (200, 303), saved.status_code
    explanation_language = Settings.load().get("ai.explanation_language")
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ai.explanation_language", "pl" if explanation_language != "pl" else "en")
    assert saved.status_code in (200, 303), saved.status_code
    model = next(entry["id"] for entry in _shipped_models() if entry["id"] != Settings.load().get("ai.model"))
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ai.model", model)
    assert saved.status_code in (200, 303), saved.status_code
    assert Settings.load().get("ai.model") == model
    other = next(entry["id"] for entry in _shipped_models() if entry["id"] != model)
    result = CliRunner().invoke(cli_app, ["settings", "set", "ai.model", other])
    assert result.exit_code == 0, result.output
    assert [state for _, state in _explain_jobs()] == ["done"]

    # A lower budget queues none; a raised budget queues one (web), a changed action one (CLI).
    budget = float(Settings.load().get("ai.monthly_budget_usd"))
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ai.monthly_budget_usd", str(max(budget - 1.0, 0.0)))
    assert saved.status_code in (200, 303), saved.status_code
    assert [state for _, state in _explain_jobs()] == ["done"]
    page = client.get(SETTINGS_URL)
    saved = _save_group(client, page.text, "ai.monthly_budget_usd", str(budget + 20.0))
    assert saved.status_code in (200, 303), saved.status_code
    assert [state for _, state in _explain_jobs()] == ["done", "queued"]
    _set_job_state(_explain_jobs()[-1][0], "done")
    action = Settings.load().get("ai.budget_action")
    other_action = next(a for a in ("nothing", "info", "stop") if a != action)
    result = CliRunner().invoke(cli_app, ["settings", "set", "ai.budget_action", other_action])
    assert result.exit_code == 0, result.output
    assert [state for _, state in _explain_jobs()] == ["done", "done", "queued"]


# ------------------------------------- plan 043 M2 K3: the Training section

# API assumptions (plan 043 M2 fixes the route, the group `training`, its field keys
# and the error key `settings.error.increasing_list`):
# - the training fields are posted together, as their group form submits them, to
#   `/settings/training`;
# - a `{name}` placeholder in a catalogue value may be filled in on the page, so only
#   the literal text around placeholders is looked for.

TRAINING_URL = "/settings/training"
TRAINING_KEYS = {
    "training.boxes", "training.answer_tolerance", "training.unique_margin", "training.min_quality",
    "training.hint_cap_some", "training.hint_cap_all", "training.drill_multipv",
    "training.seconds_per_position", "training.queue_size",
}


def _english(key):
    catalogue = json.loads(
        resources.files("chess_coach").joinpath("locales").joinpath("en.json").read_text(encoding="utf-8")
    )
    return catalogue[key]


def _literal_parts(value):
    return [part.strip() for part in re.split(r"\{[^}]*\}", value) if part.strip()]


def _page_text(html):
    elements = _tree(html)
    root = next((e for e in elements if e["tag"] == "body"), None)
    return _text(root) if root is not None else " ".join(html.split())


def _post_training(client, html, boxes):
    elements = _tree(html)
    form = _form_of(elements, _control(elements, "training.boxes"))
    assert form is not None, "training.boxes is not inside a form"
    values = _form_values(elements, form)
    values["training.boxes"] = [boxes]
    return _post(client, TRAINING_URL, html, values)


def test_training_section(data_dir):
    from chess_coach.settings import FIELDS

    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("ui.language", "en")
    settings.save()
    client = _client(data_dir)

    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    elements = _tree(page.text)

    # The Training section: its group heading and every training field, in one form in <main>.
    assert {field.key for field in FIELDS if field.group == "training"} == TRAINING_KEYS
    for part in _literal_parts(_english("settings.group.training")):
        assert part in _page_text(page.text), part
    boxes_form = _form_of(elements, _control(elements, "training.boxes"))
    for key in sorted(TRAINING_KEYS):
        control = _control(elements, key)
        assert any(elements[a]["tag"] == "main" for a in _ancestors(elements, control)), key
        assert _form_of(elements, control) == boxes_form, key
    assert not _has_field_error(page.text, "training.boxes")

    # A strictly increasing list is saved.
    saved = _post_training(client, page.text, "2, 5, 12")
    assert saved.status_code in (200, 303), saved.status_code
    assert Settings.load().get("training.boxes") == [2, 5, 12]

    # A decreasing list is refused: nothing saved, the field error with the catalogue text.
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    message = _literal_parts(_english("settings.error.increasing_list"))
    assert message, "settings.error.increasing_list has no literal text"
    refused = _post_training(client, page.text, "5, 2")
    assert Settings.load().get("training.boxes") == [2, 5, 12]
    assert _has_field_error(refused.text, "training.boxes"), refused.text
    shown = _page_text(refused.text)
    for part in message:
        assert part in shown, (part, shown)


# ------------------------------------------- plan 050 M4: start at login (AC-10, AC-11, AC-12)

AUTOSTART_KEY = "app.start_with_windows"


def _record_autostart(monkeypatch, error=None):
    from chess_coach.launcher import autostart

    calls = []

    def fake_apply(enabled, **kwargs):
        calls.append(enabled)
        if error is not None:
            raise error

    monkeypatch.setattr(autostart, "apply", fake_apply)
    return calls


def _save_toggle(client, html, key, on):
    """Submit the group form holding the toggle `key`, checked or not."""
    elements = _tree(html)
    form = _form_of(elements, _control(elements, key))
    values = _form_values(elements, form)
    if on:
        values[key] = [elements[_control(elements, key)]["attrs"].get("value", "on")]
    else:
        values.pop(key, None)
    return _post(client, _form_url(elements, form), html, values)


def test_start_at_login_saved(data_dir, monkeypatch):
    _add_profile("chesscom", "alice")
    calls = _record_autostart(monkeypatch)
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    saved = _save_toggle(client, page.text, AUTOSTART_KEY, True)

    assert saved.status_code in (200, 303), saved.status_code
    assert calls == [True]
    assert Settings.load().get(AUTOSTART_KEY) is True

    page = client.get(SETTINGS_URL)
    cleared = _save_toggle(client, page.text, AUTOSTART_KEY, False)

    assert cleared.status_code in (200, 303), cleared.status_code
    assert calls == [True, False]
    assert Settings.load().get(AUTOSTART_KEY) is False


def test_start_at_login_unchanged_not_applied(data_dir, monkeypatch):
    _add_profile("chesscom", "alice")
    calls = _record_autostart(monkeypatch)
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    saved = _save_toggle(client, page.text, AUTOSTART_KEY, False)

    assert saved.status_code in (200, 303), saved.status_code
    assert calls == []


def test_start_at_login_error(data_dir, monkeypatch):
    _add_profile("chesscom", "alice")
    calls = _record_autostart(monkeypatch, OSError("registry locked 3391"))
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    response = _save_toggle(client, page.text, AUTOSTART_KEY, True)

    assert calls == [True]
    assert _has_field_error(response.text, AUTOSTART_KEY), response.text
    assert "registry locked 3391" in response.text
    assert Settings.load().get(AUTOSTART_KEY) is False
    stored = data_dir / "settings.json"
    if stored.is_file():
        assert json.loads(stored.read_text(encoding="utf-8")).get(AUTOSTART_KEY) in (None, False)


def test_start_at_login_label_by_system(monkeypatch):
    import types

    from chess_coach import i18n
    from chess_coach.settings import FIELDS
    from chess_coach.web import settings_view

    field = next(field for field in FIELDS if field.key == AUTOSTART_KEY)
    for language in ("en", "pl"):
        t = i18n.translator(language)
        windows, login = t("settings.app.start_with_windows"), t("settings.app.start_at_login")
        assert "Windows" in windows and "Windows" not in login
        for platform, expected in (("win32", windows), ("linux", login), ("darwin", login)):
            monkeypatch.setattr(settings_view, "sys", types.SimpleNamespace(platform=platform))
            assert settings_view.field_view(field, False, t)["label"] == expected, (language, platform)


# ------------------------------------------- plan 050 AC-07: calls after a POST (the tray's language refresh)


def test_after_post_calls_after_saved_post_only(data_dir):
    _add_profile("chesscom", "alice")
    data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(data_dir)
    calls = []
    app.state.after_post.append(lambda: calls.append(Settings.load().get("ui.language")))
    client = TestClient(app, base_url=BASE_URL)
    language = Settings.load().get("ui.language")
    other = "pl" if language != "pl" else "en"

    # A GET calls nothing.
    page = client.get(SETTINGS_URL)
    assert calls == []

    # A POST without the CSRF token is refused and calls nothing.
    refused = client.post(SETTINGS_URL + "/ui", data={"ui.language": other}, follow_redirects=False)
    assert refused.status_code >= 400
    assert calls == []

    # A saved language change calls it once, after the new value is stored.
    saved = _save_group(client, page.text, "ui.language", other)
    assert saved.status_code in (200, 303), saved.status_code
    assert calls == [other]


# ------------------------------------------------------------ plan 054 M5: Data and Exports blocks (AC-12, AC-15)

EXPORT_ACTIONS = ["/data/export/anki", "/data/export/pgn", "/data/export/csv", "/data/export/json"]


def _section_of(elements, index):
    for ancestor in _ancestors(elements, index):
        if elements[ancestor]["tag"] == "section":
            return ancestor
    raise AssertionError("the element is in no section")


def _inside(elements, index, container):
    return container in _ancestors(elements, index)


def _forms_posting(elements, prefix):
    return [index for index, element in enumerate(elements)
            if element["tag"] == "form" and element["attrs"].get("action", "").startswith(prefix)]


def _plain_post_with_token(elements, form, token):
    """The form posts without htmx and carries the page's CSRF token."""
    assert elements[form]["attrs"].get("method", "").lower() == "post"
    members = [form] + [i for i in range(len(elements)) if _inside(elements, i, form)]
    assert not any(name.startswith("hx-") for i in members for name in elements[i]["attrs"])
    tokens = [elements[i]["attrs"].get("value") for i in members
              if elements[i]["tag"] == "input" and elements[i]["attrs"].get("name") == "csrf_token"]
    assert tokens == [token]
    assert any(elements[i]["tag"] == "button" and elements[i]["attrs"].get("type", "submit") == "submit"
               for i in members)


def test_app_data_and_exports_blocks(data_dir):
    client = _client(data_dir)
    _add_profile("lichess", "alice")
    settings = Settings.load()
    settings.set("profiles.current", "lichess:alice")
    settings.save()

    page = client.get(SETTINGS_URL)

    assert page.status_code == 200
    elements = _tree(page.text)
    _, token = _csrf_token(page.text)
    backups = _forms_posting(elements, "/data/backup")
    assert len(backups) == 1
    section = _section_of(elements, backups[0])
    # Data is a section of its own under the "data" heading, with its own h3 title and outside the App form.
    app_section = _section_of(elements, _control(elements, "app.start_with_windows"))
    assert section != app_section
    data_heading = [i for i, e in enumerate(elements) if e["attrs"].get("id") == "heading-data"]
    assert len(data_heading) == 1 and _inside(elements, section, data_heading[0])
    assert not _inside(elements, app_section, data_heading[0])
    titles = [i for i, e in enumerate(elements) if e["tag"] in ("h2", "h3") and _inside(elements, i, section)
              and _text(e)]
    assert titles and elements[titles[0]]["tag"] == "h3"
    assert _form_of(elements, backups[0]) is None
    assert not _inside(elements, section, app_section)
    _plain_post_with_token(elements, backups[0], token)
    resets = [i for i, e in enumerate(elements) if e["tag"] == "a" and e["attrs"].get("href") == "/settings/reset"]
    assert len(resets) == 1 and _inside(elements, resets[0], section)
    assert "button--danger" in elements[resets[0]]["attrs"].get("class", "").split()
    downloads = _forms_posting(elements, "/data/export/")
    assert [elements[i]["attrs"]["action"] for i in downloads] == EXPORT_ACTIONS
    for form in downloads:
        assert _inside(elements, form, section)
        _plain_post_with_token(elements, form, token)


def test_data_group_restore_row(data_dir):
    """Plan 077 AC-12: a restore row with a help line and a link to the restore page, between backup and reset."""
    client = _client(data_dir)

    page = client.get(SETTINGS_URL)

    assert page.status_code == 200
    elements = _tree(page.text)
    backups = _forms_posting(elements, "/data/backup")
    assert len(backups) == 1
    section = _section_of(elements, backups[0])
    restores = [i for i, e in enumerate(elements) if e["tag"] == "a" and e["attrs"].get("href") == "/settings/restore"]
    resets = [i for i, e in enumerate(elements) if e["tag"] == "a" and e["attrs"].get("href") == "/settings/reset"]
    assert len(restores) == 1 and len(resets) == 1
    restore = restores[0]
    assert _inside(elements, restore, section)
    assert _text(elements[restore])
    assert backups[0] < restore < resets[0]
    assert not _inside(elements, restore, backups[0])
    help_ids = elements[restore]["attrs"].get("aria-describedby", "").split()
    helps = [i for i, e in enumerate(elements) if e["attrs"].get("id") in help_ids]
    assert helps and all(_inside(elements, i, section) and _text(elements[i]) for i in helps)
    assert not any(_inside(elements, i, resets[0]) or i > resets[0] or i < backups[0] for i in helps)


def test_exports_block_without_account(data_dir):
    client = _client(data_dir)

    page = client.get(SETTINGS_URL)

    assert page.status_code == 200
    elements = _tree(page.text)
    assert _forms_posting(elements, "/data/export/") == []
    assert len(_forms_posting(elements, "/data/backup")) == 1
    blocks = [e for e in elements if "data-exports" in e["attrs"]]
    assert len(blocks) == 1 and _text(blocks[0])
    assert not any(e["tag"] in ("button", "input") for i, e in enumerate(elements)
                   if any(elements[a] is blocks[0] for a in _ancestors(elements, i)))


def test_plan_062_labels_polish(data_dir):
    """Plan 062 AC-07 and AC-12: the tilt gap and material level settings show their Polish labels."""
    import html

    import chess_coach

    _add_profile("chesscom", "alice")
    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()
    locales = resources.files(chess_coach) / "locales"
    polish = json.loads((locales / "pl.json").read_text(encoding="utf-8"))
    english = json.loads((locales / "en.json").read_text(encoding="utf-8"))

    page = _client(data_dir).get(SETTINGS_URL)

    assert page.status_code == 200
    text = html.unescape(page.text)
    for key in ("dashboard.tilt_gap_minutes", "mistakes.material_level_pawns"):
        label = f"settings.{key}"
        assert polish[label] in text, (key, polish[label])
        assert english[label] not in text, (key, english[label])
        assert f'name="{key}"' in page.text, key


# ------------------------------------------------------------ plan 073 M6-M7: Settings › App version row (AC-12-AC-14)

UPGRADE_COMMAND = "uv tool upgrade chess-coach"
README = Path(__file__).resolve().parents[2] / "README.md"


def _higher_version():
    import chess_coach

    parts = chess_coach.__version__.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def _store_update(**values):
    from chess_coach import updates

    record = {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "latest": None,
              "url": None, "asset": None, "sha_asset": None}
    record.update(values)
    updates.state_path().parent.mkdir(parents=True, exist_ok=True)
    updates.state_path().write_text(json.dumps(record), encoding="utf-8")


def _verified_installer(version):
    """A downloaded installer of `version` with its SHA-256 recorded, as the update job leaves it."""
    import hashlib

    from chess_coach import updates

    name = f"ChessCoach-Setup-{version}.exe"
    body = b"MZ verified installer"
    updates.updates_dir().mkdir(parents=True, exist_ok=True)
    (updates.updates_dir() / name).write_bytes(body)
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/{name}"
    _store_update(latest=version, asset=asset, sha_asset=asset.replace(name, "SHA256SUMS.txt"),
                  installer=name, sha256=hashlib.sha256(body).hexdigest(), version=version)
    return updates.updates_dir() / name


def _app_section(html):
    """(elements, index of the App group's section)."""
    elements = _tree(html)
    return elements, _section_of(elements, _control(elements, "app.check_updates"))


def _section_text(elements, section):
    return " ".join(_text(elements[section]).split())


def _section_forms(elements, section, action):
    return [i for i in _forms_posting(elements, action) if _inside(elements, i, section)]


def _post_token(client, url, html):
    field, token = _csrf_token(html)
    # The update forms post through htmx and swap the App section.
    return client.post(url, data={field: token, "csrf_token": token},
                       headers={"X-CSRF-Token": token, "HX-Request": "true"}, follow_redirects=False)


def _t():
    from chess_coach import i18n

    return i18n.translator(Settings.load().get("ui.language"))


def _frozen(monkeypatch, on):
    import sys

    if on:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
    else:
        monkeypatch.delattr(sys, "frozen", raising=False)


def _github_answers(monkeypatch, version):
    import httpx

    from chess_coach import updates

    real = updates.make_client
    release = {"tag_name": f"v{version}", "html_url": f"https://github.com/etobod/chess-coach/releases/tag/v{version}",
               "assets": []}

    def make_client(settings, transport=None, event_hooks=None):
        return real(settings, httpx.MockTransport(lambda request: httpx.Response(200, json=release)), event_hooks)

    monkeypatch.setattr(updates, "make_client", make_client)


def test_version_row_never_checked(data_dir, monkeypatch):
    import chess_coach

    _frozen(monkeypatch, False)
    page = _client(data_dir).get(SETTINGS_URL)

    assert page.status_code == 200
    elements, section = _app_section(page.text)
    text = _section_text(elements, section)
    t = _t()
    assert t("settings.update.label") in text
    assert f"v{chess_coach.__version__}" in text
    assert t("settings.update.status.never") in text
    assert len(_section_forms(elements, section, "/settings/app/check")) == 1
    assert _section_forms(elements, section, "/settings/app/update") == []
    # The Check now form sits outside the group's own form and carries the token.
    check = _section_forms(elements, section, "/settings/app/check")[0]
    assert _form_of(elements, check) is None
    _, token = _csrf_token(page.text)
    assert [elements[i]["attrs"].get("value") for i in range(len(elements))
            if _inside(elements, i, check) and elements[i]["attrs"].get("name") == "csrf_token"] == [token]


def test_check_now_shows_newer_version_and_upgrade_command(data_dir, monkeypatch):
    _frozen(monkeypatch, False)
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    version = _higher_version()
    _github_answers(monkeypatch, version)

    response = _post_token(client, "/settings/app/check", page.text)

    assert response.status_code == 200, response.status_code
    elements, section = _app_section(response.text)
    text = _section_text(elements, section)
    assert _t()("settings.update.status.available", latest=version) in text
    codes = [_text(e) for i, e in enumerate(elements) if e["tag"] == "code" and _inside(elements, i, section)]
    assert UPGRADE_COMMAND in codes
    assert UPGRADE_COMMAND in README.read_text(encoding="utf-8")
    assert _section_forms(elements, section, "/settings/app/update") == []
    assert _section_forms(elements, section, "/settings/app/install") == []


def test_check_now_up_to_date(data_dir, monkeypatch):
    import chess_coach

    _frozen(monkeypatch, True)
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    _github_answers(monkeypatch, chess_coach.__version__)

    response = _post_token(client, "/settings/app/check", page.text)

    assert response.status_code == 200
    elements, section = _app_section(response.text)
    assert _t()("settings.update.status.current") in _section_text(elements, section)
    assert _section_forms(elements, section, "/settings/app/update") == []


def test_frozen_build_offers_update_then_progress_then_install(data_dir, monkeypatch):
    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    client = _client(data_dir)

    page = client.get(SETTINGS_URL)
    elements, section = _app_section(page.text)
    assert len(_section_forms(elements, section, "/settings/app/update")) == 1
    assert UPGRADE_COMMAND not in _section_text(elements, section)

    queued = _post_token(client, "/settings/app/update", page.text)
    assert queued.status_code == 200
    conn = db.connect()
    try:
        rows = conn.execute("SELECT id, state FROM jobs WHERE kind = 'update_app'").fetchall()
        assert [row[1] for row in rows] == ["queued"]
        conn.execute("UPDATE jobs SET state = 'running', done = 50, total = 200, owner_pid = ? WHERE id = ?",
                     (os.getpid(), rows[0][0]))
        conn.commit()
    finally:
        conn.close()

    running = client.get(SETTINGS_URL)
    elements, section = _app_section(running.text)
    bars = [e for i, e in enumerate(elements) if e["tag"] == "progress" and _inside(elements, i, section)]
    assert len(bars) == 1 and bars[0]["attrs"].get("value") == "25"
    assert _section_forms(elements, section, "/settings/app/update") == []

    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done', finished_at = datetime('now') WHERE kind = 'update_app'")
        conn.commit()
    finally:
        conn.close()
    _verified_installer(version)

    ready = client.get(SETTINGS_URL)
    elements, section = _app_section(ready.text)
    assert len(_section_forms(elements, section, "/settings/app/install")) == 1
    assert _section_forms(elements, section, "/settings/app/update") == []


def test_update_refused_outside_frozen_build(data_dir, monkeypatch):
    _frozen(monkeypatch, False)
    version = _higher_version()
    _store_update(latest=version, asset="https://github.com/x", sha_asset="https://github.com/y")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    response = _post_token(client, "/settings/app/update", page.text)

    assert response.status_code == 200
    elements, section = _app_section(response.text)
    assert any(_is_error_marker(e) for i, e in enumerate(elements) if _inside(elements, i, section))
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'update_app'").fetchone()[0] == 0
    finally:
        conn.close()


def test_install_starts_verified_installer_and_quits(data_dir, monkeypatch):
    from chess_coach import updates

    _frozen(monkeypatch, True)
    installer = _verified_installer(_higher_version())
    launched, stopped = [], []
    monkeypatch.setattr(updates, "launch", launched.append)
    client = _client(data_dir)
    client.app.state.shutdown = lambda: stopped.append(True)
    page = client.get(SETTINGS_URL)

    response = _post_token(client, "/settings/app/install", page.text)

    assert response.status_code == 200
    assert launched == [installer]
    assert stopped == [True]


def test_install_launch_arguments(monkeypatch, tmp_path):
    import subprocess

    from chess_coach import updates

    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kwargs: started.append((args, kwargs)))

    updates.launch(tmp_path / "ChessCoach-Setup-9.9.9.exe")

    assert len(started) == 1
    args, kwargs = started[0]
    assert args == [str(tmp_path / "ChessCoach-Setup-9.9.9.exe"), "/SILENT", "/SUPPRESSMSGBOXES"]
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.DETACHED_PROCESS


def test_install_without_verified_installer_starts_nothing(data_dir, monkeypatch):
    from chess_coach import updates

    _frozen(monkeypatch, True)
    installer = _verified_installer(_higher_version())
    installer.write_bytes(b"changed after the check")
    launched, stopped = [], []
    monkeypatch.setattr(updates, "launch", launched.append)
    client = _client(data_dir)
    client.app.state.shutdown = lambda: stopped.append(True)
    page = client.get(SETTINGS_URL)

    response = _post_token(client, "/settings/app/install", page.text)

    assert response.status_code == 200
    assert launched == [] and stopped == []
    elements, section = _app_section(response.text)
    assert any(_is_error_marker(e) for i, e in enumerate(elements) if _inside(elements, i, section))


def test_install_without_installer_plain_post_shows_error(data_dir, monkeypatch):
    """AC-12: a plain form POST (no htmx) without a verified installer shows the error in the App section."""
    from chess_coach import updates

    _frozen(monkeypatch, True)
    launched = []
    monkeypatch.setattr(updates, "launch", launched.append)
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    field, token = _csrf_token(page.text)

    response = client.post("/settings/app/install", data={field: token, "csrf_token": token},
                           headers={"X-CSRF-Token": token}, follow_redirects=True)

    assert launched == []
    elements, section = _app_section(response.text)
    assert any(_is_error_marker(e) for i, e in enumerate(elements) if _inside(elements, i, section))


def test_older_installer_offers_update_not_install(data_dir, monkeypatch):
    """AC-23: a verified installer older than the latest version found offers Update; install starts nothing."""
    from chess_coach import updates

    _frozen(monkeypatch, True)
    downloaded = _higher_version()
    parts = downloaded.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    latest = ".".join(parts)
    installer = _verified_installer(downloaded)
    stored = json.loads(updates.state_path().read_text(encoding="utf-8"))
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{latest}/ChessCoach-Setup-{latest}.exe"
    stored.update(latest=latest, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    updates.state_path().write_text(json.dumps(stored), encoding="utf-8")
    launched, stopped = [], []
    monkeypatch.setattr(updates, "launch", launched.append)
    client = _client(data_dir)
    client.app.state.shutdown = lambda: stopped.append(True)

    page = client.get(SETTINGS_URL)
    elements, section = _app_section(page.text)
    assert len(_section_forms(elements, section, "/settings/app/update")) == 1
    assert _section_forms(elements, section, "/settings/app/install") == []

    response = _post_token(client, "/settings/app/install", page.text)

    assert launched == [] and stopped == []
    elements, section = _app_section(response.text)
    assert any(_is_error_marker(e) for i, e in enumerate(elements) if _inside(elements, i, section))
    assert installer.exists()

    # The same installer once it is the latest version found is offered.
    stored.update(latest=downloaded)
    updates.state_path().write_text(json.dumps(stored), encoding="utf-8")
    elements, section = _app_section(client.get(SETTINGS_URL).text)
    assert len(_section_forms(elements, section, "/settings/app/install")) == 1
    assert _section_forms(elements, section, "/settings/app/update") == []


def test_install_htmx_success_replaces_whole_page(data_dir, monkeypatch):
    """AC-12: after an htmx install the app has stopped, so the answer replaces the page body, not the App section."""
    from chess_coach import updates

    _frozen(monkeypatch, True)
    _verified_installer(_higher_version())
    monkeypatch.setattr(updates, "launch", lambda path: None)
    client = _client(data_dir)
    client.app.state.shutdown = lambda: None
    page = client.get(SETTINGS_URL)

    response = _post_token(client, "/settings/app/install", page.text)

    assert response.status_code == 200
    assert response.headers.get("HX-Retarget") == "body"


def test_version_row_between_check_updates_and_save(data_dir, monkeypatch):
    """The Version row comes right after the "Check for updates" control and before the group's Save button."""
    _frozen(monkeypatch, False)
    page = _client(data_dir).get(SETTINGS_URL)
    elements = _tree(page.text)
    check_updates = _control(elements, "app.check_updates")
    group_form = _form_of(elements, check_updates)
    rows = [i for i, e in enumerate(elements) if e["attrs"].get("id") == "group-app-version"]
    save_text = _t()("settings.save")
    saves = [i for i, e in enumerate(elements) if e["tag"] == "button" and "form" not in e["attrs"]
             and _form_of(elements, i) == group_form and _text(e) == save_text]

    assert len(rows) == 1 and len(saves) == 1
    assert check_updates < rows[0] < saves[0]
    assert _form_of(elements, rows[0]) == group_form
    # No other field of the group sits between "Check for updates" and the Version row.
    fields_between = [i for i in range(check_updates + 1, rows[0])
                      if elements[i]["tag"] in ("input", "select", "textarea") and elements[i]["attrs"].get("name")
                      and "csrf" not in elements[i]["attrs"]["name"].lower()
                      and elements[i]["attrs"]["name"] != "app.check_updates"]
    assert fields_between == []


def _status(client):
    return client.get("/settings/app/status", headers={"HX-Request": "true"}, follow_redirects=False)


VERSION_ROW = "group-app-version"
VERSION_FORMS = "group-app-version-forms"


def _ids(elements, element_id):
    return [i for i, e in enumerate(elements) if e["attrs"].get("id") == element_id]


def _row_button_form(elements, row, action):
    """The form a button of the Version row points at (`form` attribute) that posts to `action`, or None."""
    for i, e in enumerate(elements):
        if e["tag"] == "button" and _inside(elements, i, row) and e["attrs"].get("form"):
            forms = [f for f in _ids(elements, e["attrs"]["form"]) if elements[f]["tag"] == "form"]
            if len(forms) == 1 and elements[forms[0]]["attrs"].get("action") == action:
                return forms[0]
    return None


def test_status_poll_swaps_row_and_brings_forms_out_of_band(data_dir, monkeypatch):
    """AC-13, AC-27: the status poll swaps the Version row alone (no retarget to the whole App section, so unsaved
    edits of the App fields stay); the row's action forms come out of band, so the Install button the row gains
    when the job ends finds its form."""
    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    from chess_coach import jobs

    client = _client(data_dir)
    conn = db.connect()
    try:
        job_id = jobs.queue("update_app", {"version": version}, conn)
        conn.execute("UPDATE jobs SET state = 'running', done = 10, total = 100, owner_pid = ? WHERE id = ?",
                     (os.getpid(), job_id))
        conn.commit()
    finally:
        conn.close()

    # The page while the job runs: the poller selects and replaces the Version row only.
    elements = _tree(client.get(SETTINGS_URL).text)
    rows = _ids(elements, VERSION_ROW)
    assert len(rows) == 1
    pollers = [e for i, e in enumerate(elements) if e["attrs"].get("hx-get") == "/settings/app/status"]
    assert len(pollers) == 1
    assert pollers[0]["attrs"].get("hx-select") == f"#{VERSION_ROW}"
    assert pollers[0]["attrs"].get("hx-target") == f"#{VERSION_ROW}"
    assert pollers[0]["attrs"].get("hx-swap") == "outerHTML"
    # The full page has the forms holder (the out-of-band target), not marked out of band itself.
    holders = _ids(elements, VERSION_FORMS)
    assert len(holders) == 1 and "hx-swap-oob" not in elements[holders[0]]["attrs"]
    assert not _inside(elements, holders[0], rows[0])

    running = _status(client)
    assert running.status_code == 200
    for header in ("HX-Retarget", "HX-Reselect", "HX-Reswap"):
        assert header not in running.headers, header

    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done', finished_at = datetime('now') WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()
    _verified_installer(version)

    ended = _status(client)

    assert ended.status_code == 200
    for header in ("HX-Retarget", "HX-Reselect", "HX-Reswap"):
        assert header not in ended.headers, header
    elements = _tree(ended.text)
    rows = _ids(elements, VERSION_ROW)
    holders = _ids(elements, VERSION_FORMS)
    assert len(rows) == 1 and len(holders) == 1
    assert elements[holders[0]]["attrs"].get("hx-swap-oob") == "true"
    assert not _inside(elements, holders[0], rows[0])
    # The row's Install button points at a form inside the out-of-band holder.
    install = _row_button_form(elements, rows[0], "/settings/app/install")
    assert install is not None
    assert _inside(elements, install, holders[0])
    assert elements[install]["attrs"].get("method", "").lower() == "post"
    _, token = _csrf_token(ended.text)
    assert [elements[i]["attrs"].get("value") for i in range(len(elements))
            if _inside(elements, i, install) and elements[i]["attrs"].get("name") == "csrf_token"] == [token]


def test_check_and_update_answers_have_no_out_of_band_forms(data_dir, monkeypatch):
    """AC-27: only the poll answer carries the forms out of band; the answers that swap the whole App section
    keep them inside it."""
    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    queued = _post_token(client, "/settings/app/update", page.text)

    assert queued.status_code == 200
    elements, section = _app_section(queued.text)
    holders = _ids(elements, VERSION_FORMS)
    assert len(holders) == 1 and _inside(elements, holders[0], section)
    assert "hx-swap-oob" not in elements[holders[0]]["attrs"]


@pytest.mark.parametrize("missing", ["asset", "sha_asset"])
def test_update_needs_both_release_assets(data_dir, monkeypatch, missing):
    """AC-25: without the installer or the SHA256SUMS asset no Update is offered and POST /settings/app/update
    queues nothing."""
    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    record = {"latest": version, "asset": asset, "sha_asset": asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt"}
    record[missing] = None
    _store_update(**record)
    client = _client(data_dir)

    page = client.get(SETTINGS_URL)
    elements, section = _app_section(page.text)
    assert _t()("settings.update.status.available", latest=version) in _section_text(elements, section)
    assert _section_forms(elements, section, "/settings/app/update") == []
    assert _section_forms(elements, section, "/settings/app/install") == []

    response = _post_token(client, "/settings/app/update", page.text)

    assert response.status_code == 200
    elements, section = _app_section(response.text)
    assert any(_is_error_marker(e) for i, e in enumerate(elements) if _inside(elements, i, section))
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'update_app'").fetchone()[0] == 0
    finally:
        conn.close()


def test_update_twice_queues_one_job(data_dir, monkeypatch):
    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    _post_token(client, "/settings/app/update", page.text)
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'running', owner_pid = ? WHERE kind = 'update_app'", (os.getpid(),))
        conn.commit()
    finally:
        conn.close()
    _post_token(client, "/settings/app/update", page.text)

    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'update_app'").fetchone()[0] == 1
    finally:
        conn.close()


def test_failed_update_job_error_in_version_row(data_dir, monkeypatch):
    """AC-25, AC-29: a failed `update_app` job of the latest version shows its error in the Version row while the
    newer version is available."""
    from chess_coach import jobs

    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    message = "the downloaded file does not match its SHA-256"
    job_id = jobs.queue("update_app", {"version": version})
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'failed', message = ?, finished_at = datetime('now') WHERE id = ?",
                     (message, job_id))
        conn.commit()
    finally:
        conn.close()
    client = _client(data_dir)

    elements = _tree(client.get(SETTINGS_URL).text)
    rows = [i for i, e in enumerate(elements) if e["attrs"].get("id") == "group-app-version"]
    assert len(rows) == 1
    errors = [e for i, e in enumerate(elements) if _is_error_marker(e) and _inside(elements, i, rows[0])]
    assert len(errors) == 1 and message in _text(errors[0])
    # Update can be tried again.
    elements, section = _app_section(client.get(SETTINGS_URL).text)
    assert len(_section_forms(elements, section, "/settings/app/update")) == 1

    # Once no newer version is known, the old failure is not shown.
    import chess_coach

    _store_update(latest=chess_coach.__version__)
    elements = _tree(client.get(SETTINGS_URL).text)
    rows = [i for i, e in enumerate(elements) if e["attrs"].get("id") == "group-app-version"]
    assert message not in _text(elements[rows[0]])


def _failed_update_job(version, message):
    from chess_coach import jobs

    job_id = jobs.queue("update_app", {"version": version})
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'failed', message = ?, finished_at = datetime('now') WHERE id = ?",
                     (message, job_id))
        conn.commit()
    finally:
        conn.close()


def _row_errors(html):
    elements = _tree(html)
    rows = _ids(elements, VERSION_ROW)
    assert len(rows) == 1
    return elements, rows[0], [e for i, e in enumerate(elements) if _is_error_marker(e) and _inside(elements, i, rows[0])]


def test_update_job_queued_with_latest_version(data_dir, monkeypatch):
    """AC-29: "Update" queues the `update_app` job with the latest version found as its `version` param."""
    from chess_coach import jobs

    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    response = _post_token(client, "/settings/app/update", page.text)

    assert response.status_code == 200
    job = jobs.last("update_app")
    assert job is not None and job["params"] == {"version": version}


def test_failed_update_job_error_only_for_its_version(data_dir, monkeypatch):
    """AC-29: a failed job that downloaded an older version shows no error once a newer version is found."""
    _frozen(monkeypatch, True)
    older = _higher_version()
    parts = older.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    latest = ".".join(parts)
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{latest}/ChessCoach-Setup-{latest}.exe"
    _store_update(latest=latest, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    message = "the downloaded file does not match its SHA-256"
    _failed_update_job(older, message)
    client = _client(data_dir)

    elements, row, errors = _row_errors(client.get(SETTINGS_URL).text)

    assert errors == []
    assert message not in _text(elements[row])
    # Update is offered for the newer version.
    elements, section = _app_section(client.get(SETTINGS_URL).text)
    assert len(_section_forms(elements, section, "/settings/app/update")) == 1


@pytest.mark.parametrize("case", ["no_sha_asset", "no_installer_asset", "not_frozen", "installer_ready"])
def test_failed_update_job_error_only_when_update_offered(data_dir, monkeypatch, case):
    """AC-29: the failed job of the latest version shows its error only when "Update" is offered."""
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    record = {"latest": version, "asset": asset, "sha_asset": asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt"}
    if case == "no_sha_asset":
        record["sha_asset"] = None
    if case == "no_installer_asset":
        record["asset"] = None
    _frozen(monkeypatch, case != "not_frozen")
    if case == "installer_ready":
        _verified_installer(version)
    else:
        _store_update(**record)
    message = "the downloaded file does not match its SHA-256"
    _failed_update_job(version, message)
    client = _client(data_dir)

    html = client.get(SETTINGS_URL).text
    elements, section = _app_section(html)
    assert _section_forms(elements, section, "/settings/app/update") == []
    elements, row, errors = _row_errors(html)
    assert errors == []
    assert message not in _text(elements[row])


@pytest.mark.parametrize("state", ["queued", "running", "cancelling"])
def test_install_refused_while_update_job_active(data_dir, monkeypatch, state):
    """AC-28: POST /settings/app/install starts nothing while an `update_app` job is queued or running, also
    when it is being cancelled but still runs."""
    from chess_coach import jobs, updates

    _frozen(monkeypatch, True)
    version = _higher_version()
    installer = _verified_installer(version)
    conn = db.connect()
    try:
        job_id = jobs.queue("update_app", {"version": version}, conn)
        if state in ("running", "cancelling"):
            conn.execute("UPDATE jobs SET state = 'running', owner_pid = ? WHERE id = ?", (os.getpid(), job_id))
        if state == "cancelling":
            conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()
    launched, stopped = [], []
    monkeypatch.setattr(updates, "launch", launched.append)
    client = _client(data_dir)
    client.app.state.shutdown = lambda: stopped.append(True)
    page = client.get(SETTINGS_URL)

    response = _post_token(client, "/settings/app/install", page.text)

    assert launched == [] and stopped == []
    assert response.headers.get("HX-Retarget") != "body"
    elements, section = _app_section(response.text)
    assert any(_is_error_marker(e) for i, e in enumerate(elements) if _inside(elements, i, section))
    assert installer.exists()

    # Once the job has ended, the same installer is started.
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done', finished_at = datetime('now') WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()
    _post_token(client, "/settings/app/install", page.text)
    assert launched == [installer] and stopped == [True]


def test_no_second_update_job_while_cancelled_one_runs(data_dir, monkeypatch):
    """AC-25, AC-28: "Update" queues no second `update_app` job while a cancelled one still runs."""
    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    _post_token(client, "/settings/app/update", page.text)
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'running', owner_pid = ?, cancel_requested = 1 WHERE kind = 'update_app'",
                     (os.getpid(),))
        conn.commit()
    finally:
        conn.close()

    _post_token(client, "/settings/app/update", page.text)

    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'update_app'").fetchone()[0] == 1
    finally:
        conn.close()


def test_failed_update_job_error_hidden_while_update_job_runs(data_dir, monkeypatch):
    """AC-29: while a new `update_app` job runs, "Update" is not offered and the earlier failure is not shown."""
    from chess_coach import jobs

    _frozen(monkeypatch, True)
    version = _higher_version()
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{version}/ChessCoach-Setup-{version}.exe"
    _store_update(latest=version, asset=asset, sha_asset=asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt")
    message = "the downloaded file does not match its SHA-256"
    _failed_update_job(version, message)
    conn = db.connect()
    try:
        job_id = jobs.queue("update_app", {"version": version}, conn)
        conn.execute("UPDATE jobs SET state = 'running', owner_pid = ? WHERE id = ?", (os.getpid(), job_id))
        conn.commit()
    finally:
        conn.close()
    client = _client(data_dir)

    html = client.get(SETTINGS_URL).text
    elements, section = _app_section(html)
    assert _section_forms(elements, section, "/settings/app/update") == []
    elements, row, errors = _row_errors(html)
    assert errors == []
    assert message not in _text(elements[row])


@pytest.mark.parametrize("state", ["queued", "running"])
def test_status_poll_opens_no_update_file_while_job_active(data_dir, monkeypatch, state):
    """AC-30: while an `update_app` job is queued or running, the status poll opens no file in `<data>/updates/`."""
    import builtins
    import io

    from chess_coach import jobs, updates

    _frozen(monkeypatch, True)
    version = _higher_version()
    installer = _verified_installer(version)
    conn = db.connect()
    try:
        job_id = jobs.queue("update_app", {"version": version}, conn)
        if state == "running":
            conn.execute("UPDATE jobs SET state = 'running', owner_pid = ? WHERE id = ?", (os.getpid(), job_id))
        conn.commit()
    finally:
        conn.close()
    client = _client(data_dir)
    folder = updates.updates_dir().resolve()
    opened = []

    def recording(real):
        def wrapper(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                path = Path(os.fsdecode(file)).resolve()
                if path == folder or folder in path.parents:
                    opened.append(path)
            return real(file, *args, **kwargs)
        return wrapper

    monkeypatch.setattr(builtins, "open", recording(builtins.open))
    monkeypatch.setattr(io, "open", recording(io.open))
    monkeypatch.setattr(os, "open", recording(os.open))

    response = _status(client)

    assert response.status_code == 200
    assert opened == []
    # The recorder sees a read of the installer.
    installer.read_bytes()
    assert opened == [installer.resolve()]


def test_update_settings_invalid_value_field_error(data_dir):
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    for key, bad in (("app.update_repo", "not a repository"), ("app.update_check_hours", "0"),
                     ("app.update_check_hours", "721"), ("app.doctor_engine_seconds", "121")):
        response = _save_group(client, page.text, key, bad)
        assert _has_field_error(response.text, key), (key, bad)
    stored = Settings.load()
    assert (stored.get("app.update_repo"), stored.get("app.update_check_hours"),
            stored.get("app.doctor_engine_seconds")) == ("etobod/chess-coach", 24, 10)


def test_tension_see_toggle_queues_lenses(data_dir):
    """Plan 083 AC-03: the `thresholds.tension_see` toggle is on the page, on by default; turning it off queues one `lenses` job."""
    _add_profile("chesscom", "alice")
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    assert page.status_code == 200
    elements = _tree(page.text)
    control = elements[_control(elements, "thresholds.tension_see")]
    assert control["attrs"].get("type") == "checkbox"
    assert "checked" in control["attrs"]
    assert _lenses_jobs() == []

    saved = _save_toggle(client, page.text, "thresholds.tension_see", False)

    assert saved.status_code in (200, 303), saved.status_code
    assert Settings.load().get("thresholds.tension_see") is False
    queued = _lenses_jobs()
    assert [(params, state) for _id, params, state in queued] == [({}, "queued")]


# ------------------------------------------- plan 087: headings, Advanced fold, AI order, budget bar

# Plan 087 M6: the six headings in order, each with its sections (section ids `group-<name>`).
HEADING_SECTIONS = {
    "general": ["ui", "app"],
    "accounts": ["accounts", "profiles", "import"],
    "analysis": ["engine", "tablebase", "thresholds", "lenses", "jobs"],
    "ai": ["ai", "notes"],
    "pages": ["dashboard", "games", "mistakes", "openings", "repertoire", "endgames", "training", "report"],
    "data": ["data"],
}
# Plan 087 M5: the fields in the closed Advanced fold of their section.
ADVANCED_FIELDS = {
    "ui.port", "ui.poll_seconds",
    "import.request_gap_seconds", "import.retry_wait_seconds", "import.max_retry_after_seconds",
    "import.check_wait_seconds", "import.request_timeout_seconds", "import.max_retries",
    "engine.threads", "engine.hash_mb", "engine.multipv",
    "tablebase.max_pieces",
    "lenses.report_games",
    "jobs.stale_seconds", "jobs.history_size", "jobs.poll_seconds",
    "ai.max_tokens", "ai.reask_count",
    "repertoire.max_file_kb",
    "notes.max_chars", "notes.max_marks",
    "training.drill_multipv",
    "app.first_run_done", "app.update_repo", "app.update_check_hours", "app.doctor_engine_seconds",
    "app.instance_timeout_seconds", "app.start_lock_seconds", "app.data_lock_seconds", "app.restore_max_mb",
}


def _headings(elements):
    return [i for i, e in enumerate(elements) if "data-heading" in e["attrs"]]


def _field_keys():
    from chess_coach.settings import FIELDS

    return {field.key for field in FIELDS}


def test_six_headings_hold_every_section_once(data_dir):
    """AC-06: six headings in order, each with its sections; every section, every field and the reset and
    restore links belong to exactly one heading."""
    _add_profile("lichess", "alice")
    page = _client(data_dir).get(SETTINGS_URL)
    assert page.status_code == 200
    elements = _tree(page.text)
    headings = _headings(elements)

    assert [elements[i]["attrs"].get("id") for i in headings] == [f"heading-{k}" for k in HEADING_SECTIONS]
    for heading, key in zip(headings, HEADING_SECTIONS):
        titles = [i for i, e in enumerate(elements) if e["tag"] == "h2" and _inside(elements, i, heading)]
        assert len(titles) == 1 and _text(elements[titles[0]]), key
        sections = [e["attrs"]["id"] for i, e in enumerate(elements)
                    if e["attrs"].get("id", "").startswith("group-") and e["tag"] == "section"
                    and _inside(elements, i, heading)]
        assert sections == [f"group-{name}" for name in HEADING_SECTIONS[key]], key

    def owners(index):
        return [h for h in headings if _inside(elements, index, h)]

    for index, element in enumerate(elements):
        if element["tag"] == "section" and element["attrs"].get("id", "").startswith("group-"):
            assert len(owners(index)) == 1, element["attrs"]["id"]
    names = {e["attrs"].get("name") for e in elements if e["tag"] in CONTROL_TAGS}
    hidden_by_design = {"app.first_run_done", "profiles.current", "ai.api_key"}
    for key in sorted(_field_keys() - hidden_by_design):
        if key in names:
            assert len(owners(_control(elements, key))) == 1, key
    for href in ("/settings/reset", "/settings/restore"):
        links = [i for i, e in enumerate(elements) if e["tag"] in ("a", "form")
                 and (e["attrs"].get("href") == href or e["attrs"].get("action", "").startswith(href))]
        assert links, href
        assert all(owners(i) == [headings[-1]] for i in links), href


def test_settings_nav_and_picker_list_headings(data_dir):
    """AC-05, AC-06: the section list and the narrow-screen `<select>` show the six headings with their
    sections, linking to `#group-<name>`."""
    page = _client(data_dir).get(SETTINGS_URL)
    elements = _tree(page.text)

    heading_links = [e["attrs"]["data-nav-heading"] for e in elements if "data-nav-heading" in e["attrs"]]
    assert heading_links == [f"heading-{k}" for k in HEADING_SECTIONS]
    section_links = [e["attrs"]["href"] for e in elements if "data-nav-section" in e["attrs"]]
    expected = [f"#group-{name}" for names in HEADING_SECTIONS.values() for name in names]
    assert section_links == expected
    picker = [i for i, e in enumerate(elements) if e["tag"] == "select" and e["attrs"].get("id") == "settings-picker"]
    assert len(picker) == 1
    groups = [i for i, e in enumerate(elements) if e["tag"] == "optgroup" and e["parent"] == picker[0]]
    assert len(groups) == 6
    options = [e["attrs"]["value"] for e in elements if e["tag"] == "option" and e["parent"] in groups]
    assert options == [link[1:] for link in expected]


def test_advanced_fold_holds_exactly_technical_fields(data_dir):
    """AC-09: each section with technical fields has one closed Advanced fold holding exactly those fields."""
    _add_profile("lichess", "alice")
    page = _client(data_dir).get(SETTINGS_URL)
    elements = _tree(page.text)
    folds = [i for i, e in enumerate(elements)
             if e["tag"] == "details" and "settings-group__advanced" in e["attrs"].get("class", "").split()]

    assert folds
    inside = set()
    for fold in folds:
        assert "open" not in elements[fold]["attrs"]
        summaries = [e for e in elements if e["tag"] == "summary" and e["parent"] == fold]
        assert len(summaries) == 1 and _text(summaries[0])
        keys = {n for n in elements[fold]["names"] if "." in n}
        assert len({key.split(".")[0] for key in keys}) == 1, keys
        inside |= keys
    on_page = {n for e in elements for n in e["names"] if "." in n}
    assert inside == ADVANCED_FIELDS & on_page
    assert ADVANCED_FIELDS - {"app.first_run_done"} <= on_page
    # A section has at most one fold.
    sections = [_section_of(elements, fold) for fold in folds]
    assert len(sections) == len(set(sections))


def test_advanced_fold_labels_polish(data_dir):
    """AC-09: the fold is labelled in Polish too."""
    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()
    elements = _tree(_client(data_dir).get(SETTINGS_URL).text)
    summaries = [_text(e) for i, e in enumerate(elements) if e["tag"] == "summary"
                 and "settings-group__advanced" in elements[e["parent"]]["attrs"].get("class", "")]
    assert summaries and all(text == "Zaawansowane" for text in summaries), summaries


def test_advanced_field_saves(data_dir):
    """AC-09: a field in the closed fold is submitted and saved with its section."""
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)

    response = _save_group(client, page.text, "engine.threads", "3")

    assert response.status_code in (200, 303), response.status_code
    assert Settings.load().get("engine.threads") == 3


def test_ai_section_order(data_dir):
    """AC-03: in the AI section the key, the model, the budget, the action and the spend line come in that order."""
    page = _client(data_dir).get(SETTINGS_URL)
    elements = _tree(page.text)
    section = _ai_section(elements)
    names = [e["attrs"]["name"] for i, e in enumerate(elements)
             if e["tag"] in ("input", "select", "textarea") and e["attrs"].get("name", "").startswith("ai.")
             and e["attrs"].get("type") != "hidden" and _inside(elements, i, section)]
    names = list(dict.fromkeys(names))
    assert names[:4] == ["ai.api_key", "ai.model", "ai.monthly_budget_usd", "ai.budget_action"], names
    spend_rows = [i for i, e in enumerate(elements) if "data-month-spend" in e["attrs"]]
    assert len(spend_rows) == 1 and _inside(elements, spend_rows[0], section)
    action = [i for i, e in enumerate(elements) if e["attrs"].get("name") == "ai.budget_action"]
    assert action[-1] < spend_rows[0]
    later = [i for i, e in enumerate(elements) if e["tag"] in ("input", "select", "textarea")
             and e["attrs"].get("name", "").startswith("ai.") and e["attrs"].get("type") != "hidden"
             and e["attrs"].get("name") not in names[:4]]
    assert all(i > spend_rows[0] for i in later)
    if elements[action[0]]["tag"] == "select":
        values = [option["attrs"].get("value") for option in _options(elements, action[0])]
    else:
        values = [elements[i]["attrs"].get("value") for i in action]
    assert values == ["nothing", "info", "stop"]


def test_explain_per_run_not_on_page(data_dir):
    """AC-10: the per-run cap is not on the settings page."""
    page = _client(data_dir).get(SETTINGS_URL)
    assert "explain_per_run" not in page.text


def test_saving_higher_budget_removes_bar(data_dir):
    """AC-04: an htmx save of a budget above the spend swaps the bar out of band to an empty one."""
    from chess_coach.ai import spend
    from chess_coach.ai.client import Usage

    _add_profile("lichess", "alice")
    settings = Settings.load()
    settings.set("ai.monthly_budget_usd", 1.0)
    settings.set("ai.budget_action", "stop")
    settings.save()
    conn = db.connect()
    try:
        usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, 2.0, "claude-haiku-5-5", 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()
    client = _client(data_dir)
    page = client.get(SETTINGS_URL)
    elements = _tree(page.text)
    bars = [e for e in elements if e["attrs"].get("id") == "budget-bar"]
    assert len(bars) == 1 and _text(bars[0])

    form = _form_of(elements, _control(elements, "ai.monthly_budget_usd"))
    values = _form_values(elements, form)
    values["ai.monthly_budget_usd"] = ["50"]
    field, token = _csrf_token(page.text)
    data = {name: (value if len(value) != 1 else value[0]) for name, value in values.items()}
    data[field] = token
    response = client.post(_form_url(elements, form), data=data,
                           headers={"X-CSRF-Token": token, "HX-Request": "true"}, follow_redirects=False)

    assert response.status_code == 200
    assert Settings.load().get("ai.monthly_budget_usd") == 50
    swapped = [e for e in _tree(response.text) if e["attrs"].get("id") == "budget-bar"]
    assert len(swapped) == 1
    assert swapped[0]["attrs"].get("hx-swap-oob") == "true"
    assert _text(swapped[0]) == ""
