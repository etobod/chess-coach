"""Plan 073 (AC-27): the Settings › App Version row's status poll in a real browser.

The pages are the app's own `/settings` and `/settings/app/status` answers, rendered in this process for a frozen
build (a `coach serve` subprocess cannot be frozen) and served at the running site's address, so htmx and the
stylesheets come from `coach serve`. When the `update_app` job ends, the poll must keep the unsaved edit of an App
field, and the Install button the row gains must post its own form.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone

from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db, jobs, updates
from chess_coach.web.app import create_app

BASE_URL = "http://127.0.0.1:8765"
WAIT_MS = 15000
UNSAVED_REPO = "someone/fork-of-chess-coach"


def _higher_version():
    parts = chess_coach.__version__.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def _store_update(latest, **extra):
    asset = f"https://github.com/etobod/chess-coach/releases/download/v{latest}/ChessCoach-Setup-{latest}.exe"
    record = {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "latest": latest,
              "url": None, "asset": asset, "sha_asset": asset.rsplit("/", 1)[0] + "/SHA256SUMS.txt"}
    record.update(extra)
    updates.state_path().parent.mkdir(parents=True, exist_ok=True)
    updates.state_path().write_text(json.dumps(record), encoding="utf-8")


def _verified_installer(version):
    name = f"ChessCoach-Setup-{version}.exe"
    body = b"MZ verified installer"
    updates.updates_dir().mkdir(parents=True, exist_ok=True)
    (updates.updates_dir() / name).write_bytes(body)
    _store_update(version, installer=name, sha256=hashlib.sha256(body).hexdigest(), version=version)


def test_poll_keeps_unsaved_edit_and_install_button_posts(page, site, tmp_path, monkeypatch):
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    version = _higher_version()
    _store_update(version)
    client = TestClient(create_app(folder), base_url=BASE_URL)
    conn = db.connect()
    try:
        job_id = jobs.queue("update_app", {"version": version}, conn)
        conn.execute("UPDATE jobs SET state = 'running', done = 10, total = 100, owner_pid = ? WHERE id = ?",
                     (os.getpid(), job_id))
        conn.commit()
    finally:
        conn.close()
    poll_headers = {"HX-Request": "true"}
    settings_html = client.get("/settings").text
    running = client.get("/settings/app/status", headers=poll_headers)
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done', finished_at = datetime('now') WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()
    _verified_installer(version)
    ended = client.get("/settings/app/status", headers=poll_headers)

    base = site.address.rstrip("/")
    answer = {"status": running}
    posts = []
    page.route(f"{base}/settings", lambda route: route.fulfill(status=200, content_type="text/html",
                                                               body=settings_html))

    def status(route):
        # The app's own answer, its htmx headers (HX-Retarget, HX-Reswap, ...) included.
        headers = {name: value for name, value in answer["status"].headers.items()
                   if name.lower() not in ("content-length", "content-encoding", "transfer-encoding")}
        route.fulfill(status=answer["status"].status_code, headers=headers, body=answer["status"].text)

    page.route(f"{base}/settings/app/status", status)

    def install(route):
        posts.append((route.request.method, route.request.post_data or ""))
        route.fulfill(status=200, content_type="text/html", body='<section id="group-app"></section>')

    page.route(f"{base}/settings/app/install", install)
    page.goto(f"{base}/settings")
    page.wait_for_selector("#group-app-version .update-row__progress", timeout=WAIT_MS)

    # The update source is a technical field: it sits in the App section's closed Advanced fold (B-09).
    page.locator("#group-app .settings-group__advanced > summary").click()
    field = page.locator('[name="app.update_repo"]')
    field.fill(UNSAVED_REPO)
    answer["status"] = ended
    button = page.locator('#group-app-version button[form="group-app-version-install"]')
    button.wait_for(state="visible", timeout=WAIT_MS)

    assert page.locator("#group-app-version .update-row__progress").count() == 0
    assert field.input_value() == UNSAVED_REPO
    assert page.locator("#group-app-version").count() == 1
    assert page.locator("#group-app-version-forms").count() == 1
    assert page.locator("#group-app-version-forms form#group-app-version-install").count() == 1

    with page.expect_request(f"{base}/settings/app/install", timeout=WAIT_MS):
        button.click()

    assert len(posts) == 1
    method, body = posts[0]
    assert method == "POST"
    assert "csrf_token=" in body
