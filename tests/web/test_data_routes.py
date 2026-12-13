"""Plan 054 M5, M6: the backup and export downloads and the reset page (AC-13 to AC-18, AC-23 to AC-25, AC-27, AC-29, AC-30, AC-32).
Plan 058: a dropped download released on a thread holding the lock, the "busy" answers (AC-02, AC-04)."""

import asyncio
import datetime as dt
import gc
import io
import json
import threading
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import chess
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from chess_coach import backup, db, exports, repertoire
from chess_coach.i18n import t
from chess_coach.launcher import autostart
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 054 M5/M6 fixes the routes):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765 (as in test_security.py);
# - the CSRF token is the hidden `csrf_token` input of the page; a POST carries it as `csrf_token` and in the
#   `X-CSRF-Token` header;
# - accounts are inserted straight into the `profiles` table, so no account check reaches the network.

BASE_URL = "http://127.0.0.1:8765"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
KINDS = {"anki": ("text/plain", "txt"), "pgn": ("application/x-chess-pgn", "pgn"),
         "csv": ("text/csv", "csv"), "json": ("application/json", "json")}
DELETED_KEYS = ("accounts", "games", "notes", "drills", "settings", "repertoire")
KEPT_KEYS = ("engine", "ai_spend", "remote")


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {k: (v if v is not None else "") for k, v in attrs}))

    def handle_data(self, data):
        self.text.append(data)


def _parse(html):
    parser = _Tags()
    parser.feed(html)
    parser.close()
    return parser


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _token(client):
    page = client.get("/settings/reset")
    assert page.status_code == 200
    for tag, attrs in _parse(page.text).tags:
        if tag == "input" and attrs.get("name") == "csrf_token" and attrs.get("value"):
            return attrs["value"]
    raise AssertionError("no CSRF token on the reset page")


def _post(client, url, token, data=None, **kwargs):
    return client.post(url, data={**(data or {}), "csrf_token": token}, headers={"X-CSRF-Token": token},
                       follow_redirects=False, **kwargs)


def _account(source, username, current=True):
    """One account with one analysed game holding a rated move, a mistakes row, a note and a drill."""
    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES (?, ?)",
                                  (source, username)).lastrowid
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, url, played_at, color, result, time_class, pgn,"
            " analyzed_at, analysis_engine_key) VALUES (?, ?, 'https://lichess.org/abc', '2026-12-01T12:00:00Z',"
            " 'white', 'loss', 'rapid', ?, '2026-12-02T00:00:00Z', 'e')",
            (profile_id, f"{username}-1", (FIXTURES / "blunder_game.pgn").read_text(encoding="utf-8"))).lastrowid
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, best_move_uci, win_drop, quality)"
            " VALUES (?, 1, 'white', 'e4', 'e2e4', ?, 'd2d4', 30.0, 'blunder')", (game_id, chess.STARTING_FEN))
        conn.execute("INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                     " VALUES (?, 1, 'tactics', 'hasty_move', 'blunder', '{}')", (game_id,))
        conn.execute("INSERT INTO notes (game_id, ply, text) VALUES (?, 1, 'a note')", (game_id,))
        conn.execute("INSERT INTO drills (game_id, ply, fen, best_move_uci, due_on, source)"
                     " VALUES (?, 1, ?, 'd2d4', '2026-12-01', 'auto')", (game_id, chess.STARTING_FEN))
        conn.commit()
    finally:
        conn.close()
    if current:
        settings = Settings.load()
        settings.set("profiles.current", f"{source}:{username}")
        settings.save()
    return profile_id


def _files(folder):
    # `data.lock` is the permanent data lock a backup and a reset take (plan 058), not a temporary file.
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file() and p.name != backup.DATA_LOCK)


def _count(table):
    conn = db.connect()
    try:
        return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        conn.close()


def _queue_job(state="queued"):
    conn = db.connect()
    try:
        conn.execute("INSERT INTO jobs (kind, state) VALUES ('sync', ?)", (state,))
        conn.commit()
    finally:
        conn.close()


def _today():
    return dt.date.today().isoformat()


# ------------------------------------------------------------ AC-13


def test_backup_download(data_dir):
    _account("lichess", "alice")
    client = _client(data_dir)
    token = _token(client)
    before = _files(data_dir)

    response = _post(client, "/data/backup", token)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == f'attachment; filename="chess-coach-backup-{_today()}.zip"'
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert sorted(archive.namelist()) == ["coach.sqlite3", "manifest.json", "settings.json"]
        assert json.loads(archive.read("manifest.json"))["app"] == "chess-coach"
    assert _files(data_dir) == before


# ------------------------------------------------------------ AC-14


def test_export_downloads(data_dir):
    _account("chesscom", "other", current=False)
    profile_id = _account("lichess", "we.ird nick!")
    client = _client(data_dir)
    token = _token(client)

    for kind, (media_type, extension) in KINDS.items():
        response = _post(client, f"/data/export/{kind}", token)

        assert response.status_code == 200, kind
        assert response.headers["content-type"] == f"{media_type}; charset=utf-8"
        assert response.headers["content-disposition"] == (
            f'attachment; filename="chess-coach-{kind}-lichess-we_ird_nick_-{_today()}.{extension}"')
        conn = db.connect()
        try:
            expected = exports.KINDS[kind].render(conn, profile_id, Settings.load())
        finally:
            conn.close()
        body = response.content.decode("utf-8")
        if kind == "json":
            served, wanted = json.loads(body), json.loads(expected)
            served.pop("exported_at"), wanted.pop("exported_at")
            assert served == wanted
            assert served["profile"] == {"source": "lichess", "username": "we.ird nick!"}
        else:
            assert body == expected, kind
        assert "other-1" not in body

    assert _post(client, "/data/export/docx", token).status_code == 404


# ------------------------------------------------------------ AC-15


def test_downloads_without_account(data_dir):
    client = _client(data_dir)
    token = _token(client)

    for kind in KINDS:
        assert _post(client, f"/data/export/{kind}", token).status_code == 409, kind
    response = _post(client, "/data/backup", token)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"


# ------------------------------------------------------------ AC-16


def test_data_posts_need_token_and_local_host(data_dir):
    _account("lichess", "alice")
    client = _client(data_dir)
    token = _token(client)

    for url, data in (("/data/backup", {}), ("/data/export/csv", {}), ("/settings/reset", {"confirm": "true"})):
        refused = client.post(url, data=data, follow_redirects=False)
        assert refused.status_code == 403, url
        foreign = client.post(url, data={**data, "csrf_token": token}, follow_redirects=False,
                              headers={"X-CSRF-Token": token, "Host": "evil.example"})
        assert foreign.status_code == 403, url
    assert _count("profiles") == 1 and _count("games") == 1


# ------------------------------------------------------------ AC-17


def test_reset_page(data_dir):
    _account("lichess", "alice")
    client = _client(data_dir)

    page = client.get("/settings/reset")

    assert page.status_code == 200
    parsed = _parse(page.text)
    text = " ".join("".join(parsed.text).split())
    for key in DELETED_KEYS:
        assert t(f"settings.reset.deleted.{key}") in text, key
    for key in KEPT_KEYS:
        assert t(f"settings.reset.kept.{key}") in text, key
    forms = [attrs.get("action") for tag, attrs in parsed.tags if tag == "form"]
    assert "/data/backup" in forms and "/settings/reset" in forms
    assert all(attrs.get("method", "").lower() == "post" for tag, attrs in parsed.tags
               if tag == "form" and attrs.get("action") in ("/data/backup", "/settings/reset"))
    assert [attrs.get("type") for tag, attrs in parsed.tags
            if tag == "input" and attrs.get("name") == "confirm"] == ["checkbox"]
    assert any(tag == "button" and "button--danger" in attrs.get("class", "").split()
               and attrs.get("type", "submit") == "submit" for tag, attrs in parsed.tags)
    assert sum(1 for tag, attrs in parsed.tags if tag == "input" and attrs.get("name") == "csrf_token") >= 2


# ------------------------------------------------------------ AC-18


def _has_error(html, link=None):
    parsed = _parse(html)
    errors = [attrs for tag, attrs in parsed.tags
              if "field__error" in attrs.get("class", "").split() or attrs.get("role") == "alert"]
    if link is not None:
        return bool(errors) and any(tag == "a" and attrs.get("href") == link for tag, attrs in parsed.tags)
    return bool(errors)


def test_reset_without_confirm(data_dir):
    _account("lichess", "alice")
    client = _client(data_dir)
    token = _token(client)

    response = _post(client, "/settings/reset", token)

    assert response.status_code == 400
    assert _has_error(response.text)
    assert _count("profiles") == 1 and _count("games") == 1
    assert Settings.load().get("profiles.current") == "lichess:alice"


@pytest.mark.parametrize("job_state", ["queued", "running"])
def test_reset_refused_with_job(data_dir, job_state):
    _account("lichess", "alice")
    client = _client(data_dir)
    token = _token(client)
    _queue_job(job_state)

    response = _post(client, "/settings/reset", token, {"confirm": "true"})

    assert response.status_code == 409
    assert _has_error(response.text, link="/jobs")
    assert _count("profiles") == 1 and _count("games") == 1
    assert Settings.load().get("profiles.current") == "lichess:alice"


def test_reset_confirmed(data_dir):
    _account("lichess", "alice")
    repertoire.save("white", (FIXTURES / "repertoire_white.pgn").read_bytes())
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("ai.api_key", "sk-ant-test-Reset0123456789")
    settings.save()
    engine = data_dir / "engine" / "stockfish.exe"
    engine.parent.mkdir(parents=True, exist_ok=True)
    engine.write_bytes(b"engine")
    client = _client(data_dir)
    token = _token(client)

    response = _post(client, "/settings/reset", token, {"confirm": "true"})

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    for table in ("profiles", "games", "moves", "mistakes", "notes", "drills"):
        assert _count(table) == 0, table
    assert Settings.load().as_dict() == Settings().as_dict()
    assert not repertoire.path("white").exists()
    assert engine.read_bytes() == b"engine"
    home = client.get("/", follow_redirects=False)
    assert home.status_code in (302, 303, 307)
    assert home.headers["location"].endswith("/welcome")


# ------------------------------------------------------------ AC-23


def test_reset_while_database_locked(data_dir):
    _account("lichess", "alice")
    client = TestClient(create_app(data_dir), base_url=BASE_URL, raise_server_exceptions=False)
    token = _token(client)
    locker = db.connect()
    try:
        # Another connection holds the write lock for longer than the reset's busy timeout.
        locker.execute("BEGIN IMMEDIATE")

        response = _post(client, "/settings/reset", token, {"confirm": "true"})
    finally:
        locker.rollback()
        locker.close()

    assert response.status_code == 409
    assert _has_error(response.text, link="/jobs")
    assert _count("profiles") == 1 and _count("games") == 1
    assert Settings.load().get("profiles.current") == "lichess:alice"


# ------------------------------------------------------------ AC-24


def test_backup_deletes_leftover_downloads(data_dir):
    client = _client(data_dir)
    token = _token(client)
    before = _files(data_dir)
    leftover = data_dir / "download-earlier.zip"
    leftover.write_bytes(b"a backup whose sending failed")

    response = _post(client, "/data/backup", token)

    assert response.status_code == 200
    assert not leftover.exists()
    assert list(data_dir.glob("download-*.zip")) == []
    assert _files(data_dir) == before


# ------------------------------------------------------------ AC-25


def test_backup_keeps_download_not_yet_sent(data_dir, monkeypatch):
    client = _client(data_dir)
    token = _token(client)
    real_write = backup.write_backup
    seen = {}

    def write_then_second_request(target):
        manifest = real_write(target)
        if "first" not in seen:
            # The first download is written and not yet sent when a second backup is made.
            seen["first"] = Path(target)
            seen["second"] = _post(client, "/data/backup", token)
            seen["first_after_second"] = Path(target).is_file()
        return manifest

    monkeypatch.setattr(backup, "write_backup", write_then_second_request)

    first = _post(client, "/data/backup", token)

    assert seen["second"].status_code == 200
    assert seen["first_after_second"] is True
    assert first.status_code == 200
    with zipfile.ZipFile(io.BytesIO(first.content)) as archive:
        assert sorted(archive.namelist()) == ["coach.sqlite3", "manifest.json", "settings.json"]
    assert list(data_dir.glob("download-*.zip")) == []


# ------------------------------------------------------------ AC-27


def test_reset_reports_files_it_could_not_delete(data_dir, monkeypatch):
    _account("lichess", "alice")
    repertoire.save("white", (FIXTURES / "repertoire_white.pgn").read_bytes())
    client = TestClient(create_app(data_dir), base_url=BASE_URL, raise_server_exceptions=False)
    token = _token(client)
    locked = {"settings.json", "white.pgn"}
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name in locked:
            raise PermissionError(13, "The file is in use", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    response = _post(client, "/settings/reset", token, {"confirm": "true"})

    assert response.status_code < 500
    parsed = _parse(response.text)
    alerts = [attrs for tag, attrs in parsed.tags if attrs.get("role") == "alert"]
    assert alerts, "the page reports no error"
    text = "".join(parsed.text)
    assert "settings.json" in text
    assert "white.pgn" in text
    assert _count("profiles") == 0 and _count("games") == 0


# ------------------------------------------------------------ AC-29


def test_reset_during_backup_download(data_dir, monkeypatch):
    _account("lichess", "alice")
    client = _client(data_dir)
    token = _token(client)
    real_write = backup.write_backup
    seen = {}

    def write_then_reset(target):
        manifest = real_write(target)
        if "reset" not in seen:
            # The download is written and not yet sent when the player confirms a reset.
            seen["reset"] = _post(client, "/settings/reset", token, {"confirm": "true"})
            seen["file_after_reset"] = Path(target).is_file()
        return manifest

    monkeypatch.setattr(backup, "write_backup", write_then_reset)

    download = _post(client, "/data/backup", token)

    assert seen["reset"].status_code == 303
    assert seen["reset"].headers["location"] == "/"
    assert seen["file_after_reset"] is True
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert sorted(archive.namelist()) == ["coach.sqlite3", "manifest.json", "settings.json"]
    assert _count("profiles") == 0
    assert list(data_dir.glob("download-*.zip")) == []


# ------------------------------------------------------------ AC-30


def test_reset_reports_login_entry_apart_from_files(data_dir, monkeypatch):
    _account("lichess", "alice")
    settings = Settings.load()
    settings.set("app.start_with_windows", True)
    settings.save()
    client = TestClient(create_app(data_dir), base_url=BASE_URL, raise_server_exceptions=False)
    token = _token(client)

    def refuse(enabled, **kwargs):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(autostart, "apply", refuse)

    response = _post(client, "/settings/reset", token, {"confirm": "true"})

    assert response.status_code < 500
    parsed = _parse(response.text)
    assert [attrs for tag, attrs in parsed.tags if attrs.get("role") == "alert"], "the page reports no error"
    text = " ".join("".join(parsed.text).split())
    assert t("settings.reset.left.autostart") in text
    files_message_start = t("settings.reset.left.error", files="\x00").split("\x00")[0]
    assert files_message_start not in text
    assert _count("profiles") == 0


# ------------------------------------------------------------ AC-32


def _backup_endpoint(app):
    return next(route.endpoint for route in app.routes
                if getattr(route, "path", None) == "/data/backup" and "POST" in getattr(route, "methods", ()))


def _request():
    return Request({"type": "http", "method": "POST", "path": "/data/backup", "headers": [], "query_string": b""})


def test_cancelled_backup_download_leaves_no_zip_for_reset(data_dir, monkeypatch):
    _account("lichess", "alice")
    data_dir.mkdir(parents=True, exist_ok=True)
    endpoint = _backup_endpoint(create_app(data_dir))
    real_write = backup.write_backup
    written = threading.Event()
    go_on = threading.Event()

    def slow_write(target):
        manifest = real_write(target)
        written.set()
        go_on.wait(timeout=30)
        return manifest

    monkeypatch.setattr(backup, "write_backup", slow_write)

    async def cancelled_while_writing():
        task = asyncio.ensure_future(endpoint(_request()))
        while not written.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancelled_while_writing())
    monkeypatch.setattr(backup, "write_backup", real_write)

    async def answered_never_sent():
        response = await endpoint(_request())
        assert list(data_dir.glob("download-*.zip")), "the download was not written to the data folder"
        # The request is cancelled before sending starts: the response is dropped unsent.
        del response
        gc.collect()

    asyncio.run(answered_never_sent())

    left = backup.reset_all()

    assert list(data_dir.glob("download-*.zip")) == []
    assert left.files == []


# ------------------------------------------------------------ plan 058 AC-02


def test_dropped_download_collected_in_thread_holding_in_use_lock(data_dir, monkeypatch):
    _account("lichess", "alice")
    endpoint = _backup_endpoint(create_app(data_dir))
    # A lock of this test's own, so a release that hangs leaves the module's lock free for the next tests.
    monkeypatch.setattr(backup, "_in_use_lock", threading.Lock())

    for sweep in ("start_download", "reset_all"):
        responses = [asyncio.run(endpoint(_request()))]
        path = Path(responses[0].path)
        assert path.is_file(), sweep

        def drop_and_collect():
            responses.clear()
            gc.collect()

        thread = threading.Thread(target=lambda: _holding_in_use_lock(drop_and_collect), daemon=True)
        thread.start()
        thread.join(timeout=10)

        assert not thread.is_alive(), f"{sweep}: collecting the response waited on the lock its thread holds"
        assert not path.exists(), sweep
        path.write_bytes(b"a file left with the released name")
        if sweep == "start_download":
            later = backup.start_download()
            assert not path.exists(), "the next download's sweep still counts the released file as in use"
            backup.release(later)
        else:
            left = backup.reset_all()
            assert not path.exists(), "the reset's sweep still counts the released file as in use"
            assert left.files == []


def _holding_in_use_lock(call):
    with backup._in_use_lock:
        call()


# ------------------------------------------------------------ plan 058 AC-04


class _Alerts(HTMLParser):
    """The text of every `role="alert"` paragraph with the action of the form it stands in."""

    def __init__(self):
        super().__init__()
        self.form = None
        self.current = None
        self.alerts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.form = attrs.get("action")
        elif tag == "p" and attrs.get("role") == "alert":
            self.current = []

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None
        elif tag == "p" and self.current is not None:
            self.alerts.append((self.form, " ".join("".join(self.current).split())))
            self.current = None

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)


def _alerts(html):
    parser = _Alerts()
    parser.feed(html)
    parser.close()
    return parser.alerts


@pytest.mark.parametrize("language", ["en", "pl"])
def test_reset_and_backup_busy_when_data_lock_held_too_long(data_dir, other_process_lock, language):
    _account("lichess", "alice")
    settings = Settings.load()
    settings.set("ui.language", language)
    settings.set("app.data_lock_seconds", 1)
    settings.save()
    client = TestClient(create_app(data_dir), base_url=BASE_URL, raise_server_exceptions=False)
    token = _token(client)
    busy = t("settings.reset.busy.error", language)
    other_process_lock(data_dir)

    reset = _post(client, "/settings/reset", token, {"confirm": "true"})
    download = _post(client, "/data/backup", token)

    assert reset.status_code == 409
    assert _alerts(reset.text) == [("/settings/reset", busy)]
    assert download.status_code == 409
    assert _alerts(download.text) == [("/data/backup", busy)]
    assert _count("profiles") == 1 and _count("games") == 1
    assert Settings.load().get("profiles.current") == "lichess:alice"


# ------------------------------------------------------------ plan 077: the restore page and its route

RESTORE_REPLACED_KEYS = ("accounts", "games", "notes", "drills", "settings", "repertoire")
RESTORE_KEPT_KEYS = ("api_key", "engine", "autostart", "port", "update_repo", "ai_spend")
RESTORE_KEY = "sk-ant-test-Restore0123456789"


class _Forms(HTMLParser):
    """Each form by its action: its attributes and the tags inside it."""

    def __init__(self):
        super().__init__()
        self.forms = {}
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self.current = attrs.get("action")
            self.forms[self.current] = {"attrs": attrs, "tags": []}
        elif self.current is not None:
            self.forms[self.current]["tags"].append((tag, attrs))

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


def _forms(html):
    parser = _Forms()
    parser.feed(html)
    parser.close()
    return parser.forms


def _backup_bytes(tmp_path, name="chess-coach-backup.zip"):
    target = tmp_path / name
    backup.write_backup(target)
    return target.read_bytes()


def _zip_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _with_entries(content, **changes):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    entries.update({name.replace("__", "."): value for name, value in changes.items()})
    return _zip_bytes(entries)


def _restore(client, token, content=None, confirm=True, headers=None):
    data = {"csrf_token": token, **({"confirm": "true"} if confirm else {})}
    files = {"file": ("chess-coach-backup.zip", content, "application/zip")} if content is not None else None
    return client.post("/settings/restore", data=data, files=files, follow_redirects=False,
                       headers={"X-CSRF-Token": token, **(headers or {})})


def _restore_client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL, raise_server_exceptions=False)


def _restore_setup(data_dir, tmp_path):
    """A backup holding lichess:alice; the data folder then gains chesscom:bob as the current account."""
    _account("lichess", "alice")
    content = _backup_bytes(tmp_path)
    _account("chesscom", "bob")
    return content


def _unchanged():
    assert _count("profiles") == 2 and _count("games") == 2
    assert Settings.load().get("profiles.current") == "chesscom:bob"


def _restored():
    conn = db.connect()
    try:
        assert conn.execute("SELECT source, username FROM profiles").fetchall() == [("lichess", "alice")]
    finally:
        conn.close()
    assert Settings.load().get("profiles.current") == "lichess:alice"


# ------------------------------------------------------------ plan 077 AC-13


def test_restore_page(data_dir):
    _account("lichess", "alice")
    client = _client(data_dir)

    page = client.get("/settings/restore")

    assert page.status_code == 200
    parsed = _parse(page.text)
    text = " ".join("".join(parsed.text).split())
    for key in RESTORE_REPLACED_KEYS:
        assert t(f"settings.restore.replaced.{key}") in text, key
    for key in RESTORE_KEPT_KEYS:
        assert t(f"settings.restore.kept.{key}") in text, key
    forms = _forms(page.text)
    assert forms["/data/backup"]["attrs"].get("method", "").lower() == "post"
    restore = forms["/settings/restore"]
    assert restore["attrs"].get("method", "").lower() == "post"
    assert restore["attrs"].get("enctype") == "multipart/form-data"
    assert not any(name.startswith("hx-") for name in restore["attrs"])
    tags = restore["tags"]
    assert len([1 for tag, attrs in tags if tag == "input" and attrs.get("name") == "csrf_token"
                and attrs.get("value")]) == 1
    files = [attrs for tag, attrs in tags if tag == "input" and attrs.get("name") == "file"]
    assert len(files) == 1 and files[0].get("type") == "file"
    assert ".zip" in files[0].get("accept", "").split(",")
    confirms = [attrs for tag, attrs in tags if tag == "input" and attrs.get("name") == "confirm"]
    assert len(confirms) == 1 and confirms[0].get("type") == "checkbox" and "required" in confirms[0]
    assert any(tag == "button" and "button--danger" in attrs.get("class", "").split()
               and attrs.get("type", "submit") == "submit" for tag, attrs in tags)


# ------------------------------------------------------------ plan 077 AC-14


def test_restore_without_file_or_confirm(data_dir, tmp_path):
    content = _restore_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)

    for case, response in (("no file", _restore(client, token)),
                           ("empty file", _restore(client, token, b"")),
                           ("no confirm", _restore(client, token, content, confirm=False))):
        assert response.status_code == 400, case
        assert [form for form, _ in _alerts(response.text)] == ["/settings/restore"], case
        _unchanged()


def test_restore_upload_too_large(data_dir, tmp_path):
    _restore_setup(data_dir, tmp_path)
    settings = Settings.load()
    settings.set("app.restore_max_mb", 1)
    settings.save()
    client = _restore_client(data_dir)
    token = _token(client)

    response = _restore(client, token, b"x" * (1024 * 1024 + 1))

    assert response.status_code == 400
    assert _alerts(response.text) == [("/settings/restore", t("settings.restore.too_large.error", limit=1))]
    _unchanged()
    assert list(data_dir.glob("upload-*")) == []


def _newest():
    return max(number for number, _ in db.migrations())


def _refused_upload(reason, content):
    if reason == "not_backup":
        return b"this file is not a zip archive"
    if reason == "newer":
        manifest = json.loads(zipfile.ZipFile(io.BytesIO(content)).read("manifest.json"))
        return _with_entries(content, manifest__json=json.dumps({**manifest, "schema_version": _newest() + 1}))
    if reason == "damaged":
        return _with_entries(content, coach__sqlite3=b"not a database file " * 300)
    return content


@pytest.mark.parametrize("reason", ["not_backup", "newer", "damaged", "settings"])
def test_restore_refused_backup(data_dir, tmp_path, reason):
    content = _restore_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    if reason == "settings":
        # A folder in place of the local settings file: it cannot be read.
        before = Settings.load().as_dict()
        (data_dir / "settings.json").unlink()
        (data_dir / "settings.json").mkdir()

    response = _restore(client, token, _refused_upload(reason, content))

    assert response.status_code == 400
    assert _alerts(response.text) == [("/settings/restore", t(f"settings.restore.{reason}.error"))]
    assert _count("profiles") == 2 and _count("games") == 2
    if reason == "settings":
        assert (data_dir / "settings.json").is_dir()
    else:
        _unchanged()
    assert list(data_dir.glob("upload-*")) == [] and list(data_dir.glob("restore-*")) == []


@pytest.mark.parametrize("job_state", ["queued", "running"])
def test_restore_refused_with_job(data_dir, tmp_path, job_state):
    content = _restore_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _queue_job(job_state)

    response = _restore(client, token, content)

    assert response.status_code == 409
    assert _has_error(response.text, link="/jobs")
    _unchanged()


def test_restore_and_its_backup_busy_when_data_lock_held_too_long(data_dir, tmp_path, other_process_lock):
    content = _restore_setup(data_dir, tmp_path)
    settings = Settings.load()
    settings.set("app.data_lock_seconds", 1)
    settings.save()
    client = _restore_client(data_dir)
    token = _token(client)
    busy = t("settings.restore.busy.error")
    other_process_lock(data_dir)

    restore = _restore(client, token, content)
    download = _post(client, "/data/backup", token, {"back": "restore"})

    assert restore.status_code == 409
    assert _alerts(restore.text) == [("/settings/restore", busy)]
    assert download.status_code == 409
    assert _alerts(download.text) == [("/data/backup", busy)]
    # The restore page, not the reset page.
    assert "/settings/restore" in _forms(download.text) and "/settings/reset" not in _forms(download.text)
    _unchanged()


def test_restore_confirmed(data_dir, tmp_path):
    content = _restore_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)

    response = _restore(client, token, content)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    _restored()
    assert list(data_dir.glob("upload-*")) == [] and list(data_dir.glob("restore-*")) == []


# ------------------------------------------------------------ plan 077 AC-15


def test_restore_into_fresh_folder_opens_dashboard(data_dir, tmp_path):
    _account("lichess", "alice")
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("import.contact", "restored@example.com")
    settings.save()
    content = _backup_bytes(tmp_path)
    backup.reset_all()
    settings = Settings.load()
    settings.set("ai.api_key", RESTORE_KEY)
    settings.save()
    client = _restore_client(data_dir)
    token = _token(client)
    assert client.get("/", follow_redirects=False).headers.get("location", "").endswith("/welcome")

    response = _restore(client, token, content)

    assert response.status_code == 303
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 200
    page = client.get("/settings")
    assert page.status_code == 200
    tags = _parse(page.text).tags
    assert [attrs.get("value") for tag, attrs in tags
            if tag == "input" and attrs.get("name") == "import.contact"] == ["restored@example.com"]
    assert any("field__state--set" in attrs.get("class", "").split() for tag, attrs in tags)
    assert RESTORE_KEY not in page.text
    assert Settings.load().get("ai.api_key") == RESTORE_KEY


# ------------------------------------------------------------ plan 077 AC-16


def test_restore_needs_token_and_local_host(data_dir, tmp_path):
    content = _restore_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    files = {"file": ("chess-coach-backup.zip", content, "application/zip")}

    refused = client.post("/settings/restore", data={"confirm": "true"}, files=files, follow_redirects=False)
    foreign = _restore(client, token, content, headers={"Host": "evil.example"})

    assert refused.status_code == 403
    assert foreign.status_code == 403
    _unchanged()


# ------------------------------------------------------------ plan 077 AC-18


def test_restore_reports_files_it_could_not_write(data_dir, tmp_path, monkeypatch):
    import os

    content = _restore_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    real_replace = os.replace

    def replace(source, target, *args, **kwargs):
        if Path(target).name == "settings.json":
            raise PermissionError(13, "The file is in use", str(target))
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    response = _restore(client, token, content)

    monkeypatch.setattr(os, "replace", real_replace)
    assert response.status_code == 200
    alerts = _alerts(response.text)
    assert len(alerts) == 1 and alerts[0][0] == "/settings/restore" and "settings.json" in alerts[0][1]
    conn = db.connect()
    try:
        assert conn.execute("SELECT source, username FROM profiles").fetchall() == [("lichess", "alice")]
    finally:
        conn.close()


# ------------------------------------------------------------ plan 077 AC-19


def test_restore_page_and_errors_in_polish(data_dir, tmp_path):
    content = _restore_setup(data_dir, tmp_path)
    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()
    client = _restore_client(data_dir)
    token = _token(client)
    keys = ["settings.restore.title", "settings.restore.submit", "settings.restore.confirm.label",
            *(f"settings.restore.replaced.{key}" for key in RESTORE_REPLACED_KEYS),
            *(f"settings.restore.kept.{key}" for key in RESTORE_KEPT_KEYS)]
    for key in keys:
        assert t(key, "pl") != t(key, "en"), key

    page = client.get("/settings/restore")

    text = " ".join("".join(_parse(page.text).text).split())
    for key in keys:
        assert t(key, "pl") in text, key

    for reason, response, status in (
            ("confirm", _restore(client, token, content, confirm=False), 400),
            ("not_backup", _restore(client, token, b"this file is not a zip archive"), 400),
            ("damaged", _restore(client, token, _refused_upload("damaged", content)), 400)):
        assert response.status_code == status, reason
        assert t(f"settings.restore.{reason}.error", "pl") != t(f"settings.restore.{reason}.error", "en")
        assert _alerts(response.text) == [("/settings/restore", t(f"settings.restore.{reason}.error", "pl"))]
    _queue_job()
    jobs = _restore(client, token, content)
    assert jobs.status_code == 409
    assert t("settings.restore.jobs.error", "pl") in " ".join(_parse(jobs.text).text)
    _unchanged()


# ------------------------------------------------------------ plan 081: the restore page asks about the update source

LOCAL_REPO = "local-owner/local-repo"
ZIP_REPO = "someone/their-fork"
CHOICE_KEYS = ("settings.restore.choice.legend", "settings.restore.choice.help")


@pytest.fixture
def no_waiting_upload(monkeypatch):
    """No uploaded copy waits for a choice before the test, and none is left waiting after it."""
    monkeypatch.setattr(backup, "_waiting", None)


def _set_repo(value):
    settings = Settings.load()
    settings.set("app.update_repo", value)
    settings.save()


def _choice_setup(data_dir, tmp_path, zip_repo=ZIP_REPO, content_change=None):
    """A backup holding lichess:alice whose update source is `zip_repo`; the data folder then gains chesscom:bob
    and the update source `LOCAL_REPO`."""
    _set_repo(zip_repo)
    content = _restore_setup(data_dir, tmp_path)
    _set_repo(LOCAL_REPO)
    if content_change is not None:
        content = content_change(content)
    return content


def _uploads(data_dir):
    return sorted(path.name for path in data_dir.glob("upload-*.zip"))


def _choice_form(html):
    """The choice form: the form posting to /settings/restore that has a hidden `upload` field, or `None`."""
    for form in _all_forms(html):
        if form["attrs"].get("action") == "/settings/restore" and any(
                tag == "input" and attrs.get("name") == "upload" for tag, attrs in form["tags"]):
            return form
    return None


class _AllForms(HTMLParser):
    """Every form with its attributes, its tags and the text of each label inside it."""

    def __init__(self):
        super().__init__()
        self.forms = []
        self.current = None
        self.label = None

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self.current = {"attrs": attrs, "tags": [], "labels": []}
            self.forms.append(self.current)
        elif self.current is not None:
            self.current["tags"].append((tag, attrs))
            if tag == "label":
                self.label = {"text": [], "inputs": []}
            elif tag == "input" and self.label is not None:
                self.label["inputs"].append(attrs)

    def handle_data(self, data):
        if self.label is not None:
            self.label["text"].append(data)

    def handle_endtag(self, tag):
        if tag == "label" and self.label is not None and self.current is not None:
            self.current["labels"].append((" ".join("".join(self.label["text"]).split()), self.label["inputs"]))
            self.label = None
        elif tag == "form":
            self.current = None


def _all_forms(html):
    parser = _AllForms()
    parser.feed(html)
    parser.close()
    return parser.forms


def _second_step(client, token, upload, update_source=None):
    data = {"csrf_token": token, "upload": upload}
    if update_source is not None:
        data["update_source"] = update_source
    return client.post("/settings/restore", data=data, headers={"X-CSRF-Token": token}, follow_redirects=False)


def _state(data_dir):
    conn = db.connect()
    try:
        rows = {table: conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                for table in ("profiles", "games", "notes", "drills", "jobs")}
    finally:
        conn.close()
    files = {}
    for name in ("settings.json", "repertoire/white.pgn", "repertoire/black.pgn"):
        path = data_dir / name
        files[name] = path.read_bytes() if path.is_file() else None
    return rows, files


def _first_step_choice(client, token, content, data_dir):
    response = _restore(client, token, content)
    assert response.status_code == 200, response.text
    form = _choice_form(response.text)
    assert form is not None, "no choice form"
    upload = [attrs.get("value") for tag, attrs in form["tags"]
              if tag == "input" and attrs.get("name") == "upload"]
    assert len(upload) == 1 and upload[0]
    return response, form, upload[0]


# ------------------------------------------------------------ plan 081 AC-04


def test_restore_asks_for_the_update_source(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    before = _state(data_dir)

    response, form, upload = _first_step_choice(client, token, content, data_dir)

    assert form["attrs"].get("method", "").lower() == "post"
    tags = form["tags"]
    assert [attrs.get("value") for tag, attrs in tags
            if tag == "input" and attrs.get("name") == "csrf_token"] == [token]
    uploads = [attrs for tag, attrs in tags if tag == "input" and attrs.get("name") == "upload"]
    assert uploads[0].get("type") == "hidden"
    radios = [attrs for tag, attrs in tags if tag == "input" and attrs.get("name") == "update_source"]
    assert [(attrs.get("type"), attrs.get("value"), "checked" in attrs) for attrs in radios] == [
        ("radio", "local", True), ("radio", "backup", False)]
    labels = {inputs[0].get("value"): text for text, inputs in form["labels"]
              if inputs and inputs[0].get("name") == "update_source"}
    assert LOCAL_REPO in labels["local"] and ZIP_REPO not in labels["local"]
    assert ZIP_REPO in labels["backup"] and LOCAL_REPO not in labels["backup"]
    assert any(tag == "button" and "button--danger" in attrs.get("class", "").split()
               and attrs.get("type", "submit") == "submit" for tag, attrs in tags)
    assert not any(tag == "input" and attrs.get("type") == "file" for tag, attrs in tags)
    assert _state(data_dir) == before
    assert _uploads(data_dir) == [upload]


# ------------------------------------------------------------ plan 081 AC-05


@pytest.mark.parametrize("update_source, expected", [
    ("backup", ZIP_REPO), ("local", LOCAL_REPO), (None, LOCAL_REPO), ("something-else", LOCAL_REPO)],
    ids=["backup", "local", "missing", "other"])
def test_restore_second_step(data_dir, tmp_path, no_waiting_upload, update_source, expected):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)

    response = _second_step(client, token, upload, update_source)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    _restored()
    assert Settings.load().get("app.update_repo") == expected
    assert _uploads(data_dir) == [] and list(data_dir.glob("restore-*")) == []


# ------------------------------------------------------------ plan 081 AC-06


def test_restore_equal_update_source_restores_at_once(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path, zip_repo=LOCAL_REPO)
    client = _restore_client(data_dir)
    token = _token(client)

    response = _restore(client, token, content)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    _restored()
    assert Settings.load().get("app.update_repo") == LOCAL_REPO
    assert _uploads(data_dir) == []


# ------------------------------------------------------------ plan 081 AC-07


def _expired(response):
    assert response.status_code == 400
    assert _alerts(response.text) == [("/settings/restore", t("settings.restore.expired.error"))]


def test_restore_second_step_with_a_name_not_waiting(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)
    before = _state(data_dir)
    names = ["upload-unknown.zip", "../settings.json", f"{upload}/../../a.zip", "upload-x.zip/../../a.zip"]

    for name in names:
        _expired(_second_step(client, token, name, "backup"))
        assert _state(data_dir) == before, name
        assert _uploads(data_dir) == [upload], name
        assert (data_dir / "settings.json").is_file()

    restored = _second_step(client, token, upload, "local")
    assert restored.status_code == 303
    after = _state(data_dir)

    _expired(_second_step(client, token, upload, "backup"))
    assert _state(data_dir) == after
    assert Settings.load().get("app.update_repo") == LOCAL_REPO


def test_restore_second_step_after_the_copy_is_gone(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)
    # Another process's `coach reset` deleted the waiting copy.
    (data_dir / upload).unlink()
    before = _state(data_dir)
    files = sorted(str(path) for path in data_dir.rglob("*") if path.is_file())

    _expired(_second_step(client, token, upload, "backup"))

    assert _state(data_dir) == before
    assert sorted(str(path) for path in data_dir.rglob("*") if path.is_file()) == files
    _unchanged()


# ------------------------------------------------------------ plan 081 AC-08


def test_restore_new_upload_deletes_the_waiting_copy(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    (data_dir / "upload-left0behind.zip").write_bytes(b"a copy left by a stopped process")

    _, _, first = _first_step_choice(client, token, content, data_dir)
    assert _uploads(data_dir) == [first]
    _, _, second = _first_step_choice(client, token, content, data_dir)

    assert second != first
    assert _uploads(data_dir) == [second]
    _expired(_second_step(client, token, first, "backup"))
    assert _second_step(client, token, second, "backup").status_code == 303
    assert _uploads(data_dir) == []


def test_reset_deletes_the_waiting_copy_and_expires_the_choice(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)

    backup.reset_all()

    assert _uploads(data_dir) == []
    _expired(_second_step(client, token, upload, "backup"))
    assert _count("profiles") == 0


# ------------------------------------------------------------ plan 081 AC-09


@pytest.mark.parametrize("job_state", ["queued", "running"])
def test_restore_second_step_refused_with_job(data_dir, tmp_path, no_waiting_upload, job_state):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)
    _queue_job(job_state)
    before = _state(data_dir)

    response = _second_step(client, token, upload, "backup")

    assert response.status_code == 409
    assert _has_error(response.text, link="/jobs")
    assert _state(data_dir) == before
    assert Settings.load().get("app.update_repo") == LOCAL_REPO
    assert _uploads(data_dir) == []


@pytest.mark.parametrize("reason", ["not_backup", "newer", "too_large", "settings"])
def test_restore_refused_first_step_shows_no_choice(data_dir, tmp_path, no_waiting_upload, reason):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    if reason == "too_large":
        settings = Settings.load()
        settings.set("app.restore_max_mb", 1)
        settings.save()
        content = _with_entries(content, padding=b"\0" * (1024 * 1024))
    if reason == "settings":
        (data_dir / "settings.json").unlink()
        (data_dir / "settings.json").mkdir()

    response = _restore(client, token, _refused_upload(reason, content))

    assert response.status_code == 400
    expected = t(f"settings.restore.{reason}.error", limit=1) if reason == "too_large" \
        else t(f"settings.restore.{reason}.error")
    assert _alerts(response.text) == [("/settings/restore", expected)]
    assert _choice_form(response.text) is None
    assert _count("profiles") == 2 and _count("games") == 2
    assert _uploads(data_dir) == [] and list(data_dir.glob("restore-*")) == []


@pytest.mark.parametrize("reason", ["damaged", "newer"])
def test_restore_damaged_database_refused_in_the_second_step(data_dir, tmp_path, no_waiting_upload, reason):
    import sqlite3

    def change(content):
        if reason == "damaged":
            return _with_entries(content, coach__sqlite3=b"not a database file " * 300)
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            database = tmp_path / "newer.sqlite3"
            database.write_bytes(archive.read("coach.sqlite3"))
        conn = sqlite3.connect(database)
        try:
            conn.execute(f"PRAGMA user_version = {_newest() + 1}")
            conn.commit()
        finally:
            conn.close()
        return _with_entries(content, coach__sqlite3=database.read_bytes())

    content = _choice_setup(data_dir, tmp_path, content_change=change)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)
    before = _state(data_dir)

    response = _second_step(client, token, upload, "backup")

    assert response.status_code == 400
    assert _alerts(response.text) == [("/settings/restore", t(f"settings.restore.{reason}.error"))]
    assert _state(data_dir) == before
    _unchanged()
    assert _uploads(data_dir) == [] and list(data_dir.glob("restore-*")) == []


# ------------------------------------------------------------ plan 081 AC-10


def test_restore_choice_in_polish(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()
    client = _restore_client(data_dir)
    token = _token(client)
    keys = (*CHOICE_KEYS, "settings.restore.kept.update_repo", "settings.restore.expired.error")
    for key in keys:
        assert t(key, "pl") != t(key, "en"), key
    for key in ("settings.restore.choice.local", "settings.restore.choice.backup"):
        assert t(key, "pl", repo="x/y") != t(key, "en", repo="x/y"), key

    response, form, upload = _first_step_choice(client, token, content, data_dir)

    text = " ".join("".join(_parse(response.text).text).split())
    for key in (*CHOICE_KEYS, "settings.restore.kept.update_repo"):
        assert t(key, "pl") in text, key
        assert t(key, "en") not in text, key
    labels = {inputs[0].get("value"): text for text, inputs in form["labels"]
              if inputs and inputs[0].get("name") == "update_source"}
    assert labels["local"] == " ".join(t("settings.restore.choice.local", "pl", repo=LOCAL_REPO).split())
    assert labels["backup"] == " ".join(t("settings.restore.choice.backup", "pl", repo=ZIP_REPO).split())

    # A name that is not waiting: the restore itself would bring back the backup's language.
    expired = _second_step(client, token, "upload-unknown.zip", "local")
    assert expired.status_code == 400
    assert _alerts(expired.text) == [("/settings/restore", t("settings.restore.expired.error", "pl"))]


def test_restore_second_step_needs_token_and_local_host(data_dir, tmp_path, no_waiting_upload):
    content = _choice_setup(data_dir, tmp_path)
    client = _restore_client(data_dir)
    token = _token(client)
    _, _, upload = _first_step_choice(client, token, content, data_dir)

    refused = client.post("/settings/restore", data={"upload": upload, "update_source": "backup"},
                          follow_redirects=False)
    foreign = client.post("/settings/restore", data={"csrf_token": token, "upload": upload,
                                                     "update_source": "backup"},
                          headers={"X-CSRF-Token": token, "Host": "evil.example"}, follow_redirects=False)

    assert refused.status_code == 403
    assert foreign.status_code == 403
    _unchanged()
    assert Settings.load().get("app.update_repo") == LOCAL_REPO
    assert _uploads(data_dir) == [upload]


# ------------------------------------------------------------ plan 081 AC-11


class _Fieldset(HTMLParser):
    """The choice form's fieldset: its attributes, its legend's text and the text of each element by id."""

    def __init__(self):
        super().__init__()
        self.fieldset = None
        self.legend = None
        self.by_id = {}
        self._open = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        if tag in ("input", "br", "img", "meta", "link", "hr", "path", "source"):
            return
        if tag == "fieldset" and self.fieldset is None:
            self.fieldset = attrs
        if tag == "legend" and self.fieldset is not None and self.legend is None:
            self._open.append(("legend", []))
        elif attrs.get("id"):
            self._open.append((attrs["id"], []))
        else:
            self._open.append((None, None))

    def handle_data(self, data):
        for _, text in self._open:
            if text is not None:
                text.append(data)

    def handle_endtag(self, tag):
        if tag in ("input", "br", "img", "meta", "link", "hr", "path", "source") or not self._open:
            return
        key, text = self._open.pop()
        if key == "legend":
            self.legend = " ".join("".join(text).split())
        elif key is not None:
            self.by_id[key] = " ".join("".join(text).split())


@pytest.mark.parametrize("language", ["en", "pl"])
def test_restore_choice_legend_and_help(data_dir, tmp_path, no_waiting_upload, language):
    content = _choice_setup(data_dir, tmp_path)
    settings = Settings.load()
    settings.set("ui.language", language)
    settings.save()
    client = _restore_client(data_dir)
    token = _token(client)

    response, _, _ = _first_step_choice(client, token, content, data_dir)

    parser = _Fieldset()
    parser.feed(response.text)
    parser.close()
    assert parser.fieldset is not None, "no fieldset in the choice form"
    # The legend names the choice; the help line, tied to the fieldset, carries the warning about the source.
    assert parser.legend == " ".join(t("settings.restore.choice.legend", language).split())
    described = parser.fieldset.get("aria-describedby", "").split()
    assert len(described) == 1, described
    assert parser.by_id.get(described[0]) == " ".join(t("settings.restore.choice.help", language).split())
