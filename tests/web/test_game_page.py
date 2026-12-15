"""Game page (plan 017 M3, K1-K3; M4, K2-K3; M5, K3-K4; M6, K2, K4; plan 025 M5, K1-K3; plan 029 M4, K1-K3)."""

import json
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

# API assumptions kept in one place (the milestone fixes the route
# `/games/<id>`, the `back` parameter, `ui.board_theme`, `ui.coordinates` and
# the embedded JSON ply data, not the markup):
# - "a seeded game" is a game written by `tools/seed_ui_data.py <folder>`
#   (plan 017 M2), run here on the test's temporary data folder; the test then
#   reads the games, moves and profile from `coach.sqlite3` in that folder;
# - each move-list entry is an element with `data-ply="<n>"`, n being the ply
#   number as stored in `moves.ply` (1 for White's first move), whose text
#   holds the move's SAN and, for a flagged move, its badge (`?!`, `?`, `??`);
# - the ply data is embedded in a `<script type="application/json">` element:
#   either a list with one object per ply or an object whose `plies` key holds
#   that list; each ply object has a `san` key;
# - the board element carries `data-board-theme="<ui.board_theme>"` and
#   `data-coordinates="<ui.coordinates>"` (a boolean written as true/false,
#   compared case-insensitively);
# - the "All games" link is the <a> in <main>, outside <nav>, whose `href`
#   has the path `/games`;
# - the game card's facts (both players' names and ratings, ECO and opening
#   when stored) appear as text in <main>; the wording is not checked.
# The app is created without entering the client as a context manager, so no
# startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}


# ------------------------------------------------------------------ helpers


def _seed(data_dir):
    """Seed the data folder with the UI fixture games; returns the seeded data."""
    data_dir.mkdir(parents=True, exist_ok=True)
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(data_dir)],
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr

    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        source, username = conn.execute("SELECT source, username FROM profiles").fetchone()
        blunder_game = conn.execute(
            "SELECT game_id FROM moves WHERE quality = 'blunder' ORDER BY game_id LIMIT 1"
        ).fetchone()
        assert blunder_game is not None, "the seed holds no blunder"
        game_id = blunder_game[0]
        header = conn.execute(
            "SELECT player_rating, opponent_name, opponent_rating, eco, opening_name"
            " FROM games WHERE id = ?", (game_id,)
        ).fetchone()
        moves = conn.execute(
            "SELECT ply, san, quality FROM moves WHERE game_id = ? ORDER BY ply", (game_id,)
        ).fetchall()
        unknown_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1000 FROM games").fetchone()[0]
    finally:
        conn.close()

    # The page shows the current profile's games.
    settings = Settings.load()
    settings.set("profiles.current", f"{source}:{username}")
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.save()

    player_rating, opponent_name, opponent_rating, eco, opening_name = header
    return {
        "game_id": game_id,
        "unknown_id": unknown_id,
        "username": username,
        "player_rating": player_rating,
        "opponent_name": opponent_name,
        "opponent_rating": opponent_rating,
        "eco": eco,
        "opening_name": opening_name,
        "moves": [{"ply": ply, "san": san, "quality": quality} for ply, san, quality in moves],
    }


def _client(data_dir):
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _set(**values):
    settings = Settings.load()
    for key, value in values.items():
        settings.set(key.replace("__", "."), value)
    settings.save()


class _Page(HTMLParser):
    """Elements' attributes, move entries, JSON scripts, links and <main> text."""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.elements = []  # attribute dicts of every element
        self.entries = []  # {"ply", "text"} for each element with data-ply
        self.json_scripts = []  # raw text of each <script type="application/json">
        self.links = []  # {"href", "in_main", "in_nav"}
        self.main_text = []
        self._open_entries = []  # (stack depth, entry)
        self._json = None

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        self.elements.append(attrs)
        if tag == "a":
            self.links.append({
                "href": attrs.get("href", ""),
                "in_main": "main" in self.stack,
                "in_nav": "nav" in self.stack,
            })
        if tag == "script" and attrs.get("type", "").lower() == "application/json":
            self._json = []
        if tag in VOID_TAGS:
            return
        self.stack.append(tag)
        if "data-ply" in attrs:
            entry = {"ply": attrs["data-ply"], "text": []}
            self.entries.append(entry)
            self._open_entries.append((len(self.stack), entry))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "script" and self._json is not None:
            self.json_scripts.append("".join(self._json))
            self._json = None
        if tag in self.stack:
            while self.stack:
                if self.stack.pop() == tag:
                    break
        self._open_entries = [(depth, e) for depth, e in self._open_entries if depth <= len(self.stack)]

    def handle_data(self, data):
        if self._json is not None:
            self._json.append(data)
            return
        for _depth, entry in self._open_entries:
            entry["text"].append(data)
        if "main" in self.stack and not any(t in self.stack for t in ("nav", "script", "style")):
            self.main_text.append(data)


def _parse(html):
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _norm(parts):
    return " ".join("".join(parts).split())


def _embedded_plies(page):
    """Every ply list found in the page's JSON scripts."""
    found = []
    for raw in page.json_scripts:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            data = data.get("plies")
        if isinstance(data, list) and all(isinstance(item, dict) for item in data):
            found.append(data)
    return found


def _board_attrs(html):
    """(data-board-theme, data-coordinates) of every element carrying them."""
    return [
        (attrs.get("data-board-theme"), attrs.get("data-coordinates"))
        for attrs in _parse(html).elements
        if "data-board-theme" in attrs or "data-coordinates" in attrs
    ]


def _as_attr(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).lower()


def _all_games_links(html):
    return [
        link["href"] for link in _parse(html).links
        if link["in_main"] and not link["in_nav"] and urlsplit(link["href"]).path == "/games"
    ]


# -------------------------------------------------------------------- tests


def test_game_page_renders(data_dir):
    seeded = _seed(data_dir)
    client = _client(data_dir)
    moves = seeded["moves"]
    assert moves, "the seeded game has no moves"

    response = client.get(f"/games/{seeded['game_id']}")

    assert response.status_code == 200, response.status_code
    page = _parse(response.text)

    # The game card: both players with their ratings, ECO and opening.
    main_text = _norm(page.main_text)
    for fact in (seeded["username"], seeded["opponent_name"],
                 seeded["player_rating"], seeded["opponent_rating"],
                 seeded["eco"], seeded["opening_name"]):
        if fact not in (None, ""):
            assert str(fact) in main_text, (fact, main_text)

    # The move list: one entry per ply, each with its SAN.
    by_ply = {}
    for entry in page.entries:
        by_ply.setdefault(entry["ply"], []).append(_norm(entry["text"]))
    assert set(by_ply) == {str(move["ply"]) for move in moves}, sorted(by_ply)
    for move in moves:
        texts = by_ply[str(move["ply"])]
        assert any(move["san"] in text for text in texts), (move, texts)

    # A badge on the blunder, and no badge on a move that is not flagged.
    blunders = [move for move in moves if move["quality"] == "blunder"]
    assert blunders
    for move in blunders:
        assert any("??" in text for text in by_ply[str(move["ply"])]), (move, by_ply[str(move["ply"])])
    for move in moves:
        if move["quality"] is None:
            assert all("?" not in text for text in by_ply[str(move["ply"])]), (move, by_ply[str(move["ply"])])

    # The ply data is embedded: one object per ply, in game order.
    sans = [move["san"] for move in moves]
    embedded = _embedded_plies(page)
    assert any([ply.get("san") for ply in plies] == sans for plies in embedded), embedded

    # An unknown id gives 404.
    missing = client.get(f"/games/{seeded['unknown_id']}")

    assert missing.status_code == 404, missing.status_code


def test_board_settings_applied(data_dir):
    seeded = _seed(data_dir)
    settings = Settings.load()
    theme = settings.get("ui.board_theme")
    coordinates = settings.get("ui.coordinates")
    assert theme != "blue", "the default board theme must differ from the one switched to"
    url = f"/games/{seeded['game_id']}"

    default_page = _client(data_dir).get(url)

    assert default_page.status_code == 200, default_page.status_code
    attrs = _board_attrs(default_page.text)
    assert attrs, "no element carries the board theme or coordinates"
    assert {a[0] for a in attrs if a[0] is not None} == {theme}, attrs
    assert {a[1].lower() for a in attrs if a[1] is not None} == {_as_attr(coordinates)}, attrs

    _set(ui__board_theme="blue")
    blue_page = _client(data_dir).get(url)

    assert blue_page.status_code == 200, blue_page.status_code
    attrs = _board_attrs(blue_page.text)
    assert {a[0] for a in attrs if a[0] is not None} == {"blue"}, attrs
    assert {a[1].lower() for a in attrs if a[1] is not None} == {_as_attr(coordinates)}, attrs


def test_back_link_keeps_filters(data_dir):
    seeded = _seed(data_dir)
    client = _client(data_dir)
    url = f"/games/{seeded['game_id']}"

    # `back=time_class%3Dblitz`, as the list sends it.
    kept = client.get(f"{url}?back=time_class%3Dblitz")

    assert kept.status_code == 200, kept.status_code
    links = _all_games_links(kept.text)
    assert links, "no 'All games' link in <main>"
    assert all(href == "/games?time_class=blitz" for href in links), links

    for back in ("https://evil.example/games?time_class=blitz", "//evil.example/games"):
        response = client.get(url, params={"back": back})

        assert response.status_code == 200, (back, response.status_code)
        links = _all_games_links(response.text)
        assert links, (back, "no 'All games' link in <main>")
        assert all(href == "/games" for href in links), (back, links)


# ------------------------------------------- plan 017 M4 (K2, K3): analysis

# Markup assumptions for the analysis panels (the milestone names the panels,
# not their markup), kept in one place:
# - the evaluation graph is an element carrying `data-eval-graph`; each of its
#   points is an element carrying `data-graph-ply="<n>"`, n being `moves.ply`;
#   a point is clickable when it is an <a> or <button>, has role="button" or
#   has a `tabindex`;
# - the eval bar is an element carrying `data-eval-bar`;
# - the engine-lines panel is an element carrying `data-engine-lines`;
# - the engine-facts card of a move is an element carrying
#   `data-engine-facts="<n>"`, n being that move's `moves.ply`, with some text;
# - the not-analysed note is an element carrying `data-not-analysed`, with
#   some text.
# The unanalysed game is inserted by hand into the seeded profile, with the
# columns tests/test_games.py uses, and `analyzed_at` left NULL.

_POINT_TAGS = {"a", "button"}


class _Panels(HTMLParser):
    """Tag and attributes of every element, and the text inside marked elements."""

    MARKS = ("data-engine-facts", "data-not-analysed")

    def __init__(self):
        super().__init__()
        self.elements = []  # (tag, attrs)
        self.texts = {mark: [] for mark in self.MARKS}  # (value, [text]) per marked element
        self._open = []  # (tag, mark, record, nesting)

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        self.elements.append((tag, attrs))
        if tag in VOID_TAGS:
            return
        for item in self._open:
            if item[0] == tag:
                item[3][0] += 1
        for mark in self.MARKS:
            if mark in attrs:
                record = (attrs[mark], [])
                self.texts[mark].append(record)
                self._open.append((tag, mark, record, [1]))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        still_open = []
        for item in self._open:
            if item[0] == tag:
                item[3][0] -= 1
                if item[3][0] == 0:
                    continue
            still_open.append(item)
        self._open = still_open

    def handle_data(self, data):
        for _tag, _mark, record, _nesting in self._open:
            record[1].append(data)

    def with_attr(self, name):
        return [(tag, attrs) for tag, attrs in self.elements if name in attrs]


def _panels(html):
    page = _Panels()
    page.feed(html)
    page.close()
    return page


def _clickable(tag, attrs):
    return tag in _POINT_TAGS or attrs.get("role", "").lower() == "button" or "tabindex" in attrs


def _add_unanalysed_game(data_dir):
    """One game with three plies and no analysis, in the seeded profile; returns its id."""
    import chess

    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        profile_id = conn.execute("SELECT id FROM profiles").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
            " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
            " analyzed_at, analysis_engine_key)"
            " VALUES (?, 'unanalysed-1', '2026-12-10T10:00:00Z', 'white', 'win', 'rapid', '600+5',"
            " 1500, 'opp-unanalysed', 1500, 'Italian Game', '', NULL, NULL)",
            (profile_id,),
        )
        game_id = cursor.lastrowid
        board = chess.Board()
        for ply, uci in enumerate(("e2e4", "e7e5", "g1f3"), start=1):
            move = chess.Move.from_uci(uci)
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, quality)"
                " VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (game_id, ply, "white" if board.turn == chess.WHITE else "black",
                 board.san(move), uci, board.fen()),
            )
            board.push(move)
        conn.commit()
    finally:
        conn.close()
    return game_id


def test_analysis_panels(data_dir):
    seeded = _seed(data_dir)
    moves = seeded["moves"]
    blunders = [move for move in moves if move["quality"] == "blunder"]
    assert moves and blunders

    response = _client(data_dir).get(f"/games/{seeded['game_id']}")

    assert response.status_code == 200, response.status_code
    page = _panels(response.text)

    # The graph: one clickable point per ply, nothing more and nothing less.
    assert page.with_attr("data-eval-graph"), "no evaluation graph"
    points = page.with_attr("data-graph-ply")
    point_plies = sorted(attrs["data-graph-ply"] for _tag, attrs in points)
    assert point_plies == sorted(str(move["ply"]) for move in moves), point_plies
    not_clickable = [(tag, attrs) for tag, attrs in points if not _clickable(tag, attrs)]
    assert not not_clickable, not_clickable

    # The eval bar and the engine lines.
    assert page.with_attr("data-eval-bar"), "no eval bar"
    assert page.with_attr("data-engine-lines"), "no engine lines"

    # The engine-facts card of the blunder, with content.
    cards = {value: _norm(text) for value, text in page.texts["data-engine-facts"]}
    for move in blunders:
        assert str(move["ply"]) in cards, (move, sorted(cards))
        assert cards[str(move["ply"])], (move, "empty engine-facts card")

    # An analysed game shows no not-analysed note.
    assert not page.with_attr("data-not-analysed")


def test_unanalysed_game_page(data_dir):
    _seed(data_dir)
    game_id = _add_unanalysed_game(data_dir)

    response = _client(data_dir).get(f"/games/{game_id}")

    assert response.status_code == 200, response.status_code
    page = _panels(response.text)

    # The not-analysed note is there, with text.
    notes = page.texts["data-not-analysed"]
    assert notes, "no not-analysed note"
    assert any(_norm(text) for _value, text in notes), notes

    # No graph, no graph points and no engine lines.
    assert not page.with_attr("data-eval-graph"), page.with_attr("data-eval-graph")
    assert not page.with_attr("data-graph-ply"), page.with_attr("data-graph-ply")
    assert not page.with_attr("data-engine-lines"), page.with_attr("data-engine-lines")


def test_licences_and_sprites():
    import re as _re
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parents[2]
    static = root / "src" / "chess_coach" / "web" / "static"
    names = [path.name.lower() for path in static.rglob("*")]
    assert "staunty.svg" not in names and "standard.svg" not in names
    for svg in static.rglob("*.svg"):
        text = svg.read_text(encoding="utf-8", errors="replace").lower()
        # cm-chessboard's own sprites carry this title, and staunty names itself.
        assert "cm-chessboard pieces and markers sprite" not in text, svg
        assert "staunty" not in text, svg
    sprite = static / "pieces" / "cburnett.svg"
    assert sprite.is_file(), sprite
    ids = set(_re.findall(r'<g id="([wb][kqrbnp])"', sprite.read_text(encoding="utf-8")))
    assert ids == {color + piece for color in "wb" for piece in "kqrbnp"}
    licences = (root / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8")
    assert "cm-chessboard" in licences
    assert "cburnett" in licences.lower()
    # BSD 3-Clause wants its text, not only its name, shipped with the drawings.
    assert "Redistribution and use" in sprite.read_text(encoding="utf-8")


# ------------------------- plan 017 M5 (K3, K4): keys, links, accessibility

# Markup assumptions for M5 (the milestone names the behaviour, not the
# markup), kept in one place:
# - the current move is the move-list entry (`data-ply="<n>"`) that carries
#   `aria-current` with a value other than "false"; exactly one entry carries
#   it when a move is current, none when the start position is current;
# - the shortcuts dialog is a <dialog> element or an element with
#   role="dialog" that carries `data-shortcuts`; each key it lists is written
#   in a <kbd> element inside it;
# - the move announcer is an element with `aria-live` set to "polite" or
#   "assertive".


class _A11y(HTMLParser):
    """Tag and attributes of every element, and the <kbd> texts inside the shortcuts dialog."""

    def __init__(self):
        super().__init__()
        self.elements = []  # (tag, attrs)
        self.dialogs = []  # list of <kbd> texts, one list per shortcuts dialog
        self._stack = []  # (tag, is_dialog)
        self._kbd = None

    def _in_dialog(self):
        return any(is_dialog for _tag, is_dialog in self._stack)

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        self.elements.append((tag, attrs))
        if tag in VOID_TAGS:
            return
        is_dialog = "data-shortcuts" in attrs and (
            tag == "dialog" or attrs.get("role", "").lower() == "dialog")
        if is_dialog and not self._in_dialog():
            self.dialogs.append([])
        self._stack.append((tag, is_dialog))
        if tag == "kbd" and self._in_dialog():
            self._kbd = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "kbd" and self._kbd is not None:
            self.dialogs[-1].append(_norm(self._kbd))
            self._kbd = None
        if any(t == tag for t, _d in self._stack):
            while self._stack:
                if self._stack.pop()[0] == tag:
                    break

    def handle_data(self, data):
        if self._kbd is not None:
            self._kbd.append(data)


def _a11y(html):
    page = _A11y()
    page.feed(html)
    page.close()
    return page


def _current_plies(html):
    """The data-ply values of the move-list entries marked as current."""
    return sorted(
        attrs["data-ply"] for _tag, attrs in _a11y(html).elements
        if "data-ply" in attrs and "aria-current" in attrs
        and attrs["aria-current"].lower() != "false"
    )


def test_ply_link(data_dir):
    seeded = _seed(data_dir)
    moves = seeded["moves"]
    assert len(moves) >= 3, "the seeded game has fewer than three plies"
    last_ply = str(max(move["ply"] for move in moves))
    client = _client(data_dir)
    url = f"/games/{seeded['game_id']}"

    third = client.get(f"{url}?ply=3")

    assert third.status_code == 200, third.status_code
    assert _current_plies(third.text) == ["3"], _current_plies(third.text)

    # Past the end: the last position, no error.
    beyond = client.get(f"{url}?ply=999")

    assert beyond.status_code == 200, beyond.status_code
    assert _current_plies(beyond.text) == [last_ply], (_current_plies(beyond.text), last_ply)

    # Before the start: the start position (no move current), no error.
    before = client.get(f"{url}?ply=-1")

    assert before.status_code == 200, before.status_code
    assert _current_plies(before.text) == [], _current_plies(before.text)


def test_keys_dialog(data_dir):
    seeded = _seed(data_dir)

    response = _client(data_dir).get(f"/games/{seeded['game_id']}")

    assert response.status_code == 200, response.status_code
    page = _a11y(response.text)

    # The shortcuts dialog, with every key written in a <kbd>.
    assert len(page.dialogs) == 1, page.dialogs
    keys = page.dialogs[0]
    assert keys, "the shortcuts dialog lists no key"
    assert all(keys), ("an empty <kbd> in the shortcuts dialog", keys)
    # Every key of the plan's M5 list is there: arrows, Home/End, f, a, z, ? and Esc.
    written = {key.strip() for key in keys}
    for expected in ("←", "→", "↑", "↓", "Home", "End", "f", "a", "z", "?", "Esc"):
        assert expected in written, (expected, sorted(written))

    # The move announcer.
    live = [attrs for _tag, attrs in page.elements
            if attrs.get("aria-live", "").lower() in ("polite", "assertive")]
    assert live, "no aria-live move announcer"


# ------------------------- plan 017 M6 (K2, K4): sounds and piece sets

# Markup assumptions for M6 (the milestone names the behaviour, not the
# markup), kept in one place:
# - the page carries `ui.sounds` as `data-sounds="<true|false>"` on some
#   element (compared case-insensitively, as `data-coordinates`);
# - a sound file is referenced by its URL, written in the page's HTML (an
#   attribute or an inline script/JSON) as an absolute path or full URL that
#   ends in `.ogg` or `.mp3`; with sounds on there are at least two (the move
#   and the capture sound);
# - the piece sprite is referenced by its URL, written in the page's HTML as an
#   absolute path or full URL ending in `/<ui.piece_set>.svg`; the sprite
#   holds one `<g id="..">` per piece, as cburnett.svg does (M3, K5);
# - the settings page `/settings` offers `ui.piece_set` through a control named
#   `ui.piece_set`: a <select> whose <option>s carry the choices as `value`, or
#   radio inputs of that name, one per choice.

_SOUND_URL = re.compile(r"""(?:https?://[^"'\s()<>,]+|/[^"'\s()<>,]*)\.(?:ogg|mp3)\b""", re.I)


def _sprite_urls(html, piece_set):
    pattern = re.compile(
        r"""(?:https?://[^"'\s()<>,]+|/[^"'\s()<>,]*)/""" + re.escape(piece_set) + r"""\.svg\b""",
        re.I,
    )
    return sorted(set(pattern.findall(html)))


def _data_values(html, name):
    return [attrs[name] for attrs in _parse(html).elements if name in attrs]


def _piece_set_choices(html):
    """The values offered by the `ui.piece_set` control(s) of a page."""
    elements = []  # (tag, attrs, index of the nearest open <select> named ui.piece_set)

    class _Choices(HTMLParser):
        def __init__(self):
            super().__init__()
            self.open_select = []

        def handle_starttag(self, tag, attrs):
            attrs = {k: (v if v is not None else "") for k, v in attrs}
            inside = bool(self.open_select) and self.open_select[-1]
            elements.append((tag, attrs, inside))
            if tag == "select":
                self.open_select.append(attrs.get("name") == "ui.piece_set")

        def handle_endtag(self, tag):
            if tag == "select" and self.open_select:
                self.open_select.pop()

    parser = _Choices()
    parser.feed(html)
    parser.close()
    values = set()
    for tag, attrs, inside in elements:
        if tag == "option" and inside:
            values.add(attrs.get("value", ""))
        if (tag == "input" and attrs.get("type", "").lower() == "radio"
                and attrs.get("name") == "ui.piece_set"):
            values.add(attrs.get("value", ""))
    return values


def test_sounds_setting(data_dir):
    seeded = _seed(data_dir)
    url = f"/games/{seeded['game_id']}"

    _set(ui__sounds=True)
    client = _client(data_dir)
    on_page = client.get(url)

    assert on_page.status_code == 200, on_page.status_code
    flags = _data_values(on_page.text, "data-sounds")
    assert flags, "no element carries data-sounds"
    assert {value.lower() for value in flags} == {"true"}, flags
    sound_urls = sorted(set(_SOUND_URL.findall(on_page.text)))
    assert len(sound_urls) >= 2, ("expected the move and the capture sound", sound_urls)
    for sound_url in sound_urls:
        response = client.get(sound_url)
        assert response.status_code == 200, (sound_url, response.status_code)
        assert response.content, (sound_url, "empty sound file")

    _set(ui__sounds=False)
    off_page = _client(data_dir).get(url)

    assert off_page.status_code == 200, off_page.status_code
    assert _SOUND_URL.findall(off_page.text) == [], _SOUND_URL.findall(off_page.text)
    assert "/sounds/" not in off_page.text
    flags = _data_values(off_page.text, "data-sounds")
    assert {value.lower() for value in flags} <= {"false"}, flags


def test_piece_sets(data_dir):
    seeded = _seed(data_dir)
    client = _client(data_dir)

    # The choices offered for ui.piece_set: exactly these three.
    settings_page = client.get("/settings")

    assert settings_page.status_code == 200, settings_page.status_code
    choices = _piece_set_choices(settings_page.text)
    assert choices == {"cburnett", "fantasy", "spatial"}, choices

    # Each choice is accepted by the settings.
    for piece_set in ("cburnett", "fantasy", "spatial"):
        settings = Settings.load()
        settings.set("ui.piece_set", piece_set)
        assert settings.get("ui.piece_set") == piece_set

    # Choosing spatial makes the game page load the spatial sprite.
    _set(ui__piece_set="spatial")
    client = _client(data_dir)
    page = client.get(f"/games/{seeded['game_id']}")

    assert page.status_code == 200, page.status_code
    spatial_urls = _sprite_urls(page.text, "spatial")
    assert spatial_urls, "the game page references no spatial sprite"
    assert _sprite_urls(page.text, "cburnett") == [], _sprite_urls(page.text, "cburnett")
    assert _sprite_urls(page.text, "fantasy") == [], _sprite_urls(page.text, "fantasy")
    for sprite_url in spatial_urls:
        sprite = client.get(sprite_url)
        assert sprite.status_code == 200, (sprite_url, sprite.status_code)
        ids = set(re.findall(r'<g id="([wb][kqrbnp])"', sprite.text))
        assert ids == {color + piece for color in "wb" for piece in "kqrbnp"}, (sprite_url, ids)

    # The licences name both new sets.
    root = Path(__file__).resolve().parents[2]
    licences = (root / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8").lower()
    assert "fantasy" in licences
    assert "spatial" in licences


def test_sound_licence():
    root = Path(__file__).resolve().parents[2]
    sounds = root / "src" / "chess_coach" / "web" / "static" / "sounds"
    shipped = sorted(path.name for path in sounds.iterdir() if path.is_file()) if sounds.is_dir() else []
    assert shipped, "no sound files are shipped"
    licences = (root / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8")
    # The Kenney section: from its heading to the next heading of the same level.
    match = re.search(r"^(#+)[^\n]*Kenney[^\n]*\n(.*?)(?=^\1 |\Z)", licences, re.M | re.S)
    assert match, "THIRD_PARTY_LICENSES.md has no Kenney section"
    section = match.group(0)
    assert "Impact Sounds" in section and "CC0" in section, section
    for name in shipped:
        assert name in section, (name, "is not listed under the Kenney pack")


# ------------------------- plan 025 M5 (K1-K3): the explanation card

# Markup assumptions for plan 025 M5 (the milestone names the card's parts
# after the mockup, not their markup), kept in one place:
# - the card of a flagged player move that has a mistakes row is the element
#   carrying `data-move-card="<n>"`, n being `moves.ply`; one per such ply;
# - the category chip, inside the card, carries `data-category="<key>"` (the
#   rule category of the mistakes row) and its text is the category's name,
#   `i18n.t("category.<key>", <ui.language>)`;
# - the "Explained by Claude" mark, inside the card, carries `data-claude-mark`;
# - the explanation text, inside the card, is the element carrying
#   `data-explanation-text`;
# - the status line, inside the card, carries `data-explanation-status="<s>"`,
#   s being `no_key`, `budget`, `pending`, `failed_check` or `refused`, and has
#   some text (the wording is not checked);
# - the engine facts box is the element carrying `data-engine-facts="<n>"`
#   (plan 017 M4), inside the card or the card itself.
# The seeded profile (`tools/seed_ui_data.py`, plan 025 M5) holds an `ok`
# explanation under the current hash for a flagged move of the first seeded
# game. These tests never change the settings that enter the hash (`ai.model`,
# `ai.explanation_language`, `ui.language`); a `failed_check` or `refused` row
# is made by changing that row's status, so it keeps the current hash.

HIDDEN_TEXT = "Hidden explanation text 7f3a must never reach the page"


class _Node:
    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = attrs
        self.children = []
        self.parts = []  # text of the element and its descendants, scripts excluded

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


class _Tree(HTMLParser):
    """The page as a tree of elements, each with its text."""

    def __init__(self):
        super().__init__()
        self.root = _Node("#root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        node = _Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if any(node.tag == tag for node in self.stack[1:]):
            while len(self.stack) > 1:
                if self.stack.pop().tag == tag:
                    break

    def handle_data(self, data):
        if any(node.tag in ("script", "style") for node in self.stack):
            return
        for node in self.stack[1:]:
            node.parts.append(data)


def _tree(html):
    tree = _Tree()
    tree.feed(html)
    tree.close()
    return tree.root


def _within(node, name, value=None):
    """The node itself and its descendants that carry attribute `name` (with `value`, if given)."""
    return [n for n in node.walk() if name in n.attrs and (value is None or n.attrs[name] == value)]


def _outside_review(node, name):
    """Like `_within`, but skipping each note's coach review (`data-note-review`), which has its own
    category chip and Claude mark (plan 029 M6)."""
    if "data-note-review" in node.attrs:
        return []
    found = [node] if name in node.attrs else []
    for child in node.children:
        found += _outside_review(child, name)
    return found


def _move_card(html, ply):
    cards = _within(_tree(html), "data-move-card", str(ply))
    assert len(cards) == 1, (ply, len(cards), "cards for this ply")
    return cards[0]


def _texts(nodes):
    return [_norm(node.parts) for node in nodes]


def _ok_explanation(data_dir):
    """The seeded `ok` explanation: its id, game, ply, text and the ply's rule category."""
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        row = conn.execute(
            "SELECT e.id, e.game_id, e.ply, e.text, mk.category FROM explanations e"
            " JOIN mistakes mk ON mk.game_id = e.game_id AND mk.ply = e.ply"
            " WHERE e.status = 'ok' ORDER BY e.id LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "the seed holds no ok explanation with a mistakes row"
    explanation_id, game_id, ply, text, category = row
    assert text, "the seeded ok explanation has no text"
    return {"id": explanation_id, "game_id": game_id, "ply": ply, "text": text, "category": category}


def _unexplained_ply(data_dir):
    """(game id, ply) of a flagged player move with a mistakes row and no explanation."""
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        row = conn.execute(
            "SELECT mk.game_id, mk.ply FROM mistakes mk"
            " JOIN moves m ON m.game_id = mk.game_id AND m.ply = mk.ply"
            " JOIN games g ON g.id = mk.game_id"
            " WHERE m.quality IN ('inaccuracy', 'mistake', 'blunder') AND m.color = g.color"
            " AND NOT EXISTS (SELECT 1 FROM explanations e WHERE e.game_id = mk.game_id AND e.ply = mk.ply)"
            " ORDER BY mk.game_id, mk.ply LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "the seed holds no flagged player move without an explanation"
    return row


def _set_explanation(data_dir, explanation_id, status, text):
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        conn.execute("UPDATE explanations SET status = ?, text = ? WHERE id = ?", (status, text, explanation_id))
        conn.commit()
    finally:
        conn.close()


def _use_up_budget():
    """Sets the monthly budget to 1 USD and records 1 USD of spend this month."""
    from datetime import datetime

    from chess_coach import db
    from chess_coach.ai import spend
    from chess_coach.ai.client import Usage

    _set(ai__monthly_budget_usd=1.0)
    conn = db.connect()
    try:
        usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, 1.0, Settings.load().get("ai.model"), 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()


def _status_card(html, ply):
    """Checks a card without a usable explanation; returns (status values, status text)."""
    card = _move_card(html, ply)
    facts = _within(card, "data-engine-facts", str(ply))
    assert facts, (ply, "no engine facts in the card")
    assert all(_texts(facts)), (ply, "empty engine facts")
    assert _outside_review(card, "data-claude-mark") == [], (ply, "a Claude mark without an ok text")
    assert [t for t in _texts(_within(card, "data-explanation-text")) if t] == [], (ply, "an explanation text shown")
    statuses = _within(card, "data-explanation-status")
    texts = _texts(statuses)
    assert all(texts), (ply, "an empty status line")
    return [node.attrs["data-explanation-status"] for node in statuses], " ".join(texts)


def test_explanation_card(data_dir):
    from chess_coach import i18n

    _seed(data_dir)
    _set(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)
    ok = _ok_explanation(data_dir)
    language = Settings.load().get("ui.language")

    response = _client(data_dir).get(f"/games/{ok['game_id']}")

    assert response.status_code == 200, response.status_code
    card = _move_card(response.text, ok["ply"])
    # The stored text, whole.
    assert _texts(_within(card, "data-explanation-text")) == [_norm([ok["text"]])], _norm(card.parts)
    # The category chip: the rule category and its name.
    chips = _outside_review(card, "data-category")
    assert [chip.attrs["data-category"] for chip in chips] == [ok["category"]], [c.attrs for c in chips]
    assert _texts(chips) == [i18n.t(f"category.{ok['category']}", language)], _texts(chips)
    # The "Explained by Claude" mark.
    marks = _outside_review(card, "data-claude-mark")
    assert marks, "no Claude mark on the card of the explained move"
    assert any(_texts(marks)), "the Claude mark has no text"


def test_explanation_status(data_dir):
    _seed(data_dir)
    # The seed explains its only flagged player move with a mistakes row: drop that, so one waits.
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        conn.execute("DELETE FROM explanations")
        conn.commit()
    finally:
        conn.close()
    game_id, ply = _unexplained_ply(data_dir)
    url = f"/games/{game_id}"
    seen = {}

    # No API key.
    _set(ai__api_key="", ai__monthly_budget_usd=100.0)
    response = _client(data_dir).get(url)

    assert response.status_code == 200, response.status_code
    statuses, seen["no_key"] = _status_card(response.text, ply)
    assert statuses == ["no_key"], statuses

    # A key and budget left, but no explanation yet.
    _set(ai__api_key="sk-test")
    response = _client(data_dir).get(url)

    assert response.status_code == 200, response.status_code
    statuses, seen["pending"] = _status_card(response.text, ply)
    assert statuses == ["pending"], statuses

    # A key, and this month's budget used up.
    _use_up_budget()
    response = _client(data_dir).get(url)

    assert response.status_code == 200, response.status_code
    statuses, seen["budget"] = _status_card(response.text, ply)
    assert statuses == ["budget"], statuses

    # Each status reads differently.
    assert len(set(seen.values())) == 3, seen


def test_failed_check_hidden(data_dir):
    _seed(data_dir)
    _set(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)
    ok = _ok_explanation(data_dir)
    url = f"/games/{ok['game_id']}"
    seen = {}

    for status in ("failed_check", "refused"):
        _set_explanation(data_dir, ok["id"], status, HIDDEN_TEXT)
        response = _client(data_dir).get(url)

        assert response.status_code == 200, (status, response.status_code)
        # The stored text appears nowhere in the page, embedded data included.
        assert HIDDEN_TEXT not in response.text, status
        statuses, seen[status] = _status_card(response.text, ok["ply"])
        assert statuses == [status], (status, statuses)

    # The fact-check status and the declined status read differently.
    assert seen["failed_check"] != seen["refused"], seen


# ------------------------- plan 029 M4 (K1-K3): key moments and note boxes

# Markup assumptions for plan 029 M4 (the milestone names the list and the
# form after the mockup, not their markup), kept in one place:
# - the "Key moments" list is the one element carrying `data-key-moments`;
#   each of its entries is an <a> inside it, in the order shown, whose `href`
#   has the query `ply=<n>` (n being `moves.ply`) and either no path or the
#   path `/games/<id>`;
# - a note form is a <form> whose `action` or `hx-post` has the path
#   `/games/<id>/notes/<n>` (plan 029 M2's route), holding a <textarea
#   name="text"> whose content is the stored note (empty when none);
# - the key moments a page must show are those of
#   `notes.game_key_moments(conn, game_id, settings)` (plan 029 M2), each a
#   mapping with a `ply` key; a note is stored with
#   `notes.save_note(conn, game_id, ply, text, settings)`.

_NOTE_ACTION = re.compile(r"^/games/(\d+)/notes/(\d+)/?$")


def _key_moment_plies(game_id):
    from chess_coach import db, notes

    conn = db.connect()
    try:
        moments = notes.game_key_moments(conn, game_id, Settings.load())
    finally:
        conn.close()
    return sorted(moment["ply"] for moment in moments)


def _save_note(game_id, ply, text):
    from chess_coach import db, notes

    conn = db.connect()
    try:
        notes.save_note(conn, game_id, ply, text, Settings.load())
        conn.commit()
    finally:
        conn.close()


def _key_moment_links(root):
    """The hrefs of the links in the key moments list(s), in page order, and the number of lists."""
    lists = _within(root, "data-key-moments")
    hrefs = [node.attrs.get("href", "") for lst in lists for node in lst.walk() if node.tag == "a"]
    return lists, hrefs


def _note_forms(root, game_id):
    """{ply: [form node, ...]} for every note form of this game."""
    forms = {}
    for node in root.walk():
        if node.tag != "form":
            continue
        for attr in ("action", "hx-post"):
            match = _NOTE_ACTION.match(urlsplit(node.attrs.get(attr, "")).path)
            if match and int(match.group(1)) == game_id:
                forms.setdefault(int(match.group(2)), []).append(node)
                break
    return forms


def _boxes(form):
    return [node for node in form.walk() if node.tag == "textarea" and node.attrs.get("name") == "text"]


def _game_with_key_moments():
    """The first seeded game with key moments (the seed's blunders of games 1 and 2 are the opponent's)."""
    from chess_coach import db

    conn = db.connect()
    try:
        ids = [row[0] for row in conn.execute("SELECT id FROM games WHERE analyzed_at IS NOT NULL ORDER BY id")]
    finally:
        conn.close()
    return next((game_id for game_id in ids if _key_moment_plies(game_id)), ids[0] if ids else None)


def test_key_moments_list(data_dir):
    from urllib.parse import parse_qs

    _seed(data_dir)
    game_id = _game_with_key_moments()
    plies = _key_moment_plies(game_id)
    assert plies, "the seeded analysed game has no key moments"

    response = _client(data_dir).get(f"/games/{game_id}")

    assert response.status_code == 200, response.status_code
    root = _tree(response.text)

    # One list, one link per key moment, in ply order, each to `?ply=` of its move.
    lists, hrefs = _key_moment_links(root)
    assert len(lists) == 1, (len(lists), "key moments lists")
    linked = []
    for href in hrefs:
        parts = urlsplit(href)
        assert parts.path in ("", f"/games/{game_id}"), href
        ply = parse_qs(parts.query).get("ply")
        assert ply is not None and len(ply) == 1, href
        linked.append(int(ply[0]))
    assert linked == plies, (linked, plies)

    # A note form, with its text box, on each key moment.
    forms = _note_forms(root, game_id)
    for ply in plies:
        assert ply in forms, (ply, sorted(forms))
        assert any(_boxes(form) for form in forms[ply]), (ply, "a note form without a text box")


def test_note_shown(data_dir):
    _seed(data_dir)
    game_id = _game_with_key_moments()
    plies = _key_moment_plies(game_id)
    assert plies, "the seeded analysed game has no key moments"
    ply = plies[-1]
    text = "Push the queenside pawns and open the c file"
    _save_note(game_id, ply, text)

    def box_texts():
        response = _client(data_dir).get(f"/games/{game_id}?ply={ply}")
        assert response.status_code == 200, response.status_code
        forms = _note_forms(_tree(response.text), game_id)
        assert ply in forms, (ply, sorted(forms))
        return [_norm(box.parts) for form in forms[ply] for box in _boxes(form)]

    # The stored note in its box, on its move.
    assert text in box_texts(), box_texts()

    # After a settings change the ply is no longer a key moment; the note still shows.
    _set(notes__key_moments=0)
    assert ply not in _key_moment_plies(game_id), "the ply is still a key moment"
    assert text in box_texts(), box_texts()


def test_no_key_moments_unanalysed(data_dir):
    _seed(data_dir)
    game_id = _add_unanalysed_game(data_dir)

    response = _client(data_dir).get(f"/games/{game_id}")

    assert response.status_code == 200, response.status_code
    root = _tree(response.text)
    assert _within(root, "data-key-moments") == [], "a key moments list on an unanalysed game"
    assert _note_forms(root, game_id) == {}, sorted(_note_forms(root, game_id))
    assert [n for n in root.walk() if n.tag == "textarea" and n.attrs.get("name") == "text"] == [], \
        "a note box on an unanalysed game"


# ------------------------- plan 029 M6 (K4): the coach review under the note

# Markup assumptions for plan 029 M6 (the milestone names the review's parts,
# not their markup), kept in one place:
# - the review block of a note is the one element carrying
#   `data-note-review="<n>"`, n being the note's ply;
# - inside it: the plan category chip carries `data-category="<key>"` and its
#   text is `i18n.t("category.<key>", <ui.language>)`; the agreement chip
#   carries `data-agrees="true"` or `data-agrees="false"` and has some text;
#   the review text is the element carrying `data-review-text`; the
#   "Explained by Claude" mark carries `data-claude-mark`;
# - a status line inside it carries `data-review-status="<s>"`, s being
#   `no_key`, `budget`, `pending`, `not_key_moment`, `failed_check` or
#   `refused`, and has some text (the wording is not checked).
# The seeded profile (`tools/seed_ui_data.py`, plan 029 M6) holds one note and
# one `ok` review of it under its current hash. The test changes that row's
# category, agreement, status and text, which leave the hash as it is, and
# never the settings that enter the hash before it deletes the row.

HIDDEN_REVIEW = "Hidden review text 9c2e must never reach the page"


def _seeded_review():
    from chess_coach import db

    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT r.id, r.game_id, r.ply, r.text FROM note_reviews r"
            " JOIN notes n ON n.game_id = r.game_id AND n.ply = r.ply"
            " WHERE r.status = 'ok' ORDER BY r.id LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "the seed holds no ok review of a stored note"
    review_id, game_id, ply, text = row
    assert text, "the seeded ok review has no text"
    return {"id": review_id, "game_id": game_id, "ply": ply, "text": text}


def _update_review(review_id, **columns):
    from chess_coach import db

    conn = db.connect()
    try:
        for name, value in columns.items():
            conn.execute(f"UPDATE note_reviews SET {name} = ? WHERE id = ?", (value, review_id))
        conn.commit()
    finally:
        conn.close()


def _review_block(html, ply):
    blocks = _within(_tree(html), "data-note-review", str(ply))
    assert len(blocks) == 1, (ply, len(blocks), "review blocks for this note")
    return blocks[0]


def _review_status(html, ply):
    """Checks a review block without a usable review; returns (status values, status text)."""
    block = _review_block(html, ply)
    assert _within(block, "data-claude-mark") == [], (ply, "a Claude mark without an ok review")
    assert [t for t in _texts(_within(block, "data-review-text")) if t] == [], (ply, "a review text shown")
    statuses = _within(block, "data-review-status")
    texts = _texts(statuses)
    assert all(texts), (ply, "an empty status line")
    return [node.attrs["data-review-status"] for node in statuses], " ".join(texts)


def test_note_review_shown(data_dir):
    from chess_coach import db, i18n

    _seed(data_dir)
    _set(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)
    review = _seeded_review()
    language = Settings.load().get("ui.language")
    url = f"/games/{review['game_id']}?ply={review['ply']}"

    def page():
        response = _client(data_dir).get(url)
        assert response.status_code == 200, response.status_code
        return response.text

    # An ok review that agrees: category, agreement chip, text and the Claude mark.
    _update_review(review["id"], category="aimless_plan", agrees=1)
    block = _review_block(page(), review["ply"])
    chips = _within(block, "data-category")
    assert [chip.attrs["data-category"] for chip in chips] == ["aimless_plan"], [c.attrs for c in chips]
    assert _texts(chips) == [i18n.t("category.aimless_plan", language)], _texts(chips)
    agrees = _within(block, "data-agrees")
    assert [node.attrs["data-agrees"].lower() for node in agrees] == ["true"], [n.attrs for n in agrees]
    agree_text = _texts(agrees)
    assert all(agree_text), "an empty agreement chip"
    assert _texts(_within(block, "data-review-text")) == [_norm([review["text"]])], _norm(block.parts)
    marks = _within(block, "data-claude-mark")
    assert marks and any(_texts(marks)), "no Claude mark on the ok review"
    assert _within(block, "data-review-status") == [], "a status line next to an ok review"

    # The same review differing from the engine: the other chip.
    _update_review(review["id"], category="ignoring_opponent_plan", agrees=0)
    block = _review_block(page(), review["ply"])
    agrees = _within(block, "data-agrees")
    assert [node.attrs["data-agrees"].lower() for node in agrees] == ["false"], [n.attrs for n in agrees]
    assert all(_texts(agrees)) and _texts(agrees) != agree_text, (_texts(agrees), agree_text)
    assert [c.attrs["data-category"] for c in _within(block, "data-category")] == ["ignoring_opponent_plan"]

    seen = {}

    # A failed check or a refusal: its status, and the stored text nowhere on the page.
    for status in ("failed_check", "refused"):
        _update_review(review["id"], status=status, text=HIDDEN_REVIEW)
        html = page()
        assert HIDDEN_REVIEW not in html, status
        statuses, seen[status] = _review_status(html, review["ply"])
        assert statuses == [status], (status, statuses)

    # No review row at all.
    conn = db.connect()
    try:
        conn.execute("DELETE FROM note_reviews")
        conn.commit()
    finally:
        conn.close()

    _set(ai__api_key="")
    statuses, seen["no_key"] = _review_status(page(), review["ply"])
    assert statuses == ["no_key"], statuses

    _set(ai__api_key="sk-test")
    statuses, seen["pending"] = _review_status(page(), review["ply"])
    assert statuses == ["pending"], statuses

    _use_up_budget()
    statuses, seen["budget"] = _review_status(page(), review["ply"])
    assert statuses == ["budget"], statuses

    # Budget again, but the ply is no longer a key moment.
    _set(ai__monthly_budget_usd=100.0, notes__key_moments=0)
    assert review["ply"] not in _key_moment_plies(review["game_id"]), "the ply is still a key moment"
    statuses, seen["not_key_moment"] = _review_status(page(), review["ply"])
    assert statuses == ["not_key_moment"], statuses

    # Each status reads differently.
    assert len(set(seen.values())) == 6, seen


def test_note_review_kept_across_settings(data_dir, monkeypatch):
    """Plan 093 AC-09, AC-11: a stored review stays shown after a model, language or `notes` setting change;
    after a raised review prompt version it is not shown as current."""
    from chess_coach.ai import models as ai_models
    from chess_coach.ai import review as review_module

    _seed(data_dir)
    _set(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)
    review = _seeded_review()
    url = f"/games/{review['game_id']}?ply={review['ply']}"

    def shown():
        response = _client(data_dir).get(url)
        assert response.status_code == 200, response.status_code
        return _texts(_within(_review_block(response.text, review["ply"]), "data-review-text"))

    assert shown() == [_norm([review["text"]])]

    settings = Settings.load()
    other_model = next(m for m in ai_models.ids() if m != settings.get("ai.model"))
    language = settings.get("ui.language")
    _set(ai__model=other_model, ai__explanation_language="pl" if language != "pl" else "en")
    assert shown() == [_norm([review["text"]])]

    settings = Settings.load()
    _set(notes__trend_plies=int(settings.get("notes.trend_plies")) + 2,
         notes__max_chars=int(settings.get("notes.max_chars")) + 100)
    assert review["ply"] in _key_moment_plies(review["game_id"]), "the ply is no longer a key moment"
    assert shown() == [_norm([review["text"]])]

    monkeypatch.setattr(review_module, "PROMPT_VERSION", review_module.PROMPT_VERSION + 1)
    statuses, _text = _review_status(_client(data_dir).get(url).text, review["ply"])
    assert statuses == ["pending"], statuses


# ------------------------------------------------- plan 060: motif chips on the move card (AC-06, AC-13)
#
# API assumptions kept in one place: the chips are elements carrying `data-motif="<set>:<key>"`, their
# text from the catalogue keys `motif.set.<set>` and `motif.<key>`; the tags of a row are written into its
# `details_json` here, as the lenses write them.


def _set_row_motifs(data_dir, game_id, ply, missed=(), allowed=()):
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        rows = conn.execute("SELECT id, details_json FROM mistakes WHERE game_id = ? AND ply = ?",
                            (game_id, ply)).fetchall()
        assert rows, (game_id, ply)
        for row_id, details in rows:
            data = json.loads(details or "{}")
            data["motifs"] = {"missed": list(missed), "allowed": list(allowed)}
            conn.execute("UPDATE mistakes SET details_json = ? WHERE id = ?", (json.dumps(data), row_id))
        conn.commit()
    finally:
        conn.close()


def _flagged_rows(data_dir):
    """{game id: [ply, ...]} of the flagged player moves with a mistakes row."""
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        rows = conn.execute(
            "SELECT DISTINCT mk.game_id, mk.ply FROM mistakes mk"
            " JOIN moves m ON m.game_id = mk.game_id AND m.ply = mk.ply"
            " JOIN games g ON g.id = mk.game_id"
            " WHERE m.quality IN ('inaccuracy', 'mistake', 'blunder') AND m.color = g.color"
            " ORDER BY mk.game_id, mk.ply").fetchall()
    finally:
        conn.close()
    found = {}
    for game_id, ply in rows:
        found.setdefault(game_id, []).append(ply)
    return found


def _chips_of(node):
    return [(n.attrs["data-motif"], _norm(n.parts)) for n in _within(node, "data-motif")]


def test_move_card_motifs(data_dir):
    from chess_coach import i18n

    _seed(data_dir)
    flagged = sorted((game_id, ply) for game_id, plies in _flagged_rows(data_dir).items() for ply in plies)
    assert len(flagged) >= 2, flagged
    (game_id, tagged), (other_game, untagged) = flagged[:2]
    for game, ply in flagged:
        _set_row_motifs(data_dir, game, ply)
    _set_row_motifs(data_dir, game_id, tagged, missed=["pin", "fork"], allowed=["fork", "mate"])
    t = i18n.translator(Settings.load().get("ui.language"))

    response = _client(data_dir).get(f"/games/{game_id}")

    assert response.status_code == 200, response.status_code
    chips = _chips_of(_move_card(response.text, tagged))
    assert [value for value, _ in chips] == ["missed:fork", "missed:pin", "allowed:mate", "allowed:fork"], chips
    for value, text in chips:
        tag_set, _, key = value.partition(":")
        assert text == t(f"motif.set.{tag_set}", motif=t(f"motif.{key}")), (value, text)
    # Other moves of the game carry none.
    root = _tree(response.text)
    assert len(_within(root, "data-motif")) == len(chips), _texts(_within(root, "data-motif"))

    # A flagged move whose row has no tags: no chips.
    other = _client(data_dir).get(f"/games/{other_game}")
    assert other.status_code == 200, other.status_code
    assert _chips_of(_move_card(other.text, untagged)) == []
    assert _within(_tree(other.text), "data-motif") == []


def test_motifs_keep_card_explanation(data_dir):
    _seed(data_dir)
    _set(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)
    ok = _ok_explanation(data_dir)

    for missed, allowed in ((["fork"], ["mate"]), ([], [])):
        _set_row_motifs(data_dir, ok["game_id"], ok["ply"], missed=missed, allowed=allowed)
        response = _client(data_dir).get(f"/games/{ok['game_id']}")
        assert response.status_code == 200, response.status_code
        card = _move_card(response.text, ok["ply"])
        assert _texts(_within(card, "data-explanation-text")) == [_norm([ok["text"]])], (missed, _norm(card.parts))
        assert _within(card, "data-explanation-status") == [], missed
