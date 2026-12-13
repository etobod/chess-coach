"""The browser test layer: pytest drives headless Chromium through Playwright against the real `coach serve`.

Command: `.venv/Scripts/python -m pytest -q tests/web/browser` (also part of the full `pytest -q`; the Fast tests
command `--ignore=tests/web` leaves it out). The server runs as a subprocess on a data folder seeded by
`tools/seed_ui_data.py`; a missing Playwright or Chromium fails the tests, never skips them.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from chess_coach.web import server

ROOT = Path(__file__).resolve().parents[3]
SEED = ROOT / "tools" / "seed_ui_data.py"
INSTALL = ".venv/Scripts/python -m playwright install chromium"
FIRST_PORT = 18765
START_SECONDS = 60
STOP_SECONDS = 10
SAVES_SECONDS = 10
MARKS_ROUTE = re.compile(r"/games/[^/]+/annotations/[^/?]+")
ADDRESS_LINE = re.compile(r"Chess Coach: (http://\S+)")


@dataclass
class Site:
    address: str
    folder: Path
    game_id: int


def _coach_script() -> Path:
    scripts = Path(sys.executable).parent
    return scripts / "coach.exe" if sys.platform == "win32" else scripts / "coach"


@pytest.fixture(scope="session")
def site(tmp_path_factory):
    """`coach serve` on a seeded temporary data folder, for the whole session."""
    folder = tmp_path_factory.mktemp("browser") / "data"
    seeded = subprocess.run([sys.executable, "-B", str(SEED), str(folder)], cwd=ROOT,
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if seeded.returncode != 0:
        pytest.fail(f"seeding the data folder failed:\n{seeded.stdout}\n{seeded.stderr}")
    conn = _db(folder)
    try:
        game_id = conn.execute("SELECT id FROM games ORDER BY id LIMIT 1 OFFSET 2").fetchone()[0]
    finally:
        conn.close()

    env = dict(os.environ, PYTHONUNBUFFERED="1")
    process = subprocess.Popen(
        [str(_coach_script()), "serve", "--port", str(server.pick_port(FIRST_PORT)), "--no-browser",
         "--data", str(folder)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    lines: list[str] = []
    found: dict[str, str] = {}
    ready = threading.Event()

    def read() -> None:
        for line in process.stdout:
            lines.append(line)
            match = ADDRESS_LINE.search(line)
            if match and not ready.is_set():
                found["address"] = match.group(1)
                ready.set()

    threading.Thread(target=read, daemon=True).start()
    try:
        if not ready.wait(START_SECONDS):
            pytest.fail(f"coach serve never printed its address:\n{''.join(lines)}")
        address = found["address"]
        # Kept next to the data folder, so a check from outside the session knows which server to ask.
        (folder.parent / "address.txt").write_text(address, encoding="utf-8")
        deadline = time.monotonic() + START_SECONDS
        while True:
            try:
                if httpx.get(address, timeout=5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"coach serve never answered at {address}:\n{''.join(lines)}")
            time.sleep(0.2)
        yield Site(address=address, folder=folder, game_id=game_id)
    finally:
        process.terminate()
        try:
            process.wait(timeout=STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=STOP_SECONDS)


def _db(folder: Path):
    """A connection to the seeded folder's database, found through the app's own path."""
    from chess_coach import paths

    old = os.environ.get(paths.ENV_VAR)
    os.environ[paths.ENV_VAR] = str(folder)
    try:
        from chess_coach import db

        return db.connect()
    finally:
        if old is None:
            os.environ.pop(paths.ENV_VAR, None)
        else:
            os.environ[paths.ENV_VAR] = old


@pytest.fixture(scope="module")
def browser():
    """Headless Chromium; a missing Playwright or browser fails with the install command.

    Module scope: the sync API runs an asyncio loop in the main thread while it is started, so it is stopped
    before the rest of the full suite (whose `asyncio.run` calls would otherwise fail)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        pytest.fail(f"Playwright is not installed ({error}); run `{INSTALL}` after the Setup pip line")
    playwright = sync_playwright().start()
    try:
        chromium = playwright.chromium.launch()
    except Exception as error:
        playwright.stop()
        pytest.fail(f"Chromium for Playwright could not start; run `{INSTALL}`.\n{error}")
    try:
        yield chromium
    finally:
        chromium.close()
        playwright.stop()


@pytest.fixture
def page(browser):
    """A new context and page per test; teardown waits for the page's pending marks saves."""
    context = browser.new_context()
    pending: set = set()
    lock = threading.Lock()

    def started(request) -> None:
        if MARKS_ROUTE.search(request.url):
            with lock:
                pending.add(request)

    def ended(request) -> None:
        with lock:
            pending.discard(request)

    context.on("request", started)
    context.on("requestfinished", ended)
    context.on("requestfailed", ended)
    opened = context.new_page()
    try:
        yield opened
    finally:
        try:
            # Closing first lets the page's `pagehide` flush send what still waits.
            opened.close()
            deadline = time.monotonic() + SAVES_SECONDS
            while time.monotonic() < deadline:
                with lock:
                    if not pending:
                        break
                # A call into Playwright lets its sync API deliver the request events still queued.
                context.cookies()
                time.sleep(0.1)
        finally:
            context.close()


@dataclass
class MarksDb:
    conn: object
    settings: object
    game_id: int

    def stored(self, ply: int) -> list[dict[str, str]]:
        from chess_coach import annotations

        return annotations.marks_of(self.conn, self.game_id).get(ply, [])

    def save(self, ply: int, marks: list[dict[str, str]]) -> list[dict[str, str]]:
        from chess_coach import annotations

        return annotations.save_marks(self.conn, self.game_id, ply, marks, self.settings)


@pytest.fixture(autouse=True)
def marks_db(site, monkeypatch):
    """Every test starts from the seed's marks: the game's rows emptied, the seed's own marks stored on ply 6."""
    monkeypatch.setenv("CHESS_COACH_DATA", str(site.folder))
    from chess_coach import annotations, db
    from chess_coach.settings import Settings
    from marks_page import seed_module

    seed = seed_module()
    conn = db.connect()
    settings = Settings.load()
    try:
        with conn:
            conn.execute("DELETE FROM annotations WHERE game_id = ?", (site.game_id,))
        annotations.save_marks(conn, site.game_id, seed.MARKS_PLY, list(seed.MARKS), settings)
        yield MarksDb(conn=conn, settings=settings, game_id=site.game_id)
    finally:
        conn.close()
