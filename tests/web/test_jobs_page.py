"""Plan 007 M6: the Jobs page, its live fragment, its buttons and the auto sync on start."""

import json
import os
import re
import sys
import threading
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from chess_coach import db, i18n
from chess_coach import jobs
from chess_coach.engine import evaluate as evaluate_module
from chess_coach.engine import setup as engine_setup
from chess_coach.settings import Settings
from chess_coach.sources import http
from chess_coach.web.app import create_app

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import add_profile  # noqa: E402
from test_analysis import _blunder_setup  # noqa: E402

# API assumptions kept in one place (plan 007 M6 fixes the routes `/jobs` and
# `/jobs/fragment`, the job kinds and the settings, not the markup):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765, and the
#   CSRF token is on the page in an element whose name contains "csrf"; a POST
#   carries it as that field, as `csrf_token` and in `X-CSRF-Token` (as in
#   test_layout.py);
# - jobs live in the `jobs` table of migration 0005 (columns as in
#   tests/test_jobs.py); a `sync` or `analyze` job's `params_json` holds
#   `profile_id`; `jobs.run_job(job_id)` runs one job (as in tests/test_jobs.py);
# - the current profile is `profiles.current` = `<source>:<nick>` (settings.py);
# - htmx polling is an element whose `hx-trigger` contains `every <n>s`
#   (or `every <n>000ms`);
# - the job buttons are forms or htmx controls that POST (`action`/`hx-post`,
#   `formaction`/`hx-post` on a submit button, `hx-vals` on a standalone
#   control); "Sync now" is the one whose URL or submitted names/values mention
#   `sync`, Cancel `cancel`, "Download engine" `engine`;
# - "starting the app" is creating it and entering `TestClient` as a context
#   manager, so the app's startup (lifespan) runs;
# - `engine_setup.find_engine(settings)` (tests/test_engine_setup.py) decides
#   whether an engine exists.
# Profiles are inserted straight into the `profiles` table and
# `app.first_run_done` is set, so the app is past its first run.

BASE_URL = "http://127.0.0.1:8765"
REDIRECTS = (301, 302, 303, 307, 308)
WAIT_SECONDS = 60
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
POLL = re.compile(r"\bevery\s+(\d+(?:\.\d+)?)(s|ms)\b", re.IGNORECASE)


# ------------------------------------------------------------------ helpers


def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _settings(**values):
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    for key, value in values.items():
        settings.set(key.replace("__", "."), value)
    settings.save()


def _insert_job(kind, params, state, done=0, total=0, owner_pid=None, finished=False):
    conn = db.connect()
    try:
        now = _now_text()
        cursor = conn.execute(
            "INSERT INTO jobs (kind, params_json, state, done, total, owner_pid,"
            " heartbeat_at, created_at, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, json.dumps(params), state, done, total, owner_pid, now, now, now),
        )
        if finished:
            conn.execute(
                "UPDATE jobs SET finished_at = ? WHERE id = ?", (now, cursor.lastrowid)
            )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def _jobs_rows():
    """Every job as (id, kind, params dict, state), in id order."""
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, kind, params_json, state FROM jobs ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return [(r[0], r[1], json.loads(r[2]) if r[2] else {}, r[3]) for r in rows]


def _job_state(job_id):
    conn = db.connect()
    try:
        row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        conn.close()
    assert row is not None, f"job {job_id} is gone"
    return row[0]


def _no_network(monkeypatch):
    """Every `PoliteClient` gets 404 from a mock; any other request fails."""
    original_init = http.PoliteClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(404))
        kwargs["sleep"] = lambda seconds: None
        original_init(self, *args, **kwargs)

    def refuse(self, request):
        raise AssertionError(f"real network request: {request.url}")

    monkeypatch.setattr(http.PoliteClient, "__init__", init)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


class _Tree(HTMLParser):
    """Every element with its attributes, parent and text."""

    def __init__(self):
        super().__init__()
        self.elements = []  # {"tag", "attrs", "parent", "text": []}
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


def _form_of(elements, index):
    parent = elements[index]["parent"]
    while parent is not None:
        if elements[parent]["tag"] == "form":
            return parent
        parent = elements[parent]["parent"]
    return None


def _hx_vals(attrs):
    raw = attrs.get("hx-vals", "")
    if raw.startswith("js:"):
        return {}
    try:
        values = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in values.items()} if isinstance(values, dict) else {}


def _is_submit(element):
    kind = element["attrs"].get("type", "").lower()
    if element["tag"] == "button":
        return kind in ("", "submit")
    return element["tag"] == "input" and kind in ("submit", "image")


def _actions(html):
    """Every POST the page can send: a list of (url, data dict)."""
    elements = _tree(html)
    actions = []
    for form_index, form in enumerate(elements):
        if form["tag"] != "form":
            continue
        base = dict(_hx_vals(form["attrs"]))
        url = form["attrs"].get("hx-post") or form["attrs"].get("action") or ""
        submits = []
        for index, element in enumerate(elements):
            if _form_of(elements, index) != form_index:
                continue
            attrs = element["attrs"]
            name = attrs.get("name")
            if _is_submit(element):
                submits.append(element)
                continue
            if element["tag"] == "input" and name and "disabled" not in attrs:
                kind = attrs.get("type", "text").lower()
                if kind in ("checkbox", "radio") and "checked" not in attrs:
                    continue
                if kind not in ("reset", "file", "button"):
                    base[name] = attrs.get("value", "")
        if not submits:
            actions.append((url, base))
        for button in submits:
            attrs = button["attrs"]
            data = dict(base)
            data.update(_hx_vals(attrs))
            if attrs.get("name"):
                data[attrs["name"]] = attrs.get("value", "")
            actions.append((attrs.get("hx-post") or attrs.get("formaction") or url, data))
    for index, element in enumerate(elements):
        attrs = element["attrs"]
        if element["tag"] != "form" and attrs.get("hx-post") and _form_of(elements, index) is None:
            data = _hx_vals(attrs)
            if attrs.get("name"):
                data[attrs["name"]] = attrs.get("value", "")
            actions.append((attrs["hx-post"], data))
    return actions


def _action(html, keyword):
    """The POST whose URL or submitted names/values mention `keyword`."""
    for url, data in _actions(html):
        if "profiles.current" in data:
            continue
        words = [url] + [k for k in data if "csrf" not in k.lower()]
        words += [v for k, v in data.items() if "csrf" not in k.lower()]
        if any(keyword in word.lower() for word in words):
            return url, data
    raise AssertionError(f"no control posting a '{keyword}' action on the page")


def _csrf_token(html):
    for element in _tree(html):
        name = element["attrs"].get("name", "")
        if "csrf" in name.lower():
            token = element["attrs"].get("value") or element["attrs"].get("content")
            if token:
                return name, token
    raise AssertionError("no CSRF token found on the page")


def _press(client, html, keyword):
    url, data = _action(html, keyword)
    field, token = _csrf_token(html)
    form = dict(data)
    form[field] = token
    form["csrf_token"] = token
    response = client.post(
        url or "/jobs", data=form, headers={"X-CSRF-Token": token}, follow_redirects=False
    )
    assert response.status_code in (200, 204) + REDIRECTS, response.status_code
    return response


def _form_text(html, action):
    """The visible text of the form posting to `action` (its submit button's label)."""
    match = re.search(r'<form[^>]*action="' + re.escape(action) + r'"[^>]*>(.*?)</form>', html, re.S)
    assert match, f"no form posting to {action}"
    return " ".join(re.sub(r"<[^>]+>", " ", match.group(1)).split())


def _poll_intervals(html):
    """Seconds of every `every <n>` htmx trigger on the page."""
    seconds = []
    for element in _tree(html):
        for match in POLL.finditer(element["attrs"].get("hx-trigger", "")):
            value = float(match.group(1))
            seconds.append(value / 1000 if match.group(2).lower() == "ms" else value)
    return seconds


def _numbers_shown(html):
    """Numbers in the visible text and in progress attributes."""
    found = set()
    for element in _tree(html):
        attrs = element["attrs"]
        for key in ("value", "max", "aria-valuenow", "aria-valuemax", "data-done", "data-total"):
            if key in attrs:
                found.update(re.findall(r"\d+", attrs[key]))
    text = re.sub(r"<[^>]*>", " ", html)
    found.update(re.findall(r"\d+", text))
    return found


# -------------------------------------------------------------------- tests


def test_fragment_polls_only_while_running(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    profile_id = add_profile("chesscom", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="chesscom:alice")

    # No running job: one finished in the history only.
    _insert_job("sync", {"profile_id": profile_id}, "done", 5, 5, finished=True)
    client = _client(data_dir)
    idle = client.get("/jobs/fragment")
    assert idle.status_code == 200, idle.status_code
    assert _poll_intervals(idle.text) == []

    # A running job, held by this live process so nothing takes it over.
    _insert_job("analyze", {"profile_id": profile_id, "last": None}, "running", 37, 91, os.getpid())
    busy = client.get("/jobs/fragment")
    assert busy.status_code == 200, busy.status_code
    shown = _numbers_shown(busy.text)
    assert "37" in shown and "91" in shown, shown
    assert _poll_intervals(busy.text), "no htmx poll trigger while a job runs"
    assert all(seconds == 2 for seconds in _poll_intervals(busy.text))


def test_sync_now(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    add_profile("chesscom", "alice")
    current = add_profile("lichess", "bob")
    _settings(app__auto_sync_on_start=False, profiles__current="lichess:bob")
    client = _client(data_dir)
    page = client.get("/jobs")
    assert page.status_code == 200, page.status_code

    # Plan 093 AC-01 (rewritten as the plan's Risks say): the one Update button syncs the current account
    # and may follow with its analysis; it touches no other account.
    _press(client, page.text, "update")

    syncs = [row for row in _jobs_rows() if row[1] == "sync"]
    assert len(syncs) == 1, syncs
    assert syncs[0][2].get("profile_id") == current
    others = [row for row in _jobs_rows() if row[1] != "sync"]
    assert all(row[1] == "analyze" and row[2].get("profile_id") == current for row in others), others


def test_cancel_button(data_dir, tmp_path, fixtures_dir, monkeypatch):
    _settings(app__auto_sync_on_start=False)
    _, _count_file, profile_id = _blunder_setup(tmp_path, fixtures_dir)
    _settings(app__auto_sync_on_start=False, profiles__current="lichess:alice")
    _no_network(monkeypatch)
    job_id = _insert_job("analyze", {"profile_id": profile_id, "last": None}, "queued")

    original_evaluate = evaluate_module.Evaluator.evaluate
    reached = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def gated_evaluate(self, board):
        calls["n"] += 1
        if calls["n"] == 2:
            reached.set()
            release.wait(WAIT_SECONDS)
        return original_evaluate(self, board)

    monkeypatch.setattr(evaluate_module.Evaluator, "evaluate", gated_evaluate)

    errors = []

    def run():
        try:
            jobs.run_job(job_id)
        except jobs.Cancelled:
            pass
        except BaseException as error:  # reported in the test thread
            errors.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert reached.wait(WAIT_SECONDS), "the job never started evaluating"
        assert _job_state(job_id) == "running"
        client = _client(data_dir)
        page = client.get("/jobs")
        assert page.status_code == 200, page.status_code
        _press(client, page.text, "cancel")
    finally:
        release.set()
        thread.join(WAIT_SECONDS)
    assert not thread.is_alive()
    if errors:
        raise errors[0]

    assert _job_state(job_id) == "cancelled"


def test_setup_engine_button(data_dir, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    empty = tmp_path / "empty_path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(engine_setup, "find_engine", lambda *args, **kwargs: None)
    _settings(app__auto_sync_on_start=False)
    add_profile("chesscom", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="chesscom:alice")
    client = _client(data_dir)
    page = client.get("/jobs")
    assert page.status_code == 200, page.status_code
    # With no engine found the page offers the download, in the catalogue's words.
    t = i18n.translator(Settings.load().get("ui.language"))
    assert _form_text(page.text, "/jobs/engine") == t("jobs.engine.download")

    _press(client, page.text, "engine")

    rows = _jobs_rows()
    assert [row[1] for row in rows] == ["setup_engine"], rows


def test_auto_sync_on_start(data_dir, tmp_path, monkeypatch):
    _no_network(monkeypatch)

    # On, with one profile: sync, then analyze, for that profile.
    _settings(app__auto_sync_on_start=True)
    profile_id = add_profile("chesscom", "alice")
    _settings(app__auto_sync_on_start=True, profiles__current="chesscom:alice")
    data_dir.mkdir(parents=True, exist_ok=True)
    with TestClient(create_app(data_dir), base_url=BASE_URL):
        rows = _jobs_rows()
    syncs = [row for row in rows if row[1] == "sync"]
    analyses = [row for row in rows if row[1] == "analyze"]
    assert len(syncs) == 1, rows
    assert len(analyses) == 1, rows
    assert syncs[0][2].get("profile_id") == profile_id
    assert analyses[0][2].get("profile_id") == profile_id
    assert syncs[0][0] < analyses[0][0], "analyze was queued before sync"

    # Off, in a fresh data folder with one profile: nothing is queued.
    other = tmp_path / "data_off"
    monkeypatch.setenv("CHESS_COACH_DATA", str(other))
    other.mkdir(parents=True, exist_ok=True)
    _settings(app__auto_sync_on_start=False)
    add_profile("chesscom", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="chesscom:alice")
    with TestClient(create_app(other), base_url=BASE_URL):
        rows = _jobs_rows()
    assert rows == []


def test_recompute_categories_button(data_dir, monkeypatch):
    # Plan 019 final review: a failed `lenses` job is rerun from the page, not a terminal.
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    add_profile("lichess", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="lichess:alice")
    failed = _insert_job("lenses", {}, "failed", finished=True)
    client = _client(data_dir)
    page = client.get("/jobs")
    assert page.status_code == 200, page.status_code
    t = i18n.translator(Settings.load().get("ui.language"))
    assert _form_text(page.text, "/jobs/lenses") == t("jobs.lenses_now")
    advice = t("jobs.next.other", retry=t("jobs.lenses_now"))
    assert advice in page.text.replace("&#34;", '"').replace("&quot;", '"')
    assert t("jobs.engine.download") not in advice

    _press(client, page.text, "lenses")
    _press(client, page.text, "lenses")

    queued = [row for row in _jobs_rows() if row[1] == "lenses" and row[0] != failed]
    assert [(row[2], row[3]) for row in queued] == [({}, "queued")]


def _set_stats(job_id, stats):
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET stats_json = ? WHERE id = ?", (json.dumps(stats), job_id))
        conn.commit()
    finally:
        conn.close()


def _unescaped(html):
    return html.replace("&#34;", '"').replace("&quot;", '"').replace("&#39;", "'").replace("&amp;", "&")


def test_explain_result_line(data_dir, monkeypatch):
    """Plan 025 M4 K6: the explain job's result line, title and next step."""
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    add_profile("lichess", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="lichess:alice")
    stats = {"written": 3, "failed_check": 1, "refused": 0, "errors": 0, "cost_usd": 0.0712, "stopped": None}
    done = _insert_job("explain", {}, "done", finished=True)
    _set_stats(done, stats)
    budget = _insert_job("explain", {}, "done", finished=True)
    _set_stats(budget, {**stats, "written": 2, "stopped": "budget"})
    failed = _insert_job("explain", {}, "failed", finished=True)
    _set_stats(failed, {"cause": "ai_auth"})

    page = _client(data_dir).get("/jobs")
    assert page.status_code == 200, page.status_code
    html = _unescaped(page.text)
    t = i18n.translator(Settings.load().get("ui.language"))

    written = t("jobs.result.explain", written=3, ideas=0, cost="0.07")
    assert written in html
    assert "3" in written and "0.07" in written
    stopped = t("jobs.result.explain_budget", written=2, ideas=0, cost="0.07")
    assert stopped in html and stopped != t("jobs.result.explain", written=2, ideas=0, cost="0.07")
    assert t("jobs.kind.explain") in html
    assert t("jobs.account_gone") not in html

    advice = t("jobs.next.ai_auth", settings=t("nav.settings"), ai_group=t("settings.group.ai"))
    assert advice in html
    assert t("jobs.engine.download") not in advice and t("settings.group.ai") in advice


def test_explain_result_line_counts_ideas(data_dir, monkeypatch):
    """Plan 093 M5: an explain job's result line names the ideas it wrote beside the explanations."""
    _no_network(monkeypatch)
    add_profile("lichess", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="lichess:alice")
    stats = {"written": 3, "reviewed": 0, "ideas": 7, "failed_check": 0, "refused": 0, "errors": 0,
             "cost_usd": 0.0712, "stopped": None}
    _set_stats(_insert_job("explain", {}, "done", finished=True), stats)

    html = _unescaped(_client(data_dir).get("/jobs").text)
    t = i18n.translator(Settings.load().get("ui.language"))
    line = t("jobs.result.explain", written=3, ideas=7, cost="0.07")
    assert line in html
    assert line != t("jobs.result.explain", written=3, ideas=0, cost="0.07")


# ------------------------------------------- plan 029 M6 (K5): notes reviewed

# Assumptions for M6 K5 (kept in one place): an explain job's `stats_json`
# carries `reviewed` (plan 029 M6); the "N notes reviewed" text is checked for
# structure, never for its wording: the same job shown with `reviewed` 0 and
# then with `reviewed` 5 differs only by visible text that holds the number 5,
# while the plan 025 result line stays. The job's times are fixed, so nothing
# else on the page changes between the two requests.


def _visible_words(html):
    """The words of the page's text, scripts, styles and templates removed."""
    text = re.sub(r"<(script|style|template)\b.*?</\1>", " ", html, flags=re.S | re.I)
    return _unescaped(re.sub(r"<[^>]*>", " ", text)).split()


def test_explain_reviewed_line(data_dir, monkeypatch):
    import difflib

    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    add_profile("lichess", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="lichess:alice")
    stats = {"written": 3, "reviewed": 0, "failed_check": 0, "refused": 0, "errors": 0,
             "cost_usd": 0.0312, "stopped": None}
    job_id = _insert_job("explain", {}, "done", finished=True)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE jobs SET created_at = ?, started_at = ?, heartbeat_at = ?, finished_at = ? WHERE id = ?",
            ("2026-12-01 10:00:00", "2026-12-01 10:00:00", "2026-12-01 10:01:00", "2026-12-01 10:01:00", job_id))
        conn.commit()
    finally:
        conn.close()
    client = _client(data_dir)
    t = i18n.translator(Settings.load().get("ui.language"))
    result_line = t("jobs.result.explain", written=3, ideas=0, cost="0.03")

    _set_stats(job_id, stats)
    none_page = client.get("/jobs")
    assert none_page.status_code == 200, none_page.status_code
    assert result_line in _unescaped(none_page.text)

    _set_stats(job_id, {**stats, "reviewed": 5})
    some_page = client.get("/jobs")
    assert some_page.status_code == 200, some_page.status_code
    assert result_line in _unescaped(some_page.text)

    before = _visible_words(none_page.text)
    after = _visible_words(some_page.text)
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    added = [word for tag, _i1, _i2, j1, j2 in matcher.get_opcodes() if tag in ("insert", "replace")
             for word in after[j1:j2]]
    assert added, "the page reads the same with 5 notes reviewed as with none"
    assert any("5" in word for word in added), added


# ------------------------------------------- plan 073 M6: the app update job on the Jobs page (AC-15)


def test_update_app_job_texts(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    done = _insert_job("update_app", {}, "done", finished=True)
    _set_stats(done, {"installer": "ChessCoach-Setup-7.8.9.exe", "sha256": "0" * 64, "version": "7.8.9"})
    failed = _insert_job("update_app", {}, "failed", finished=True)
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET message = ? WHERE id = ?", ("the downloaded file does not match", failed))
        conn.commit()
    finally:
        conn.close()
    _set_stats(failed, {"cause": "other"})

    page = _client(data_dir).get("/jobs")

    assert page.status_code == 200, page.status_code
    html = _unescaped(page.text)
    t = i18n.translator(Settings.load().get("ui.language"))
    assert t("jobs.kind.update_app") in html
    assert t("jobs.account_gone") not in html
    result = t("jobs.result.update_app", version="7.8.9")
    assert result in html and "7.8.9" in result

    elements = _tree(page.text)
    links = [e for e in elements if e["tag"] == "a" and e["attrs"].get("href") == "/settings#group-app"]
    assert len(links) == 1
    advice = _unescaped(" ".join("".join(links[0]["text"]).split()))
    assert advice
    assert t("jobs.engine.download") not in advice


def test_update_app_running_text(data_dir, monkeypatch):
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False)
    _insert_job("update_app", {}, "running", done=10, total=100, owner_pid=os.getpid())

    page = _client(data_dir).get("/jobs")

    assert page.status_code == 200
    t = i18n.translator(Settings.load().get("ui.language"))
    assert t("jobs.running.update_app") in _unescaped(page.text)
    assert t("jobs.kind.update_app") in _unescaped(page.text)


# ------------------------------------------------- plan 088 M5: the job line spinner (AC-28)


def _jobline_spinners(html):
    """The elements of the job line whose class holds `spinner`, each with its text."""
    elements = _tree(html)
    line = [i for i, el in enumerate(elements) if el["attrs"].get("id") == "jobline"]
    assert len(line) == 1, html[:300]

    def inside(index):
        parent = elements[index]["parent"]
        while parent is not None:
            if parent == line[0]:
                return True
            parent = elements[parent]["parent"]
        return False

    return [" ".join("".join(el["text"]).split()) for i, el in enumerate(elements)
            if inside(i) and "spinner" in el["attrs"].get("class", "").split()]


def test_jobline_spinner_while_engine_job_runs(data_dir, monkeypatch):
    """AC-28: a spinning icon in the header job line while an analyze, lenses or drills job runs; none for
    another kind, a queued job or no job."""
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False, ui__language="en")
    profile_id = add_profile("chesscom", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="chesscom:alice")
    client = _client(data_dir)
    label = i18n.translator("en")("common.working")

    assert _jobline_spinners(client.get("/jobs/line").text) == []

    def only(kind, state):
        conn = db.connect()
        try:
            conn.execute("DELETE FROM jobs")
            conn.commit()
        finally:
            conn.close()
        _insert_job(kind, {"profile_id": profile_id}, state, 1, 4, os.getpid() if state == "running" else None)
        return _jobline_spinners(client.get("/jobs/line").text)

    for kind in ("analyze", "lenses", "drills"):
        assert only(kind, "running") == [label], kind
    for kind in ("sync", "explain"):
        assert only(kind, "running") == [], kind
    assert only("analyze", "queued") == []


# ------------------------------------------------- plan 099: the job line follows its job without a redraw


def _jobline_seen(html):
    """The `seen` signature the job line's hidden poll sends (its `hx-vals`), or None with no poll."""
    polls = [el["attrs"] for el in _tree(html) if el["attrs"].get("id") == "jobline-poll"]
    assert len(polls) <= 1, polls
    return json.loads(polls[0]["hx-vals"])["seen"] if polls else None


def _set_job(job_id, **values):
    conn = db.connect()
    try:
        for column, value in values.items():
            conn.execute(f"UPDATE jobs SET {column} = ? WHERE id = ?", (value, job_id))
        conn.commit()
    finally:
        conn.close()


def test_jobline_poll_sends_only_what_changed(data_dir, monkeypatch):
    """Plan 099 AC-08: the job line poll answers 204 when nothing changed; for the same running job it sends
    `HX-Reswap: none`, the text out of band, the bar only when done/total changed, the poll with the new
    signature and no spinner; a changed job or kind, or no job left, redraws the whole line; without `seen`
    the whole line comes as before."""
    _no_network(monkeypatch)
    _settings(app__auto_sync_on_start=False, ui__language="pl")
    profile_id = add_profile("chesscom", "alice")
    _settings(app__auto_sync_on_start=False, profiles__current="chesscom:alice")
    client = _client(data_dir)
    job_id = _insert_job("analyze", {"profile_id": profile_id}, "running", 2, 4, os.getpid())

    whole = client.get("/jobs/line")
    assert whole.status_code == 200
    assert len([el for el in _tree(whole.text) if el["attrs"].get("id") == "jobline"]) == 1
    assert len(_jobline_spinners(whole.text)) == 1
    seen = _jobline_seen(whole.text)
    assert seen

    unchanged = client.get("/jobs/line", params={"seen": seen})
    assert unchanged.status_code == 204
    assert unchanged.content == b""

    # The same job moves on: text and bar out of band, the poll renewed, the spinner left alone.
    _set_job(job_id, done=3)
    moved = client.get("/jobs/line", params={"seen": seen})
    assert moved.status_code == 200
    assert moved.headers.get("HX-Reswap") == "none"
    assert "HX-Retarget" not in moved.headers
    elements = _tree(moved.text)
    ids = [el["attrs"].get("id") for el in elements if el["attrs"].get("id")]
    assert sorted(ids) == ["jobline-bar", "jobline-poll", "jobline-text"], ids
    text = [el for el in elements if el["attrs"].get("id") == "jobline-text"][0]
    assert text["attrs"].get("hx-swap-oob")
    assert re.search(r"(?<!\d)3 z 4(?!\d)", " ".join("".join(text["text"]).split()))
    bar = [el for el in elements if el["attrs"].get("id") == "jobline-bar"][0]["attrs"]
    assert bar.get("hx-swap-oob") and bar.get("value") == "3" and bar.get("max") == "4"
    assert not any("spinner" in el["attrs"].get("class", "").split() for el in elements)
    renewed = _jobline_seen(moved.text)
    assert renewed and renewed != seen
    assert client.get("/jobs/line", params={"seen": renewed}).status_code == 204

    # Only the queue behind it changed: the text and the poll, not the bar.
    _insert_job("lenses", {}, "queued")
    queued = client.get("/jobs/line", params={"seen": renewed})
    assert queued.status_code == 200
    assert queued.headers.get("HX-Reswap") == "none"
    ids = [el["attrs"].get("id") for el in _tree(queued.text) if el["attrs"].get("id")]
    assert sorted(ids) == ["jobline-poll", "jobline-text"], ids
    renewed = _jobline_seen(queued.text)

    # Another job: the whole line, retargeted.
    _set_job(job_id, state="done", finished_at=_now_text())
    other = _insert_job("drills", {"profile_id": profile_id}, "running", 0, 2, os.getpid())
    redrawn = client.get("/jobs/line", params={"seen": renewed})
    assert redrawn.status_code == 200
    assert redrawn.headers.get("HX-Retarget") == "#jobline"
    assert redrawn.headers.get("HX-Reswap") == "outerHTML"
    assert len([el for el in _tree(redrawn.text) if el["attrs"].get("id") == "jobline"]) == 1
    renewed = _jobline_seen(redrawn.text)

    # No job left: the whole line, retargeted, with no poll.
    _set_job(other, state="done", finished_at=_now_text())
    conn = db.connect()
    try:
        conn.execute("DELETE FROM jobs WHERE state = 'queued'")
        conn.commit()
    finally:
        conn.close()
    ended = client.get("/jobs/line", params={"seen": renewed})
    assert ended.status_code == 200
    assert ended.headers.get("HX-Retarget") == "#jobline"
    assert ended.headers.get("HX-Reswap") == "outerHTML"
    assert _jobline_seen(ended.text) is None
