"""Mistakes explorer page (plan 038 M6, K1-K7, K12)."""

import json
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import chess
import pytest
from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db
from chess_coach.lenses import dictionary
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 038 M6 fixes the route `/mistakes`, the query parameters
# `time_class`, `lens`, `category`, `page` and `item=<game_id>-<ply>`, the setting `mistakes.page_size`, the
# catalogue keys `mistakes.empty` and `mistakes.empty_lens`, the htmx attributes and headers, and the board
# holder's `data-*` names; not the rest of the markup):
# - the explorer is the one element carrying `data-mistakes`; its headings are the <h1>, <h2> and <h3>
#   inside it, each the text of one catalogue key;
# - the subtitle "based on N games" is the one element carrying `data-games-base`, N its only number;
# - the time-class toggle is the one element carrying `data-time-class-toggle`, with the dashboard's
#   pattern: each class an <a> inside it whose `href` has `time_class=<value>`, its text the class label,
#   the current one carrying `aria-current` with a value other than "false";
# - each lens tab is an <a> carrying `data-lens-tab="<lens>"` (all, tactics, opening, plans, endgames,
#   other); inside it an element carrying `data-tab-label` (its label) and one carrying `data-count` (the
#   count pill, its text the count as its only number); the current tab has `aria-current="page"`;
# - each row of the categories panel is an element carrying `data-category-row="<key>"` (a lens key under
#   All, a category key under a lens); it is an <a> or holds one (the row link); inside it an element
#   carrying `data-cost` (the cost per game as its only number) and one carrying `data-row-errors` ("N
#   errors in G games", N and G its only numbers, in that order); a current row, or its link, carries
#   `aria-current` with a value other than "false"; the "clear" link is an <a> carrying
#   `data-clear-category`;
# - the error list is the one element carrying `data-error-list`; each item is an <a> carrying
#   `data-error-item="<game_id>-<ply>"`, the selected one with `aria-current="true"`; inside an item: an
#   element carrying `data-quality="<quality>"` (the badge, absent without a quality), one chip per
#   category carrying `data-category="<key>"` and `data-lens="<lens>"` (its text holds the lens name and
#   the category name), an element carrying `data-opponent` (its text holds the opponent's name) and an
#   element carrying `data-drop` (its text holds the drop as its only number, absent when None);
# - the prev and next links are <a> elements inside `data-mistakes` whose `href` has `page=` in its query;
# - the selected panel is the one element carrying `data-selected-panel`; inside it: the board holder, the
#   one element carrying both `data-board` and `data-fen`; an element carrying `data-played-line` (the
#   "Played X · Best Y · −drop pp · time s" line); the "Open in game" <a> carrying `data-open-in-game`; the
#   explanation block, an element carrying `data-explanation`, holding `data-explanation-text` or
#   `data-explanation-status="<s>"` (the game page's markers); the review block holding
#   `data-review-text` or `data-review-status="<s>"` (the game page's markers);
# - the `mistakes.empty` message is an element carrying `data-mistakes-empty`; the `mistakes.empty_lens`
#   message is an element carrying `data-mistakes-empty-lens`, holding an <a> to All (path `/mistakes`,
#   no `lens` or `lens=all`);
# - the no-account empty state is an element carrying `data-empty-state`.
# The seeded data come from `tools/seed_ui_data.py` (profile lichess:alice, rapid games 15, 8 and 1 days
# old, all inside the default window), seeded once and copied per test. Catalogue values with `{name}`
# placeholders are matched with the placeholders as wildcards; wording is never hard-coded here. The app
# is created without entering the client as a context manager, so no startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
URL = "/mistakes"
SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
LOCALES = Path(chess_coach.__file__).parent / "locales"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
GAME_LINK = re.compile(r"^/games/(\d+)$")
LENS_TABS = {"all", "tactics", "opening", "plans", "endgames", "other"}
WINDOW_DAYS = 90
HTMX = {"HX-Request": "true"}


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def _seeded_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed") / "ui-game"
    folder.mkdir()
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(folder)], capture_output=True, text=True,
                         timeout=300)
    assert run.returncode == 0, run.stderr
    return folder


@pytest.fixture
def seeded(_seeded_template, data_dir):
    """The seeded data folder copied into this test's data folder, its profile current."""
    shutil.copytree(_seeded_template, data_dir)
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        source, username = conn.execute("SELECT source, username FROM profiles").fetchone()
    finally:
        conn.close()
    _settings(profiles__current=f"{source}:{username}")
    return data_dir


# ------------------------------------------------------------------ helpers


def _catalogue(language):
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def _pattern(value):
    parts = re.split(r"\{[^{}]*\}", value)
    return re.compile(".+?".join(re.escape(" ".join(part.split())) for part in parts), re.DOTALL)


def _matches(text, value):
    return _pattern(value).fullmatch(text) is not None


def _settings(**values):
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    for key, value in values.items():
        settings.set(key.replace("__", "."), value)
    settings.save()


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _sql(data_dir, query, params=(), commit=False):
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        rows = conn.execute(query, params).fetchall()
        if commit:
            conn.commit()
        return rows
    finally:
        conn.close()


def _norm(text):
    return " ".join((text or "").split())


class _Element:
    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children = []


class _Tree(HTMLParser):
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


def _self_and_walk(element):
    yield element
    yield from _walk(element)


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
    return [el for el in _walk(root) if name in el.attrs and not _has_ancestor_with(el, name)]


def _all(root, name):
    return [el for el in _walk(root) if name in el.attrs]


def _one(root, name):
    found = _marked(root, name)
    assert len(found) == 1, (name, [el.attrs for el in found])
    return found[0]


def _inner(element, name):
    found = [el for el in _walk(element) if name in el.attrs]
    assert len(found) == 1, (name, [el.attrs for el in found])
    return found[0]


def _numbers(text):
    return [float(value.replace(",", ".")) for value in NUMBER.findall(text)]


def _is_current(element):
    value = element.attrs.get("aria-current")
    return value is not None and value.lower() != "false"


def _query(href):
    return parse_qs(urlsplit(href).query)


def _get(client, url, headers=None):
    response = client.get(url, headers=headers or {})
    assert response.status_code == 200, (url, response.status_code)
    return _parse(response.text)


# ---- page parts


def _toggle(root):
    toggle = _one(root, "data-time-class-toggle")
    links = []
    for el in _walk(toggle):
        if el.tag == "a":
            values = _query(el.attrs.get("href", "")).get("time_class")
            assert values and len(values) == 1, el.attrs
            links.append((values[0], _text(el), _is_current(el)))
    return links


def _current_class(root):
    current = [value for value, _label, is_current in _toggle(root) if is_current]
    assert len(current) == 1, _toggle(root)
    return current[0]


def _class_label(root, time_class):
    labels = [label for value, label, _ in _toggle(root) if value == time_class]
    assert len(labels) == 1 and labels[0], (time_class, _toggle(root))
    return labels[0]


def _tabs(root):
    tabs = {}
    for el in _all(root, "data-lens-tab"):
        lens = el.attrs["data-lens-tab"]
        assert lens in LENS_TABS, lens
        assert lens not in tabs, ("two tabs for one lens", lens)
        assert el.tag == "a", el.attrs
        tabs[lens] = el
    return tabs


def _tab_count(tab):
    numbers = _numbers(_text(_inner(tab, "data-count")))
    assert len(numbers) == 1, _text(tab)
    return int(numbers[0])


def _current_tab(root):
    current = [lens for lens, tab in _tabs(root).items() if tab.attrs.get("aria-current") == "page"]
    assert len(current) == 1, [tab.attrs for tab in _tabs(root).values()]
    return current[0]


def _rows(root):
    return {el.attrs["data-category-row"]: el for el in _all(root, "data-category-row")}


def _row_is_current(row):
    return any(_is_current(el) for el in _self_and_walk(row))


def _current_rows(root):
    return sorted(key for key, row in _rows(root).items() if _row_is_current(row))


def _items(root):
    items = [el for el in _all(root, "data-error-item")]
    for item in items:
        assert item.tag == "a", item.attrs
    return items


def _item_key(item):
    game_id, _, ply = item.attrs["data-error-item"].partition("-")
    return int(game_id), int(ply)


def _keys(root):
    return [_item_key(item) for item in _items(root)]


def _selected_keys(root):
    return [_item_key(item) for item in _items(root) if item.attrs.get("aria-current") == "true"]


def _panel(root):
    return _one(root, "data-selected-panel")


def _board(panel):
    boards = [el for el in _walk(panel) if "data-board" in el.attrs and "data-fen" in el.attrs]
    assert len(boards) == 1, [el.attrs for el in boards]
    return boards[0]


def _boards(root):
    return [el for el in _walk(root) if "data-board" in el.attrs or "data-fen" in el.attrs]


def _open_target(panel):
    """(game_id, ply) of the panel's "Open in game" link."""
    link = _inner(panel, "data-open-in-game")
    assert link.tag == "a", link.attrs
    href = link.attrs.get("href", "")
    match = GAME_LINK.match(urlsplit(href).path)
    assert match, href
    ply = _query(href).get("ply")
    assert ply and len(ply) == 1, href
    return int(match.group(1)), int(ply[0])


def _selected_key(root):
    return _open_target(_panel(root))


def _chips(item):
    return [(el.attrs["data-category"], el.attrs.get("data-lens"), _text(el))
            for el in _walk(item) if "data-category" in el.attrs]


def _page_links(root):
    page = _one(root, "data-mistakes")
    return [el.attrs.get("href", "") for el in _walk(page)
            if el.tag == "a" and "page" in _query(el.attrs.get("href", ""))]


def _key_param(key):
    return f"{key[0]}-{key[1]}"


def _move(data_dir, key):
    rows = _sql(data_dir, "SELECT fen_before, uci, san, best_move_uci, quality, win_drop, time_spent FROM moves"
                          " WHERE game_id = ? AND ply = ?", key)
    assert len(rows) == 1, (key, rows)
    return rows[0]


def _ordered(data_dir, where, params=()):
    """(game_id, ply) of mistakes rows of analysed games matching `where`, in the list's order."""
    return [tuple(row) for row in _sql(
        data_dir,
        "SELECT mk.game_id, mk.ply FROM mistakes mk JOIN games g ON g.id = mk.game_id"
        f" WHERE g.analyzed_at IS NOT NULL AND mk.category IS NOT NULL AND {where}"
        " ORDER BY g.played_at DESC, g.id DESC, mk.ply ASC", params)]


def _free_player_ply(data_dir):
    """(game_id, ply) of a player move of an analysed game with no mistakes row, note or review."""
    rows = _sql(
        data_dir,
        "SELECT m.game_id, m.ply FROM moves m JOIN games g ON g.id = m.game_id"
        " WHERE g.analyzed_at IS NOT NULL AND m.color = g.color"
        " AND NOT EXISTS (SELECT 1 FROM mistakes mk WHERE mk.game_id = m.game_id AND mk.ply = m.ply)"
        " AND NOT EXISTS (SELECT 1 FROM notes n WHERE n.game_id = m.game_id AND n.ply = m.ply)"
        " AND NOT EXISTS (SELECT 1 FROM note_reviews r WHERE r.game_id = m.game_id AND r.ply = m.ply)"
        " ORDER BY m.game_id, m.ply LIMIT 1")
    assert rows, "the seed has no free player move"
    return tuple(rows[0])


def _insert_row(data_dir, key, category, phase="middlegame", drop=20.0):
    _sql(data_dir, "UPDATE moves SET win_drop = ? WHERE game_id = ? AND ply = ?", (drop, *key), commit=True)
    _sql(data_dir,
         "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, ?, ?, ?, ?)",
         (*key, dictionary.CATEGORIES[category], category, "mistake",
          json.dumps({"phase": phase, "win_drop": drop})), commit=True)


def _plan_only(data_dir):
    """(game_id, ply, text) of the seeded current `ok` `aimless_plan` review on a ply with no mistakes row."""
    rows = _sql(
        data_dir,
        "SELECT r.game_id, r.ply, r.text FROM note_reviews r"
        " JOIN notes n ON n.game_id = r.game_id AND n.ply = r.ply"
        " WHERE r.status = 'ok' AND r.category = 'aimless_plan' AND r.created_at >= n.updated_at"
        " AND NOT EXISTS (SELECT 1 FROM mistakes mk WHERE mk.game_id = r.game_id AND mk.ply = r.ply)"
        " ORDER BY r.id")
    assert rows, "the seed holds no plan-only aimless_plan review"
    game_id, ply, text = rows[0]
    assert text
    return (game_id, ply), text


# -------------------------------------------------------------------- tests


def test_page_blocks(seeded):
    english = _catalogue("en")
    client = _client(seeded)

    first_view = _get(client, URL)
    keys = _keys(first_view)
    assert keys, "no error item on the seeded page"
    first = keys[0]
    # Known values on the first item's move, so the page's figures can be checked against them.
    fen_before, uci, san, best_uci, quality, _drop, _time = _move(seeded, first)
    quality = quality or "mistake"
    _sql(seeded, "UPDATE moves SET time_spent = 37.0, win_drop = 23.0, quality = ? WHERE game_id = ? AND ply = ?",
         (quality, *first), commit=True)

    root = _get(client, URL)
    _one(root, "data-mistakes")
    items = _items(root)
    assert _keys(root) == keys, (_keys(root), keys)

    # Tabs: the All count equals the number of list items.
    tabs = _tabs(root)
    assert "all" in tabs, list(tabs)
    assert _tab_count(tabs["all"]) == len(items), (_tab_count(tabs["all"]), len(items))

    # At least one category row with its cost and its "N errors in G games".
    rows = _rows(_one(root, "data-mistakes"))
    assert rows, "no category row"
    for key, row in rows.items():
        assert len(_numbers(_text(_inner(row, "data-cost")))) == 1, (key, _text(row))
        errors = _numbers(_text(_inner(row, "data-row-errors")))
        assert len(errors) == 2 and errors[0] >= 1 and errors[1] >= 1, (key, _text(row))

    # The first item is selected and carries its badge, its chips, the opponent and the drop.
    assert _selected_keys(root) == [first], _selected_keys(root)
    item = items[0]
    assert _inner(item, "data-quality").attrs["data-quality"] == quality, item.attrs
    chips = _chips(item)
    assert chips, "no Lens › Category chip"
    for category, lens, text in chips:
        assert lens == dictionary.CATEGORIES[category], (category, lens)
        assert english[f"lens.{lens}"] in text and english[f"category.{category}"] in text, text
    row_categories = [row[0] for row in _sql(seeded, "SELECT category FROM mistakes WHERE game_id = ? AND ply = ?"
                                                     " AND category IS NOT NULL", first)]
    for category in row_categories:
        assert category in [chip[0] for chip in chips], (category, chips)
    opponent = _sql(seeded, "SELECT opponent_name FROM games WHERE id = ?", (first[0],))[0][0]
    assert opponent and opponent in _text(_inner(item, "data-opponent")), _text(item)
    assert _numbers(_text(_inner(item, "data-drop"))) == [23.0], _text(item)

    # The selected panel: the board after the move with its overlays, the played line and the game link.
    panel = _panel(root)
    board = _board(panel)
    after = chess.Board(fen_before)
    after.push_uci(uci)
    assert board.attrs["data-fen"] == after.fen(), board.attrs
    assert board.attrs.get("data-last-move") == uci[:4], board.attrs
    assert board.attrs.get("data-mark") == f"{uci[2:4]}:{quality}", board.attrs
    line = _text(_inner(panel, "data-played-line"))
    assert san in line, (san, line)
    if best_uci:
        before = chess.Board(fen_before)
        best = chess.Move.from_uci(best_uci)
        if best in before.legal_moves:
            assert before.san(best) in line, (before.san(best), line)
    assert 37.0 in _numbers(line), line
    assert _open_target(panel) == first, _open_target(panel)


def test_lens_and_category(seeded):
    # A hasty_move row of our own, so the category has at least one item.
    _insert_row(seeded, _free_player_ply(seeded), "hasty_move")
    client = _client(seeded)

    # Lens Plans: its tab marked, only items with a plans category, rows of that lens.
    plans = _get(client, f"{URL}?lens=plans")
    assert _current_tab(plans) == "plans"
    items = _items(plans)
    assert items, "no plans item"
    for item in items:
        assert "plans" in [lens for _category, lens, _text_ in _chips(item)], (item.attrs, _chips(item))
    assert _tab_count(_tabs(plans)["plans"]) == len(items)
    rows = _rows(plans)
    assert rows, "no category row under Plans"
    for key in rows:
        assert dictionary.CATEGORIES.get(key) == "plans", key

    # Lens Tactics with hasty_move: only those items, the tab and the row marked, a clear link.
    expected = _ordered(seeded, "mk.category = 'hasty_move'")
    explicit = _get(client, f"{URL}?lens=tactics&category=hasty_move")
    assert _keys(explicit) == expected, (_keys(explicit), expected)
    for item in _items(explicit):
        assert "hasty_move" in [category for category, _lens, _t in _chips(item)], _chips(item)
    assert _current_tab(explicit) == "tactics"
    assert _current_rows(explicit) == ["hasty_move"], _current_rows(explicit)
    clear = [el for el in _all(explicit, "data-clear-category") if el.tag == "a"]
    assert clear, "no clear link"
    for link in clear:
        assert "category" not in _query(link.attrs.get("href", "")), link.attrs

    # The bare category: the same tab, row and list.
    bare = _get(client, f"{URL}?category=hasty_move")
    assert _current_tab(bare) == "tactics"
    assert _current_rows(bare) == ["hasty_move"], _current_rows(bare)
    assert _keys(bare) == expected, (_keys(bare), expected)

    # A category outside the given lens: the empty-lens message, no list.
    mismatch = _get(client, f"{URL}?lens=plans&category=hasty_move")
    _one(mismatch, "data-mistakes-empty-lens")
    assert _items(mismatch) == []

    # The Other tab: shown while an other_* item exists, gone once none does.
    assert "other" in _tabs(_get(client, URL))
    _sql(seeded, "DELETE FROM mistakes WHERE category LIKE 'other\\_%' ESCAPE '\\'", commit=True)
    assert "other" not in _tabs(_get(_client(seeded), URL)), list(_tabs(_get(_client(seeded), URL)))


def test_item_selection(seeded):
    _settings(mistakes__page_size=2)
    client = _client(seeded)

    default = _get(client, URL)
    keys = _keys(default)
    assert len(keys) == 2, keys
    second = keys[1]

    # The second item selected through ?item=.
    chosen = _get(client, f"{URL}?item={_key_param(second)}")
    assert _selected_key(chosen) == second
    assert _selected_keys(chosen) == [second], _selected_keys(chosen)

    # Prev/next and tab links keep time_class.
    page_two = _get(client, f"{URL}?time_class=all&page=2")
    links = _page_links(page_two)
    assert links, "no prev/next link on page 2"
    for href in links:
        assert _query(href).get("time_class") == ["all"], href
    for lens, tab in _tabs(page_two).items():
        assert _query(tab.attrs.get("href", "")).get("time_class") == ["all"], (lens, tab.attrs)
    other_page = _keys(page_two)
    assert other_page and other_page[0] not in keys, (other_page, keys)

    # An item not on the page, or a malformed one: the page's first item.
    for value in (_key_param(other_page[0]), "abc", "1-", "-3", "99999-1", f"{second[0]}-x", "1-%C2%B2", "9" * 5000 + "-1"):
        root = _get(client, f"{URL}?item={value}")
        assert _selected_key(root) == keys[0], (value, _selected_key(root))
        assert _selected_keys(root) == [keys[0]], (value, _selected_keys(root))

    # Unknown lens, category, page and time class: the default view, status 200.
    expected = (_current_tab(default), _keys(default), _selected_key(default), _current_class(default))
    for query in ("lens=purple", "category=nope", "page=x", "page=%C2%B2", "page=" + "9" * 5000, "time_class=purple"):
        root = _get(client, f"{URL}?{query}")
        assert (_current_tab(root), _keys(root), _selected_key(root), _current_class(root)) == expected, query


def test_htmx_fragment(seeded):
    client = _client(seeded)
    keys = _keys(_get(client, URL))
    assert len(keys) >= 2, keys
    second = keys[1]
    url = f"{URL}?item={_key_param(second)}"

    response = client.get(url, headers=HTMX)

    assert response.status_code == 200, response.status_code
    assert "<html" not in response.text.lower(), response.text[:200]
    assert "<nav" not in response.text.lower(), response.text[:200]
    assert "HX-Request" in response.headers.get("vary", ""), response.headers.get("vary")
    root = _parse(response.text)
    assert _selected_key(root) == second
    lists = _marked(root, "data-error-list")
    assert len(lists) == 1, [el.attrs for el in lists]
    assert lists[0].attrs.get("hx-swap-oob") == "true", lists[0].attrs
    assert _selected_keys(lists[0]) == [second], _selected_keys(lists[0])

    # A boosted request gets the whole page.
    boosted = client.get(url, headers={"HX-Request": "true", "HX-Boosted": "true"})
    assert boosted.status_code == 200, boosted.status_code
    assert "<html" in boosted.text.lower() and "<nav" in boosted.text.lower()
    _one(_parse(boosted.text), "data-mistakes")


def test_empty_states(seeded, tmp_path, monkeypatch):
    english = _catalogue("en")

    # With items in the scope: an Endgames tab with no item.
    _sql(seeded, "DELETE FROM mistakes WHERE lens = 'endgames'", commit=True)
    root = _get(_client(seeded), f"{URL}?lens=endgames")
    assert _tabs(root), "no tabs"
    assert _current_tab(root) == "endgames"
    message = _one(root, "data-mistakes-empty-lens")
    assert _text(message), "an empty empty-lens message"
    to_all = [el for el in _walk(message) if el.tag == "a"
              and urlsplit(el.attrs.get("href", "")).path == URL
              and _query(el.attrs.get("href", "")).get("lens", ["all"]) == ["all"]]
    assert to_all, [el.attrs for el in _walk(message) if el.tag == "a"]
    assert _boards(root) == [], [el.attrs for el in _boards(root)]
    assert _items(root) == []

    # No account: the existing empty state.
    bare = tmp_path / "bare"
    monkeypatch.setenv("CHESS_COACH_DATA", str(bare))
    bare.mkdir()
    _settings()
    root = _get(_client(bare), URL)
    states = _marked(root, "data-empty-state")
    assert len(states) == 1, [state.attrs for state in states]
    assert _items(root) == []

    # A profile whose window holds analysed games but no mistake.
    quiet = tmp_path / "quiet"
    monkeypatch.setenv("CHESS_COACH_DATA", str(quiet))
    quiet.mkdir()
    _settings(profiles__current="lichess:alice", import__time_classes=["rapid", "blitz"],
              dashboard__window_days=WINDOW_DAYS)
    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        played = (datetime.now(timezone.utc).date() - timedelta(days=5)).isoformat() + "T12:00:00Z"
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, time_control,"
            " player_rating, opponent_name, opponent_rating, opening_name, pgn, analyzed_at, analysis_engine_key)"
            " VALUES (?, 'q1', ?, 'white', 'draw', 'rapid', '600+5', 1500, 'opp', 1500, 'Ruy Lopez', '', ?, 'e')",
            (profile_id, played, played)).lastrowid
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop)"
            " VALUES (?, 1, 'white', 'e4', 'e2e4', ?, 50.0, 50.0, 0.0)", (game_id, chess.STARTING_FEN))
        conn.commit()
    finally:
        conn.close()

    root = _get(_client(quiet), URL)
    message = _text(_one(root, "data-mistakes-empty"))
    assert _matches(message, english["mistakes.empty"]), message
    assert _current_class(root) == "rapid"
    assert _class_label(root, "rapid") in message, (message, _class_label(root, "rapid"))
    assert float(WINDOW_DAYS) in _numbers(message), message
    assert _items(root) == []
    assert _boards(root) == []


def test_panel_explanation(seeded):
    _settings(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)

    def panel(key):
        root = _get(_client(seeded), f"{URL}?item={_key_param(key)}")
        found = _panel(root)
        assert _open_target(found) == key, (key, _open_target(found))
        return found

    # A stored ok explanation: its text.
    rows = _sql(seeded, "SELECT e.game_id, e.ply, e.text FROM explanations e"
                        " JOIN mistakes mk ON mk.game_id = e.game_id AND mk.ply = e.ply"
                        " WHERE e.status = 'ok' ORDER BY e.id LIMIT 1")
    assert rows, "the seed holds no ok explanation"
    explained, text = (rows[0][0], rows[0][1]), rows[0][2]
    found = panel(explained)
    assert [_text(el) for el in _all(found, "data-explanation-text")] == [_norm(text)], _text(found)
    assert _all(found, "data-explanation-status") == []

    # A plan-only item: no explanation block, its stored ok review text.
    plan_key, review_text = _plan_only(seeded)
    found = panel(plan_key)
    assert _all(found, "data-explanation") == []
    assert _all(found, "data-explanation-text") == [] and _all(found, "data-explanation-status") == []
    assert [_text(el) for el in _all(found, "data-review-text")] == [_norm(review_text)], _text(found)

    # A game-level row on an unbadged player ply: no explanation block.
    unbadged_game = _sql(seeded, "SELECT id FROM games WHERE source_game_id LIKE '%mate0001%'")[0][0]
    unbadged = (unbadged_game, 3)  # alice is White: ply 3 is hers
    _sql(seeded, "UPDATE moves SET quality = NULL WHERE game_id = ? AND ply = 3", (unbadged_game,), commit=True)
    _sql(seeded, "DELETE FROM mistakes WHERE game_id = ? AND ply = 3", (unbadged_game,), commit=True)
    _sql(seeded, "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                 " VALUES (?, 3, ?, 'wasted_win', 'mistake', ?)",
         (unbadged_game, dictionary.CATEGORIES.get("wasted_win"),
          json.dumps({"phase": "opening", "move_category": None})), commit=True)
    found = panel(unbadged)
    assert _all(found, "data-explanation") == []
    assert _all(found, "data-explanation-text") == [] and _all(found, "data-explanation-status") == []

    # No explanation stored and no API key: the game page's no_key status.
    _sql(seeded, "DELETE FROM explanations", commit=True)
    _settings(ai__api_key="")
    found = panel(explained)
    statuses = _all(found, "data-explanation-status")
    assert [el.attrs["data-explanation-status"] for el in statuses] == ["no_key"], [el.attrs for el in statuses]
    assert all(_text(el) for el in statuses), "an empty status line"
    assert [t for t in (_text(el) for el in _all(found, "data-explanation-text")) if t] == []


def _labels(root):
    page = _one(root, "data-mistakes")
    headings = [_text(el) for el in _walk(page) if el.tag in ("h1", "h2", "h3")]
    tabs = [_text(_inner(tab, "data-tab-label")) for _lens, tab in sorted(_tabs(root).items())]
    panel = [_text(_inner(_panel(root), "data-open-in-game"))]
    return headings, tabs, panel


def test_polish(seeded):
    english, polish = _catalogue("en"), _catalogue("pl")

    en = _labels(_get(_client(seeded), URL))
    _settings(ui__language="pl")
    pl = _labels(_get(_client(seeded), URL))

    for en_part, pl_part in zip(en, pl):
        assert en_part and len(pl_part) == len(en_part), (en_part, pl_part)
    en_texts = [text for part in en for text in part]
    pl_texts = [text for part in pl for text in part]
    # Each text comes from one catalogue key: its English value here, its Polish value on the Polish page.
    for en_text, pl_text in zip(en_texts, pl_texts):
        assert en_text and pl_text, (en_text, pl_text)
        keys = [key for key, value in english.items() if isinstance(value, str) and _matches(en_text, value)]
        assert keys, (en_text, "English text not from en.json")
        assert any(isinstance(polish.get(key), str) and _matches(pl_text, polish[key]) for key in keys), (
            pl_text, {key: polish.get(key) for key in keys})
    assert en[0] != pl[0], (en[0], pl[0])
    assert en[1] != pl[1], (en[1], pl[1])


def test_seeded_cases(seeded):
    client = _client(seeded)

    root = _get(client, URL)
    tabs = _tabs(root)
    assert "other" in tabs, list(tabs)
    assert _tab_count(tabs["other"]) >= 1, _text(tabs["other"])

    plan_key, _text_ = _plan_only(seeded)
    plans = _get(client, f"{URL}?lens=plans")
    assert plan_key in _keys(plans), (plan_key, _keys(plans))


# ---------------------------------------------------------------- plan 043 M6: Add to training
#
# API assumptions kept in one place (plan 043 M6 fixes the route `POST /mistakes/train`, its fields
# `game_id`, `ply` and the CSRF token, the 303 to `/mistakes?item=<game_id>-<ply>`, the `data-reason`
# values and `find_engine(settings)`; not the rest of the markup):
# - the Add to training form is the one <form> inside the selected panel whose `action` or `hx-post`
#   has the path `/mistakes/train`; its button is the one submit control inside it (a <button> not of
#   type "button"/"reset", or an <input type="submit">); "disabled" is the button's `disabled`
#   attribute, and the button itself carries `data-reason="<result>"`;
# - the form's CSRF token is an <input> inside it whose name contains "csrf" with a non-empty value,
#   or a key containing "csrf" with a non-empty value in the form's `hx-headers` JSON; a POST carries
#   it as that field, as `csrf_token` and in the `X-CSRF-Token` header (as in tests/web/test_security.py);
# - stored lines come from the real `Evaluator(settings, conn, multipv=2).evaluate_lines(board)` run
#   against the fake engine of tests/test_evaluate.py (found through `engine.path`), whose score table
#   is from the side to move's view; "no engine found" is `engine.path` at its default with an empty
#   `PATH` and no engine in the data folder (as in tests/test_drills_job.py);
# - the seeded drills and every seeded `positions` row are removed first, so each item's eligibility
#   comes only from what the test stores.

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_evaluate import _install_fake_engine  # noqa: E402

TRAIN_URL = "/mistakes/train"
WIDE_PAGE = 100


def _fen_key(fen):
    return " ".join(fen.split()[:4])


def _unique_lines(fen):
    """Two engine lines for the side to move, the first far above the second (one clear solution)."""
    moves = sorted(move.uci() for move in chess.Board(fen).legal_moves)
    assert moves, fen
    lines = [{"cp": 500, "pv": [moves[0]]}]
    if len(moves) > 1:
        lines.append({"cp": -200, "pv": [moves[1]]})
    return lines


def _training_setup(seeded, tmp_path, fixtures_dir):
    """Three items with distinct positions: `ok` (unique stored lines, drop 30), `nothing` (unique
    stored lines, drop 4) and `unknown` (no stored lines, drop 30, unique for the fake engine).
    The fake engine is the configured engine on return. Returns (items, wrapper)."""
    _settings(mistakes__page_size=WIDE_PAGE, ui__language="en")
    _sql(seeded, "DELETE FROM drills", commit=True)
    _sql(seeded, "DELETE FROM positions", commit=True)

    chosen, seen = [], set()
    for key in _keys(_get(_client(seeded), URL)):
        fen = _move(seeded, key)[0]
        if _fen_key(fen) in seen:
            continue
        seen.add(_fen_key(fen))
        chosen.append((key, fen))
        if len(chosen) == 3:
            break
    assert len(chosen) == 3, chosen
    items = {"ok": chosen[0], "nothing": chosen[1], "unknown": chosen[2]}

    for name, drop in (("ok", 30.0), ("nothing", 4.0), ("unknown", 30.0)):
        _sql(seeded, "UPDATE moves SET win_drop = ? WHERE game_id = ? AND ply = ?", (drop, *items[name][0]),
             commit=True)

    scores = {_fen_key(fen): _unique_lines(fen) for _key, fen in items.values()}
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, scores)
    _settings(engine__path=str(wrapper))

    from chess_coach.drills import stored_lines
    from chess_coach.engine.evaluate import Evaluator

    conn = db.connect()
    try:
        evaluator = Evaluator(Settings.load(), conn, multipv=2)
        try:
            for name in ("ok", "nothing"):
                evaluator.evaluate_lines(chess.Board(items[name][1]))
        finally:
            close = getattr(evaluator, "close", None)
            if callable(close):
                close()
        assert stored_lines(conn, items["ok"][1]) is not None
        assert stored_lines(conn, items["nothing"][1]) is not None
        assert stored_lines(conn, items["unknown"][1]) is None
    finally:
        conn.close()
    return {name: key for name, (key, _fen) in items.items()}, wrapper


def _without_engine(local, tmp_path):
    """Inside a `monkeypatch.context()`: no engine can be found."""
    _settings(engine__path=Settings.load().field("engine.path").default)
    empty = tmp_path / "empty_path"
    empty.mkdir(exist_ok=True)
    local.setenv("PATH", str(empty))


def _posts_to_train(form):
    target = form.attrs.get("hx-post") or form.attrs.get("action") or ""
    return urlsplit(target).path == TRAIN_URL


def _train_form(root):
    forms = [el for el in _walk(_panel(root)) if el.tag == "form" and _posts_to_train(el)]
    assert len(forms) == 1, [el.attrs for el in _walk(_panel(root)) if el.tag == "form"]
    form = forms[0]
    method = (form.attrs.get("method") or "").lower()
    assert "hx-post" in form.attrs or method == "post", form.attrs
    return form


def _train_button(form):
    buttons = [el for el in _walk(form)
               if (el.tag == "button" and el.attrs.get("type", "submit").lower() not in ("button", "reset"))
               or (el.tag == "input" and el.attrs.get("type", "").lower() == "submit")]
    assert len(buttons) == 1, [el.attrs for el in buttons]
    return buttons[0]


def _button_state(root):
    """(disabled, data-reason) of the Add to training button of the selected panel."""
    button = _train_button(_train_form(root))
    return "disabled" in button.attrs, button.attrs.get("data-reason")


def _form_token(form):
    for el in _walk(form):
        if el.tag == "input" and "csrf" in el.attrs.get("name", "").lower() and el.attrs.get("value"):
            return el.attrs["name"], el.attrs["value"]
    raw = form.attrs.get("hx-headers")
    if raw:
        try:
            headers = json.loads(raw)
        except ValueError:
            headers = {}
        for name, value in headers.items():
            if "csrf" in name.lower() and value:
                return name, value
    return None


def _token_for(client, key):
    token = _form_token(_train_form(_get(client, f"{URL}?item={_key_param(key)}")))
    assert token is not None, "no CSRF token in the Add to training form"
    return token


def _post_train(client, key, token=None, htmx=False):
    data = {"game_id": str(key[0]), "ply": str(key[1])}
    headers = {}
    if token is not None:
        name, value = token
        data[name] = value
        data["csrf_token"] = value
        headers["X-CSRF-Token"] = value
    if htmx:
        headers.update(HTMX)
    return client.post(TRAIN_URL, data=data, headers=headers, follow_redirects=False)


def _drill_rows(data_dir):
    return [tuple(row) for row in _sql(data_dir, "SELECT game_id, ply, source FROM drills ORDER BY game_id, ply")]


def _item_panel_key(root):
    return _open_target(_panel(root))


def test_add_to_training_route(seeded, tmp_path, fixtures_dir, monkeypatch):
    """Plan 043 M6 K2: POST /mistakes/train adds a manual drill only for an eligible item."""
    items, wrapper = _training_setup(seeded, tmp_path, fixtures_dir)
    ok, nothing, unknown = items["ok"], items["nothing"], items["unknown"]
    client = _client(seeded)
    token = _token_for(client, ok)

    # Without the token: 403, nothing added.
    refused = _post_train(client, ok)
    assert refused.status_code == 403, refused.status_code
    assert _drill_rows(seeded) == []

    # An ok item with the token: one manual drill, a 303 to the item's address.
    added = _post_train(client, ok, token)
    assert added.status_code == 303, added.status_code
    location = added.headers.get("location", "")
    assert urlsplit(location).path == URL, location
    assert _query(location).get("item") == [_key_param(ok)], location
    assert _drill_rows(seeded) == [(*ok, "manual")]

    # With htmx: the panel of that item, its button disabled as already in training; no second drill.
    again = _post_train(client, ok, token, htmx=True)
    assert again.status_code == 200, again.status_code
    root = _parse(again.text)
    assert _item_panel_key(root) == ok
    assert _button_state(root) == (True, "already")
    assert _drill_rows(seeded) == [(*ok, "manual")]

    # A nothing_to_drill item: nothing added.
    skipped = _post_train(client, nothing, token)
    assert skipped.status_code in (200, 303), skipped.status_code
    assert _drill_rows(seeded) == [(*ok, "manual")]

    # No engine found: an unknown item adds nothing and the panel gives the reason `unknown`.
    with monkeypatch.context() as local:
        _without_engine(local, tmp_path)
        bare = _client(seeded)
        bare_token = _token_for(bare, unknown)
        undecided = _post_train(bare, unknown, bare_token, htmx=True)
        assert undecided.status_code == 200, undecided.status_code
        root = _parse(undecided.text)
        assert _item_panel_key(root) == unknown
        assert _button_state(root) == (True, "unknown")
    assert _drill_rows(seeded) == [(*ok, "manual")]

    # With the fake engine: the unknown item, scored as unique, gets a manual drill.
    _settings(engine__path=str(wrapper))
    engine_client = _client(seeded)
    decided = _post_train(engine_client, unknown, _token_for(engine_client, unknown))
    assert decided.status_code == 303, decided.status_code
    assert _drill_rows(seeded) == sorted([(*ok, "manual"), (*unknown, "manual")])


def test_add_to_training_queues_ai_pass(seeded, tmp_path, fixtures_dir):
    """Plan 093 AC-06: a drill added by Add to training gets its idea from the next AI pass, queued at once
    (with a key); an item that adds nothing queues none."""
    items, _wrapper = _training_setup(seeded, tmp_path, fixtures_dir)
    _settings(ai__api_key="sk-test")
    _sql(seeded, "DELETE FROM jobs WHERE kind = 'explain'", commit=True)
    client = _client(seeded)

    skipped = _post_train(client, items["nothing"], _token_for(client, items["nothing"]))
    assert skipped.status_code in (200, 303), skipped.status_code
    assert _sql(seeded, "SELECT state FROM jobs WHERE kind = 'explain'") == []

    added = _post_train(client, items["ok"], _token_for(client, items["ok"]))
    assert added.status_code == 303, added.status_code
    assert _drill_rows(seeded) == [(*items["ok"], "manual")]
    assert [row[0] for row in _sql(seeded, "SELECT state FROM jobs WHERE kind = 'explain'")] == ["queued"]


def test_add_to_training_button(seeded, tmp_path, fixtures_dir, monkeypatch):
    """Plan 043 M6 K3: the panel's Add to training button, enabled or disabled with its reason."""
    from datetime import date

    from chess_coach.drills import add_drill

    items, wrapper = _training_setup(seeded, tmp_path, fixtures_dir)
    ok, nothing, unknown = items["ok"], items["nothing"], items["unknown"]

    def panel(client, key):
        root = _get(client, f"{URL}?item={_key_param(key)}")
        assert _item_panel_key(root) == key
        return root

    client = _client(seeded)

    # An ok item: enabled, in a form with a CSRF token.
    root = panel(client, ok)
    disabled, _reason = _button_state(root)
    assert disabled is False
    assert _form_token(_train_form(root)) is not None

    # A nothing_to_drill item: disabled with its reason.
    assert _button_state(panel(client, nothing)) == (True, "nothing_to_drill")

    # An unknown item with an engine found: enabled.
    disabled, _reason = _button_state(panel(client, unknown))
    assert disabled is False

    # An unknown item with no engine found: disabled with the reason `unknown`.
    with monkeypatch.context() as local:
        _without_engine(local, tmp_path)
        assert _button_state(panel(_client(seeded), unknown)) == (True, "unknown")
    _settings(engine__path=str(wrapper))

    # An item already drilled: disabled with the reason `already`.
    best = sorted(move.uci() for move in chess.Board(_move(seeded, ok)[0]).legal_moves)[0]
    conn = db.connect()
    try:
        add_drill(conn, ok[0], ok[1], "manual", best, date.today())
        conn.commit()
    finally:
        conn.close()
    assert _button_state(panel(_client(seeded), ok)) == (True, "already")


def test_fragment_has_csrf(seeded):
    """Plan 043 M6 K4: the htmx fragment's Add to training form carries a non-empty CSRF token."""
    client = _client(seeded)
    keys = _keys(_get(client, URL))
    assert keys, "no error item on the seeded page"
    key = keys[0]

    response = client.get(f"{URL}?item={_key_param(key)}", headers=HTMX)

    assert response.status_code == 200, response.status_code
    assert "<html" not in response.text.lower(), response.text[:200]
    root = _parse(response.text)
    assert _item_panel_key(root) == key
    token = _form_token(_train_form(root))
    assert token is not None, "no CSRF token in the fragment's Add to training form"
    assert token[1].strip(), token


# ---------------------------------------------------------------- plan 060: tactical motifs
#
# API assumptions kept in one place (plan 060 fixes the parameter `motif=<set>:<key>`, the markers
# `data-motifs`, `data-motif-row="<set>:<key>"`, `data-clear-motif` and `data-motif="<set>:<key>"`, and the
# catalogue keys `motif.<key>`, `motif.set.<set>` and `mistakes.motifs.*`; not the rest of the markup):
# - a motif row holds the categories' `data-cost` and `data-row-errors` elements, one <a> (its link, the
#   current one with `aria-current="true"`) and one element whose `style` sets its bar's `width` in percent;
# - the tags of a row are written into its `details_json` here, as the lenses write them.

MOTIF_KEYS = ("mate", "doubleCheck", "discoveredAttack", "fork", "pin", "skewer", "trappedPiece", "hangingPiece",
              "capturingDefender")
WIDTH = re.compile(r"width:\s*([\d.]+)%")


def _set_motifs(data_dir, key, missed=(), allowed=()):
    rows = _sql(data_dir, "SELECT id, details_json FROM mistakes WHERE game_id = ? AND ply = ?", key)
    assert rows, key
    for row_id, details in rows:
        data = json.loads(details or "{}")
        data["motifs"] = {"missed": list(missed), "allowed": list(allowed)}
        _sql(data_dir, "UPDATE mistakes SET details_json = ? WHERE id = ?", (json.dumps(data), row_id), commit=True)


def _clear_motifs(data_dir):
    for key in _sql(data_dir, "SELECT DISTINCT game_id, ply FROM mistakes"):
        _set_motifs(data_dir, tuple(key))


def _tagged_three(data_dir):
    """Three listed rows: A missed fork (drop 30), B missed pin and fork (20), C allowed fork (40)."""
    _settings(mistakes__page_size=WIDE_PAGE, ui__language="en")
    keys = _ordered(data_dir, "1 = 1")
    assert len(keys) >= 3, keys
    a, b, c = keys[:3]
    _clear_motifs(data_dir)
    for key, drop in ((a, 30.0), (b, 20.0), (c, 40.0)):
        _sql(data_dir, "UPDATE moves SET win_drop = ? WHERE game_id = ? AND ply = ?", (drop, *key), commit=True)
    _set_motifs(data_dir, a, missed=["fork"])
    _set_motifs(data_dir, b, missed=["pin", "fork"])
    _set_motifs(data_dir, c, allowed=["fork"])
    return a, b, c


def _category_of(data_dir, key):
    return _sql(data_dir, "SELECT category FROM mistakes WHERE game_id = ? AND ply = ?", key)[0][0]


def _motif_rows(root):
    return [el.attrs["data-motif-row"] for el in _all(root, "data-motif-row")]


def _motif_link(row):
    links = [el for el in _self_and_walk(row) if el.tag == "a"]
    assert len(links) == 1, [el.attrs for el in links]
    return links[0]


def _motif_chips(element):
    return [(el.attrs["data-motif"], _text(el)) for el in _all(element, "data-motif")]


def _set_name(catalogue, value):
    tag_set, _, key = value.partition(":")
    return catalogue[f"motif.set.{tag_set}"].replace("{motif}", catalogue[f"motif.{key}"])


def test_motif_filter(seeded):
    a, b, c = _tagged_three(seeded)
    client = _client(seeded)
    everything = _keys(_get(client, URL))

    # Only the items whose missed tags hold a fork, in the list's order.
    root = _get(client, f"{URL}?motif=missed:fork")
    assert _keys(root) == [key for key in everything if key in (a, b)], _keys(root)
    for item in _items(root):
        assert _query(item.attrs.get("href", "")).get("motif") == ["missed:fork"], item.attrs

    # ANDed with the lens and the category filters.
    category = _category_of(seeded, a)
    lens = dictionary.CATEGORIES[category]
    for query in (f"lens={lens}", f"category={category}", f"lens={lens}&category={category}"):
        without = _keys(_get(client, f"{URL}?{query}"))
        found = _keys(_get(client, f"{URL}?{query}&motif=missed:fork"))
        assert found == [key for key in without if key in (a, b)], (query, found, without)
        assert a in found, (query, found)

    # The clear link: the same address without the motif.
    root = _get(client, f"{URL}?lens={lens}&category={category}&motif=missed:fork")
    clear = [el for el in _all(root, "data-clear-motif") if el.tag == "a"]
    assert len(clear) == 1, [el.attrs for el in clear]
    href = clear[0].attrs.get("href", "")
    assert urlsplit(href).path == URL, href
    current = [row for row in _all(root, "data-motif-row") if row.attrs["data-motif-row"] == "missed:fork"]
    assert len(current) == 1, _motif_rows(root)
    row_query = _query(_motif_link(current[0]).attrs.get("href", ""))
    assert _query(href) == {name: value for name, value in row_query.items() if name != "motif"}, (href, row_query)
    assert _query(href).get("lens") == [lens] and _query(href).get("category") == [category], href

    # Page links keep the motif.
    _settings(mistakes__page_size=1)
    paged = _get(_client(seeded), f"{URL}?motif=missed:fork")
    links = _page_links(paged)
    assert links, "no page link with one item per page"
    for href in links:
        assert _query(href).get("motif") == ["missed:fork"], href
    second = _get(_client(seeded), f"{URL}?motif=missed:fork&page=2")
    assert _keys(second) == [key for key in everything if key in (a, b)][1:2], _keys(second)


def test_motif_malformed(seeded):
    _tagged_three(seeded)
    client = _client(seeded)
    plain = _get(client, URL)

    for value in ("fork", "missed:castle", "other:fork", "missed:", ":fork", "missed:fork:pin"):
        root = _get(client, f"{URL}?motif={value}")
        assert _keys(root) == _keys(plain), value
        assert _all(root, "data-clear-motif") == [], value
        assert not any(_row_is_current(row) for row in _all(root, "data-motif-row")), value


def test_motif_block(seeded):
    english = _catalogue("en")
    a, b, c = _tagged_three(seeded)
    client = _client(seeded)

    root = _get(client, URL)
    block = _one(root, "data-motifs")
    games = _numbers(_text(_one(root, "data-games-base")))
    assert len(games) == 1, _text(_one(root, "data-games-base"))
    analysed = games[0]
    game_count = len({a[0], b[0]})
    # (row, errors, games, cost per game, bar width), highest cost first.
    expected = [
        ("missed:fork", 2, game_count, 50.0 / analysed, 100.0),
        ("allowed:fork", 1, 1, 40.0 / analysed, 80.0),
        ("missed:pin", 1, 1, 20.0 / analysed, 40.0),
    ]
    assert _motif_rows(block) == [value for value, *_ in expected], _motif_rows(block)
    category_cost = _text(_inner(next(iter(_rows(root).values())), "data-cost"))
    for row, (value, errors, games_, cost, width) in zip(_all(block, "data-motif-row"), expected):
        assert _set_name(english, value) in _text(row), (value, _text(row))
        cost_text = _text(_inner(row, "data-cost"))
        assert _numbers(cost_text) == [pytest.approx(round(cost, 1))], (value, cost_text)
        # The categories' minus format: the same characters around the number.
        assert NUMBER.sub("", cost_text) == NUMBER.sub("", category_cost), (cost_text, category_cost)
        base = _text(_inner(row, "data-row-errors"))
        assert _matches(base, english["mistakes.categories.base"]), base
        assert _numbers(base) == [errors, games_], (value, base)
        widths = [float(m.group(1)) for el in _walk(row) for m in [WIDTH.search(el.attrs.get("style", ""))] if m]
        assert widths == [pytest.approx(width, abs=0.1)], (value, widths)
        assert not _row_is_current(row), value

    # Row links keep time_class, lens and category, and set the motif.
    category = _category_of(seeded, a)
    lens = dictionary.CATEGORIES[category]
    filtered = _get(client, f"{URL}?time_class=all&lens={lens}&category={category}")
    rows = _all(_one(filtered, "data-motifs"), "data-motif-row")
    assert rows, "no motif row with the filters"
    for row in rows:
        query = _query(_motif_link(row).attrs.get("href", ""))
        assert query.get("time_class") == ["all"], query
        assert query.get("lens") == [lens] and query.get("category") == [category], query
        assert query.get("motif") == [row.attrs["data-motif-row"]], query
    assert _all(filtered, "data-clear-motif") == []

    # The active row.
    active = _get(client, f"{URL}?motif=allowed:fork")
    current = [row.attrs["data-motif-row"] for row in _all(active, "data-motif-row")
               if _motif_link(row).attrs.get("aria-current") == "true"]
    assert current == ["allowed:fork"], current

    # No tagged item in the tab: no block.
    _clear_motifs(seeded)
    _set_motifs(seeded, a, missed=["fork"])
    tabs = _tabs(_get(_client(seeded), URL))
    others = [name for name in tabs if name not in ("all", lens)]
    untagged = [name for name in others if a not in _keys(_get(_client(seeded), f"{URL}?lens={name}"))]
    assert untagged, (others, a)
    for name in untagged:
        assert _all(_get(_client(seeded), f"{URL}?lens={name}"), "data-motifs") == [], name
    _clear_motifs(seeded)
    assert _all(_get(_client(seeded), URL), "data-motifs") == []


def test_motif_panel_chips(seeded):
    english = _catalogue("en")
    a, b, c = _tagged_three(seeded)
    _set_motifs(seeded, b, missed=["pin", "fork"], allowed=["fork", "mate"])
    _set_motifs(seeded, c)
    client = _client(seeded)

    panel = _panel(_get(client, f"{URL}?item={_key_param(b)}"))
    chips = _motif_chips(panel)
    assert [value for value, _ in chips] == ["missed:fork", "missed:pin", "allowed:mate", "allowed:fork"], chips
    for value, text in chips:
        assert text == _set_name(english, value), (value, text)

    assert _motif_chips(_panel(_get(client, f"{URL}?item={_key_param(c)}"))) == []


def test_motif_texts_polish(seeded):
    english, polish = _catalogue("en"), _catalogue("pl")
    keys = ([f"motif.{key}" for key in MOTIF_KEYS] + ["motif.set.missed", "motif.set.allowed"]
            + ["mistakes.motifs.title", "mistakes.motifs.note", "mistakes.motifs.clear"])
    for key in keys:
        assert isinstance(english.get(key), str) and english[key], key
        assert isinstance(polish.get(key), str) and polish[key], key

    a, _b, _c = _tagged_three(seeded)
    _settings(ui__language="pl")
    root = _get(_client(seeded), f"{URL}?motif=missed:fork&item={_key_param(a)}")
    block = _one(root, "data-motifs")
    headings = [_text(el) for el in _walk(block) if el.tag in ("h2", "h3")]
    assert headings == [polish["mistakes.motifs.title"]], headings
    assert polish["mistakes.motifs.note"] in _text(block), _text(block)
    clear = [_text(el) for el in _all(root, "data-clear-motif")]
    assert clear == [polish["mistakes.motifs.clear"]], clear
    for row in _all(block, "data-motif-row"):
        assert _set_name(polish, row.attrs["data-motif-row"]) in _text(row), _text(row)
    assert _motif_chips(_panel(root)) == [("missed:fork", _set_name(polish, "missed:fork"))]


def test_motifs_keep_panel_explanation(seeded):
    _settings(ai__api_key="sk-test", ai__monthly_budget_usd=100.0)
    rows = _sql(seeded, "SELECT e.game_id, e.ply, e.text FROM explanations e"
                        " JOIN mistakes mk ON mk.game_id = e.game_id AND mk.ply = e.ply"
                        " WHERE e.status = 'ok' ORDER BY e.id LIMIT 1")
    assert rows, "the seed holds no ok explanation"
    key, text = (rows[0][0], rows[0][1]), rows[0][2]

    for missed, allowed in ((["fork"], ["mate"]), ([], []), (["pin", "skewer"], [])):
        _set_motifs(seeded, key, missed=missed, allowed=allowed)
        panel = _panel(_get(_client(seeded), f"{URL}?item={_key_param(key)}"))
        assert [_text(el) for el in _all(panel, "data-explanation-text")] == [_norm(text)], (missed, _text(panel))
        assert _all(panel, "data-explanation-status") == [], missed


# ---------------------------------------------------------------- plan 062 M6: strength and material filters
#
# API assumptions (plan 062 AC-08..AC-11 fix the query parameters, `data-filter="strength|material"`, the
# values and `aria-current="true"`; not the rest of the markup):
# - a filter group's links are the <a> elements inside its `data-filter` element, in the order All, then the
#   values of AC-10; the All link is the one without its own parameter;
# - the material of an item is `tactics.material` of its move's `fen_before` for the game's colour (AC-09).

STRENGTH_VALUES = ("weaker", "similar", "stronger")
MATERIAL_VALUES = ("up", "level", "down")


def _filter_links(root, name):
    groups = [el for el in _all(root, "data-filter") if el.attrs["data-filter"] == name]
    assert len(groups) == 1, (name, [el.attrs for el in _all(root, "data-filter")])
    links = [el for el in _walk(groups[0]) if el.tag == "a"]
    assert len(links) == 4, (name, [el.attrs for el in links])
    return groups[0], links


def _filter_value(link, name):
    values = _query(link.attrs.get("href", "")).get(name)
    assert values is None or len(values) == 1, link.attrs
    return values[0] if values else "all"


def _current_filter(root, name):
    _group, links = _filter_links(root, name)
    current = [_filter_value(link, name) for link in links if link.attrs.get("aria-current") == "true"]
    assert len(current) == 1, (name, [link.attrs for link in links])
    return current[0]


def _strength_of(data_dir, key):
    """The opponent strength of the item's game as the games list compares it, or None without both ratings."""
    band = Settings.load().get("games.opponent_band")
    player, opponent = _sql(data_dir, "SELECT player_rating, opponent_rating FROM games WHERE id = ?", (key[0],))[0]
    if player is None or opponent is None:
        return None
    return "weaker" if opponent < player - band else "stronger" if opponent > player + band else "similar"


def _material_of(data_dir, key, level):
    from chess_coach.lenses import tactics

    rows = _sql(data_dir, "SELECT m.fen_before, g.color FROM moves m JOIN games g ON g.id = m.game_id"
                          " WHERE m.game_id = ? AND m.ply = ?", key)
    if not rows or not rows[0][0]:
        return None
    fen, color = rows[0]
    value = tactics.material(chess.Board(fen), chess.WHITE if color == "white" else chess.BLACK)
    return "up" if value >= level else "down" if value <= -level else "level"


def test_strength_filter(seeded):
    """Plan 062 AC-08 and AC-13: the opponent-strength filter on seeded data, ANDed with the other filters."""
    _settings(mistakes__page_size=WIDE_PAGE, ui__language="en")
    client = _client(seeded)
    everything = _keys(_get(client, URL))

    for value in STRENGTH_VALUES:
        root = _get(client, f"{URL}?strength={value}")
        expected = [key for key in everything if _strength_of(seeded, key) == value]
        assert _keys(root) == expected, (value, _keys(root), expected)
        assert _current_filter(root, "strength") == value
        for item in _items(root):
            assert _query(item.attrs.get("href", "")).get("strength") == [value], item.attrs
    stronger = _keys(_get(client, f"{URL}?strength=stronger"))
    assert stronger, "AC-13: the seed lists no item against a stronger opponent"

    # ANDed with the lens, the category and the motif filters.
    key = stronger[0]
    _set_motifs(seeded, key, missed=["fork"])
    category = _category_of(seeded, key)
    lens = dictionary.CATEGORIES[category]
    for query in (f"lens={lens}", f"category={category}", "motif=missed:fork"):
        without = _keys(_get(client, f"{URL}?{query}"))
        found = _keys(_get(client, f"{URL}?{query}&strength=stronger"))
        assert found == [k for k in without if k in stronger], (query, found, without)
        assert key in found, (query, found)

    # The band is the games list's setting.
    _settings(games__opponent_band=1000)
    wide = _get(_client(seeded), f"{URL}?strength=similar")
    expected = [k for k in everything if _strength_of(seeded, k) == "similar"]
    assert _keys(wide) == expected, (_keys(wide), expected)
    assert _keys(_get(_client(seeded), f"{URL}?strength=stronger")) == [
        k for k in everything if _strength_of(seeded, k) == "stronger"]


def test_material_filter(seeded):
    """Plan 062 AC-09, AC-07 and AC-13: the material filter, its level setting and the AND with strength."""
    _settings(mistakes__page_size=WIDE_PAGE, ui__language="en")
    client = _client(seeded)
    everything = _keys(_get(client, URL))

    for level in (1, 3):
        _settings(mistakes__material_level_pawns=level)
        client = _client(seeded)
        for value in MATERIAL_VALUES:
            root = _get(client, f"{URL}?material={value}")
            expected = [key for key in everything if _material_of(seeded, key, level) == value]
            assert _keys(root) == expected, (level, value, _keys(root), expected)
            assert _current_filter(root, "material") == value
    _settings(mistakes__material_level_pawns=1)
    client = _client(seeded)
    up = _keys(_get(client, f"{URL}?material=up"))
    down = _keys(_get(client, f"{URL}?material=down"))
    assert up or down, "AC-13: the seed lists no item up or down in material"

    # ANDed with the strength filter.
    for strength in STRENGTH_VALUES:
        by_strength = _keys(_get(client, f"{URL}?strength={strength}"))
        for value in MATERIAL_VALUES:
            by_material = _keys(_get(client, f"{URL}?material={value}"))
            both = _keys(_get(client, f"{URL}?strength={strength}&material={value}"))
            assert both == [k for k in by_material if k in by_strength], (strength, value, both)


def test_filter_links(seeded):
    """Plan 062 AC-10: the two groups, their current link and what each link keeps or drops."""
    a, _b, _c = _tagged_three(seeded)
    english = _catalogue("en")
    client = _client(seeded)
    time_class = _current_class(_get(client, URL))
    category = _category_of(seeded, a)
    lens = dictionary.CATEGORIES[category]

    root = _get(client, URL)
    for name, values in (("strength", STRENGTH_VALUES), ("material", MATERIAL_VALUES)):
        _group, links = _filter_links(root, name)
        assert [_filter_value(link, name) for link in links] == ["all", *values], name
        assert [_text(link) for link in links] == [english[f"mistakes.filter.{name}.{v}"] for v in ("all", *values)]
        assert _current_filter(root, name) == "all"

    page = (f"{URL}?time_class={time_class}&lens={lens}&category={category}&motif=missed:fork"
            "&strength=stronger&material=up&page=2")
    root = _get(client, page)
    assert _current_filter(root, "strength") == "stronger"
    assert _current_filter(root, "material") == "up"
    kept = {"time_class": [time_class], "lens": [lens], "category": [category], "motif": ["missed:fork"]}
    for name, other, other_value in (("strength", "material", "up"), ("material", "strength", "stronger")):
        _group, links = _filter_links(root, name)
        for link in links:
            query = _query(link.attrs.get("href", ""))
            value = _filter_value(link, name)
            expected = {**kept, other: [other_value]}
            if value != "all":
                expected[name] = [value]
            assert query == expected, (name, value, query)

    # The class toggle and the lens tabs drop both, as they drop the category.
    for el in _walk(_one(root, "data-time-class-toggle")):
        if el.tag == "a":
            query = _query(el.attrs.get("href", ""))
            assert "category" not in query and "strength" not in query and "material" not in query, el.attrs
    for tab in _tabs(root).values():
        query = _query(tab.attrs.get("href", ""))
        assert "category" not in query and "strength" not in query and "material" not in query, tab.attrs

    # Category rows, motif rows, the clear links, items and page links keep both.
    root = _get(client, f"{URL}?category={category}&motif=missed:fork&strength=stronger&material=up")
    keeping = []
    for row in _all(root, "data-category-row"):
        keeping += [el for el in _self_and_walk(row) if el.tag == "a"]
    keeping += [_motif_link(row) for row in _all(root, "data-motif-row")]
    keeping += [el for el in _all(root, "data-clear-category") + _all(root, "data-clear-motif") if el.tag == "a"]
    assert _all(root, "data-clear-category") and _all(root, "data-clear-motif")
    assert _all(root, "data-category-row") and _all(root, "data-motif-row")
    for link in keeping:
        query = _query(link.attrs.get("href", ""))
        assert query.get("strength") == ["stronger"] and query.get("material") == ["up"], link.attrs

    _settings(mistakes__page_size=1)
    everything = _get(_client(seeded), f"{URL}?strength=similar&material=level")
    links = _page_links(everything) + [item.attrs.get("href", "") for item in _items(everything)]
    assert _page_links(everything), "no page link with one item per page"
    for href in links:
        query = _query(href)
        assert query.get("strength") == ["similar"] and query.get("material") == ["level"], href


def test_filter_unknown_values(seeded):
    """Plan 062 AC-11: an unknown value answers 200 with the list of the address without it."""
    _settings(mistakes__page_size=WIDE_PAGE, ui__language="en")
    client = _client(seeded)
    plain = _keys(_get(client, URL))
    for query in ("strength=equal", "material=2", "strength=STRONGER", "material=", "strength=equal&material=2"):
        root = _get(client, f"{URL}?{query}")
        assert _keys(root) == plain, query
        assert _current_filter(root, "strength") == "all", query
        assert _current_filter(root, "material") == "all", query


def test_filter_texts_polish(seeded):
    """Plan 062 AC-12: the filter labels come from the Polish catalogue."""
    polish = _catalogue("pl")
    _settings(ui__language="pl")
    root = _get(_client(seeded), URL)
    for name, values in (("strength", STRENGTH_VALUES), ("material", MATERIAL_VALUES)):
        group, links = _filter_links(root, name)
        assert [_text(link) for link in links] == [polish[f"mistakes.filter.{name}.{v}"] for v in ("all", *values)]
        assert polish[f"mistakes.filter.{name}.label"] in _text(group), _text(group)


# ---------------------------------------------------------------- plan 088 M4: Add to training spinner (AC-27)


def test_add_to_training_spinner(seeded, tmp_path, fixtures_dir):
    """AC-27: the Add to training form points htmx at a labelled spinner inside it, shown only during the
    request (htmx's `htmx-indicator`), with its label in English and Polish."""
    from chess_coach import i18n

    items, _wrapper = _training_setup(seeded, tmp_path, fixtures_dir)
    for language in ("en", "pl"):
        _settings(ui__language=language)
        form = _train_form(_get(_client(seeded), f"{URL}?item={_key_param(items['ok'])}"))
        target = form.attrs.get("hx-indicator", "")
        assert target.startswith("#"), form.attrs
        found = [el for el in _walk(form) if el.attrs.get("id") == target[1:]]
        assert len(found) == 1, target
        spinner = found[0]
        classes = spinner.attrs.get("class", "").split()
        assert "spinner" in classes and "htmx-indicator" in classes, classes
        assert _text(spinner) == i18n.translator(language)("common.working")
