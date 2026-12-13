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
