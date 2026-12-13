"""Openings page (plan 022 M5, K1-K4)."""

import re
import sqlite3
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import chess
from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 022 M5 fixes the route `/openings`,
# the query parameters `color` and `node`, the seed and the page's parts, not
# the markup):
# - "the seed data" is what `tools/seed_ui_data.py <folder>` writes, run here on
#   the test's temporary data folder: alice's White games 1.e4 e5 2.Nf3 Nc6 3.Bc4
#   Qg5 and 1.e4 e5 2.Bc4 Nc6 3.Qh5, her Black game with the moves of the first,
#   the White repertoire 1.e4 e5 2.Nf3 Nc6 3.Bc4 Bc5 (one line), no Black
#   repertoire, and `openings.tree_min_games` 1;
# - a node key is the UCI moves from the start position joined by "."
#   (e.g. "e2e4.e7e5");
# - each tree row is an element carrying `data-node="<key>"`, the key of the
#   row's last (deepest) move, so the merged row "1. e4 e5" is "e2e4.e7e5"; only
#   the outermost element of a row carries it; rows are in tree order; the row's
#   text holds its moves in SAN with move numbers ("1. e4 e5" or "1.e4 e5");
# - the games count of a row is the text of an element carrying `data-games`
#   inside the row;
# - the row's link is an <a> inside the row whose `href` has `node=<key>` in
#   its query;
# - the selected row is the row in which the row element or an element inside
#   it carries `aria-current` with a value other than "false"; exactly one row
#   is selected on a page with a tree;
# - the board is the one element carrying `data-fen`, the selected node's full
#   FEN (as python-chess writes it), and `data-orientation="white|black"`;
# - the selected node's path and numbers are in an element carrying
#   `data-selected-node`: its text holds the path's moves in SAN, in order, and
#   an element inside it carrying `data-games` holds the node's games count;
# - each "Where you leave it" row is an element carrying `data-exit`; its text
#   holds the move played before the repertoire moves ("Bc4 instead of Nf3");
# - the repertoire card is the one element carrying `data-repertoire`; without
#   a file its value is "none"; with a file the line count is the text of an
#   element carrying `data-repertoire-lines` inside it; its link to the settings
#   is an <a> with the path `/settings` and the fragment `group-repertoire`;
# - the empty state is an element carrying `data-empty-state`, with text.
# The app is created without entering the client as a context manager, so no
# startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
URL = "/openings"
SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
BLACK_GAME_UCI = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "d8g5"]


# ------------------------------------------------------------------ helpers


def _seed(data_dir):
    """Seed the data folder with the UI fixture games and make its profile current."""
    data_dir.mkdir(parents=True, exist_ok=True)
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(data_dir)],
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr

    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        source, username = conn.execute("SELECT source, username FROM profiles").fetchone()
    finally:
        conn.close()

    settings = Settings.load()
    settings.set("profiles.current", f"{source}:{username}")
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.save()


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


class _Element:
    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children = []


class _Tree(HTMLParser):
    """A small element tree of the page."""

    def __init__(self):
        super().__init__()
        self.root = _Element("#root", {}, None)
        self._current = self.root

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        element = _Element(tag, attrs, self._current)
        self._current.children.append(element)
        if tag not in VOID_TAGS:
            self._current = element

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        node = self._current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self._current = node.parent

    def handle_data(self, data):
        self._current.children.append(data)


def _parse(html):
    tree = _Tree()
    tree.feed(html)
    tree.close()
    return tree.root


def _walk(element):
    for child in element.children:
        if isinstance(child, _Element):
            yield child
            yield from _walk(child)


def _text(element):
    parts = []

    def collect(node):
        for child in node.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.tag not in ("script", "style"):
                collect(child)

    collect(element)
    return " ".join("".join(parts).split())


def _has_ancestor_with(element, name):
    node = element.parent
    while node is not None:
        if name in node.attrs:
            return True
        node = node.parent
    return False


def _marked(root, name):
    """The outermost elements carrying the attribute `name`, in document order."""
    return [el for el in _walk(root) if name in el.attrs and not _has_ancestor_with(el, name)]


def _rows(root):
    """{key: row element}, in tree order."""
    rows = {}
    for row in _marked(root, "data-node"):
        key = row.attrs["data-node"]
        assert key not in rows, ("two rows with the same key", key)
        rows[key] = row
    return rows


def _games(element):
    counts = [_text(el) for el in _walk(element) if "data-games" in el.attrs]
    assert len(counts) == 1, ("expected one games count", counts)
    return counts[0]


def _is_current(element):
    value = element.attrs.get("aria-current")
    return value is not None and value.lower() != "false"


def _selected(root):
    return [key for key, row in _rows(root).items()
            if _is_current(row) or any(_is_current(el) for el in _walk(row))]


def _board(root):
    boards = [el for el in _walk(root) if "data-fen" in el.attrs]
    assert len(boards) == 1, [el.attrs for el in boards]
    return boards[0].attrs["data-fen"], boards[0].attrs.get("data-orientation", "").lower()


def _fen(key):
    board = chess.Board()
    for uci in key.split("."):
        board.push_uci(uci)
    return board.fen()


def _sans(key):
    board = chess.Board()
    sans = []
    for uci in key.split("."):
        move = chess.Move.from_uci(uci)
        sans.append(board.san(move))
        board.push(move)
    return sans


def _in_order(text, words):
    position = 0
    for word in words:
        found = text.find(word, position)
        if found < 0:
            return False
        position = found + len(word)
    return True


def _repertoire_card(root):
    cards = _marked(root, "data-repertoire")
    assert len(cards) == 1, [card.attrs for card in cards]
    return cards[0]


def _settings_links(element):
    return [
        el.attrs.get("href", "") for el in _walk(element)
        if el.tag == "a"
        and urlsplit(el.attrs.get("href", "")).path == "/settings"
        and urlsplit(el.attrs.get("href", "")).fragment == "group-repertoire"
    ]


def _get(client, url):
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    return _parse(response.text)


# -------------------------------------------------------------------- tests


def test_white(data_dir):
    _seed(data_dir)

    root = _get(_client(data_dir), URL)

    # The tree: 1.e4 e5 merged into one row, with the three White 1.e4 games (plan 046 M2 adds the Scotch).
    rows = _rows(root)
    assert "e2e4.e7e5" in rows, list(rows)
    assert "e2e4" not in rows, list(rows)
    label = _text(rows["e2e4.e7e5"])
    assert re.search(r"(?<!\d)1\.\s*e4\s+e5(?![\w])", label), label
    assert _games(rows["e2e4.e7e5"]) == "3"

    # "Where you leave it": the player's 2.Bc4 instead of 2.Nf3, and (plan 038 M5's fourth game) 1.d4
    # instead of 1.e4, and (plan 046 M2's fifth game) 3.d4 instead of 3.Bc4; never the opponent's Qg5.
    exits = [_text(el) for el in _marked(root, "data-exit")]
    assert len(exits) == 3, exits
    bishop = [text for text in exits if "Bc4" in text and "Nf3" in text]
    assert len(bishop) == 1, exits
    assert bishop[0].index("Bc4") < bishop[0].index("Nf3"), bishop[0]
    pawn = [text for text in exits if "d4" in text and "e4" in text]
    assert len(pawn) == 1 and pawn[0].index("d4") < pawn[0].index("e4"), exits
    scotch = [text for text in exits if "3. d4" in text]
    assert len(scotch) == 1 and scotch[0].index("d4") < scotch[0].index("Bc4"), exits
    assert not any("Qg5" in text for text in exits), exits

    # The repertoire card with the seed file's one line.
    card = _repertoire_card(root)
    assert card.attrs["data-repertoire"].lower() != "none", card.attrs
    lines = [_text(el) for el in _walk(card) if "data-repertoire-lines" in el.attrs]
    assert lines == ["1"], lines


def test_black_without_file(data_dir):
    _seed(data_dir)
    depth = 2 * int(Settings.load().get("thresholds.opening_move_number"))

    root = _get(_client(data_dir), f"{URL}?color=black")

    # The Black tree: one merged row with the two Black games (plan 062 replays the Black fixture).
    rows = _rows(root)
    assert len(rows) == 1, list(rows)
    key, row = next(iter(rows.items()))
    plies = key.split(".")
    assert len(plies) <= depth, (key, depth)
    expected = BLACK_GAME_UCI[:depth]
    assert plies[:len(expected)] == expected, key
    assert _in_order(_text(row), _sans(key)), (_text(row), _sans(key))
    assert _games(row) == "2"

    # No Black repertoire, said in the card with the link to settings.
    card = _repertoire_card(root)
    assert card.attrs["data-repertoire"].lower() == "none", card.attrs
    assert not [el for el in _walk(card) if "data-repertoire-lines" in el.attrs]
    assert _text(card), "the repertoire card is empty"
    assert _settings_links(card), "no link to /settings#group-repertoire in the card"


def test_node_and_bad_params(data_dir):
    _seed(data_dir)
    client = _client(data_dir)

    # The default view selects the first node.
    default = _get(client, URL)
    default_keys = list(_rows(default))
    assert default_keys, "the White tree has no row"
    first = default_keys[0]
    assert first == "e2e4.e7e5", default_keys
    assert _selected(default) == [first], _selected(default)
    assert _board(default) == (_fen(first), "white")

    # The 2.Bc4 row, selected through its own link.
    branch = [key for key in default_keys if key.startswith("e2e4.e7e5.f1c4")]
    assert len(branch) == 1, default_keys
    key = branch[0]
    row = _rows(default)[key]
    hrefs = [el.attrs.get("href", "") for el in _walk(row) if el.tag == "a"]
    links = [href for href in hrefs if parse_qs(urlsplit(href).query).get("node") == [key]]
    assert links, hrefs

    chosen = _get(client, urljoin(BASE_URL + URL, links[0]))

    assert _selected(chosen) == [key], _selected(chosen)
    assert _board(chosen) == (_fen(key), "white")
    panels = _marked(chosen, "data-selected-node")
    assert len(panels) == 1, [panel.attrs for panel in panels]
    assert _in_order(_text(panels[0]), _sans(key)), (_text(panels[0]), _sans(key))
    assert _games(panels[0]) == _games(_rows(chosen)[key]) == "1"

    # A Black node: the board is flipped.
    black_keys = list(_rows(_get(client, f"{URL}?color=black")))
    assert len(black_keys) == 1, black_keys
    black_key = black_keys[0]

    black = _get(client, f"{URL}?color=black&node={black_key}")

    assert _selected(black) == [black_key], _selected(black)
    assert _board(black) == (_fen(black_key), "black")

    # An unknown node or colour: the default view, not an error.
    for url in (f"{URL}?node=zz",
                f"{URL}?node=e2e4.e7e5.a2a3",
                f"{URL}?node=e2e5",
                f"{URL}?node=",
                f"{URL}?color=purple",
                f"{URL}?color=purple&node=e2e4.e7e5.zz"):
        page = _get(client, url)
        assert list(_rows(page)) == default_keys, (url, list(_rows(page)))
        assert _selected(page) == [first], (url, _selected(page))
        assert _board(page) == (_fen(first), "white"), url

    # A White-only node asked for Black: the Black default view.
    page = _get(client, f"{URL}?color=black&node={key}")
    assert list(_rows(page)) == [black_key], list(_rows(page))
    assert _selected(page) == [black_key], _selected(page)
    assert _board(page) == (_fen(black_key), "black")


def test_empty(data_dir):
    # A current profile with one game that is not analysed.
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("profiles.current", "lichess:alice")
    settings.save()
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')"
        ).lastrowid
        conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
            " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
            " analyzed_at, analysis_engine_key)"
            " VALUES (?, 'unanalysed-1', '2026-12-01T10:00:00Z', 'white', 'win', 'rapid',"
            " '600+5', 1500, 'opp', 1500, 'Italian Game', '', NULL, NULL)",
            (profile_id,),
        )
        conn.commit()
    finally:
        conn.close()
    client = _client(data_dir)

    for url in (URL, f"{URL}?color=black"):
        root = _get(client, url)

        states = _marked(root, "data-empty-state")
        assert len(states) == 1, (url, [state.attrs for state in states])
        assert _text(states[0]), (url, "the empty state has no text")
        assert _rows(root) == {}, (url, list(_rows(root)))
        assert not [el for el in _walk(root) if "data-fen" in el.attrs], url
        assert not _marked(root, "data-exit"), url


def test_board_script(data_dir):
    # Plan 038 M4 K3: the board script is the shared still board; the old file is gone.
    # Assumption: the module script is a <script type="module"> whose `src` path
    # (any query string ignored) is the script's URL.
    _seed(data_dir)
    client = _client(data_dir)

    root = _get(client, URL)

    modules = [urlsplit(el.attrs.get("src", "")).path for el in _walk(root)
               if el.tag == "script" and el.attrs.get("type", "").lower() == "module"]
    assert "/static/js/still_board.js" in modules, modules
    assert "/static/js/openings_board.js" not in modules, modules

    assert client.get("/static/js/still_board.js").status_code == 200
    assert client.get("/static/js/openings_board.js").status_code == 404
