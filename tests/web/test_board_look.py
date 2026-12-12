"""Board coordinates as in the mockup (plan 042 M1 K5)."""

import re
import sqlite3
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 042 M1 fixes the script `/static/js/board_look_logic.js`
# and that each page loads it before its board module; not the rest of the markup):
# - a script is a <script> element whose `src` path (any query string ignored) is its URL; "before"
#   is document order;
# - the board module of the game page is `/static/js/game_view.js`, that of the openings and the
#   mistakes pages `/static/js/still_board.js` (the two board modules the plan names);
# - the data come from `tools/seed_ui_data.py`; on `/openings`, `node=e2e4.e7e5` selects a node of
#   the seeded tree and the page then holds the board (an element carrying `data-fen`); `/mistakes`
#   lists its items as elements carrying `data-error-item`.
# The app is created without entering the client as a context manager, so no startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
LOOK_LOGIC = "/static/js/board_look_logic.js"
GAME_MODULE = "/static/js/game_view.js"
STILL_MODULE = "/static/js/still_board.js"


def _seed(data_dir):
    """Seed the data folder with the UI fixture games, make its profile current; returns a game id."""
    data_dir.mkdir(parents=True, exist_ok=True)
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(data_dir)],
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr

    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        source, username = conn.execute("SELECT source, username FROM profiles").fetchone()
        game_id = conn.execute("SELECT MIN(id) FROM games").fetchone()[0]
    finally:
        conn.close()
    assert game_id is not None, "the seed holds no game"

    settings = Settings.load()
    settings.set("profiles.current", f"{source}:{username}")
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.save()
    return game_id


class _Page(HTMLParser):
    """The page's script sources in document order, and the data attributes it carries."""

    def __init__(self):
        super().__init__()
        self.scripts = []
        self.data_attrs = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.scripts.append(urlsplit(attrs["src"]).path)
        self.data_attrs.update(name for name in attrs if name.startswith("data-"))


def _page(client, url):
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    page = _Page()
    page.feed(response.text)
    page.close()
    return page


def test_pages_load_board_look(data_dir):
    game_id = _seed(data_dir)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    pages = [
        (f"/games/{game_id}", GAME_MODULE, None),
        ("/openings?node=e2e4.e7e5", STILL_MODULE, "data-fen"),
        ("/mistakes", STILL_MODULE, "data-error-item"),
    ]
    for url, module, marker in pages:
        page = _page(client, url)
        if marker:
            assert marker in page.data_attrs, (url, "the page shows no board or list")
        assert LOOK_LOGIC in page.scripts, (url, page.scripts)
        assert module in page.scripts, (url, page.scripts)
        assert page.scripts.index(LOOK_LOGIC) < page.scripts.index(module), (url, page.scripts)

    assert client.get(LOOK_LOGIC).status_code == 200


# Plan 042 M2 K1: the coordinates inside the board have no halo and no fluid size.
STATIC = Path(__file__).resolve().parents[2] / "src" / "chess_coach" / "web" / "static"
REMOVED_TOKENS = ["--cc-board-coord-min", "--cc-board-coord-fluid", "--cc-board-coord-max",
                  "--cc-board-coord-halo", "--cc-board-last-move-tint", "--cc-board-last-move-share"]
NEW_TOKENS = ["--cc-board-coord-size", "--cc-board-coord-inset-edge", "--cc-board-coord-inset-rank-x",
              "--cc-board-coord-inset-file-x"]


def _rules(css):
    """(selector, declarations) of every rule in a stylesheet, at-rule wrappers left out."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return [(selector.strip(), body) for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)]


def _properties(body):
    return {name.strip().lower() for name, _ in re.findall(r"([\w-]+)\s*:([^;]*)", body)}


def _defines(css, token):
    return re.search(re.escape(token) + r"\s*:", css) is not None


def _names(text, token):
    return re.search(re.escape(token) + r"(?![\w-])", text) is not None


def test_coordinates_have_no_halo():
    app = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
    coordinate_rules = [(s, b) for s, b in _rules(app) if re.search(r"\.coordinate(?![\w-])", s)]
    assert coordinate_rules, "app.css has no rule for .coordinate"
    for selector, body in coordinate_rules:
        assert not _properties(body) & {"stroke", "stroke-width", "paint-order"}, selector

    tokens = (STATIC / "css" / "tokens.css").read_text(encoding="utf-8")
    for token in REMOVED_TOKENS:
        assert not _defines(tokens, token), token
    for token in NEW_TOKENS:
        assert _defines(tokens, token), token

    for path in list(STATIC.rglob("*.css")) + list(STATIC.rglob("*.js")):
        if path.name == "tokens.css":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for token in REMOVED_TOKENS:
            assert not _names(text, token), (path.name, token)


# Plan 042 M3 K3: pieces at 92% of their square, through the individual CSS scale and translate properties.
PIECE_RULE = ".cm-chessboard.cc-board:not(.border-type-frame) .piece"


def _declarations(body):
    return {name.strip().lower(): value.strip() for name, value in re.findall(r"([\w-]+)\s*:([^;]*)", body)}


def test_pieces_scaled():
    app = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
    rules = _rules(app)
    scaled = [_declarations(body) for selector, body in rules if PIECE_RULE in [s.strip() for s in selector.split(",")]]
    assert scaled, "app.css has no rule for " + PIECE_RULE
    assert any(d.get("scale") == "var(--cc-board-piece-scale)" and d.get("translate") == "var(--cc-board-piece-offset)"
               for d in scaled), scaled

    for selector, body in rules:
        if re.search(r"\.piece(?![\w-])", selector):
            assert not _properties(body) & {"transform", "transform-origin", "transform-box"}, selector

    tokens = (STATIC / "css" / "tokens.css").read_text(encoding="utf-8")
    found = re.search(r"--cc-board-piece-scale\s*:\s*([^;]+);", tokens)
    assert found is not None, "tokens.css defines no --cc-board-piece-scale"
    assert found.group(1).strip() == "0.92"
