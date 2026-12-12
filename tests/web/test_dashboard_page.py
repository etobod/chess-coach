"""Dashboard page (plan 036 M5, K1-K5, K9, K11-K13; M6 K4)."""

import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import chess
from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 036 M5 fixes the route `/`, the query
# parameter `time_class`, the settings `dashboard.*`, the catalogue keys
# `dashboard.empty`, `dashboard.no_costs`, `dashboard.not_analysed`,
# `report.plan_agreement`, `category.<key>`, `lens.<lens>`, and the delta
# classes `good`, `bad`, `muted`; not the markup):
# - the dashboard is the one element carrying `data-dashboard`; its headings
#   are the <h1> and <h2> inside it, each the text of one catalogue key;
# - the time-class toggle is the one element carrying `data-time-class-toggle`;
#   each class is an <a> inside it whose `href` has `time_class=<value>` in its
#   query (`rapid`, `blitz`, `bullet`, `classical`, `daily`, `all`); the visible
#   text of the link is the class's label; the current class is the link
#   carrying `aria-current` with a value other than "false";
# - the empty message (no analysed game in the window and class) is an element
#   carrying `data-dashboard-empty`;
# - each weakness card is an element carrying `data-weakness-card`, in rank
#   order; inside it: an element carrying `data-rank` (its text holds the rank
#   number), an element carrying `data-category="<key>"` (its text is the
#   category name), an element carrying `data-lens="<lens>"` (the lens chip, its
#   text the lens name), an element carrying `data-rating-points` (its text holds
#   the number), an element carrying `data-base` (its text holds the "based on"
#   games count) and an element carrying `data-card-text` (the card's text);
# - the `dashboard.no_costs` message is an element carrying `data-no-costs`;
# - the plan-agreement line is an element carrying `data-plan-agreement`;
# - each key-number tile is an element carrying
#   `data-key-number="<name>"` with name `errors_per_game`, `seconds_per_move`,
#   `luck` or `awareness`; inside it: an element carrying `data-label` (the
#   tile label), an element carrying `data-value` (the value, "—" for None), an
#   element carrying `data-delta` only when there is a delta (its `class`
#   holds `good`, `bad` or `muted` as a class token), and an element carrying
#   `data-base` whose text holds the base count as its only number;
# - each recent game is an element carrying `data-recent-game`, newest first,
#   with an <a> inside it whose `href` path is `/games/<id>`, and an element
#   carrying `data-errors` (the error summary);
# - the no-account empty state is an element carrying `data-empty-state`.
# Trend chart (plan 036 M6):
# - the trend chart is the one element carrying `data-trend-chart`, an <svg> or
#   an element holding one <svg>; each weekly bar group is an element carrying
#   `data-week` inside it, one per bucket, oldest first; a non-empty week's
#   group holds one <title> (its text holds the per-game number), an empty
#   week's group none;
# - the "weekly · based on N games" line is the one element carrying
#   `data-trend-base`, whose text holds N as its only number;
# - the summary sentence is the one element carrying `data-trend-summary`;
# - each sparkline is an element carrying `data-sparkline="<name>"` (the
#   key-number names above), an <svg> or an element holding one.
# Catalogue values with `{name}` placeholders are matched with the placeholders
# as wildcards; wording itself is never hard-coded here. The app is created
# without entering the client as a context manager, so no startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
URL = "/"
SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
LOCALES = Path(chess_coach.__file__).parent / "locales"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
GAME_LINK = re.compile(r"^/games/(\d+)$")
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
TILES = {"errors_per_game", "seconds_per_move", "luck", "awareness"}
LENSES = {"tactics", "plans", "endgames", "opening", "other"}
WINDOW_DAYS = 90
DASH = "—"

# 1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6: (fen_before, uci) of plies 1 to 8.
LINE = [
    ("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1", "e2e4"),
    ("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1", "e7e5"),
    ("rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2", "g1f3"),
    ("rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2", "b8c6"),
    ("r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3", "f1b5"),
    ("r1bqkbnr/pppp1ppp/2n5/1B2p3/4P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 3 3", "a7a6"),
    ("r1bqkbnr/1ppp1ppp/p1n5/1B2p3/4P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 0 4", "b5a4"),
    ("r1bqkbnr/1ppp1ppp/p1n5/4p3/B3P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 1 4", "g8f6"),
]


# ------------------------------------------------------------------ helpers


def _catalogue(language):
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def _pattern(value):
    """A catalogue value as a full-match regex, its `{name}` placeholders as wildcards."""
    parts = re.split(r"\{[^{}]*\}", value)
    return re.compile(".+?".join(re.escape(" ".join(part.split())) for part in parts), re.DOTALL)


def _matches(text, value):
    return _pattern(value).fullmatch(text) is not None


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


def _settings(**values):
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    for key, value in values.items():
        settings.set(key.replace("__", "."), value)
    settings.save()


def _profile(data_dir, time_classes=("rapid", "blitz")):
    """A current profile `lichess:alice` with no games; returns its id."""
    data_dir.mkdir(parents=True, exist_ok=True)
    _settings(profiles__current="lichess:alice", import__time_classes=list(time_classes),
              dashboard__window_days=WINDOW_DAYS, lenses__own_chance_share=0.5)
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        conn.commit()
    finally:
        conn.close()
    return profile_id


def _m(drop=0.0, quality=None, seconds=None):
    """One move: (win_drop from the mover's side, quality, time_spent)."""
    return (drop, quality, seconds)


def _spec(plies, moves=None):
    """Plies 1..plies, each a quiet move (win_drop 0, no quality, no clock) unless `moves` says otherwise."""
    spec = {ply: _m() for ply in range(1, plies + 1)}
    spec.update(moves or {})
    return spec


def _played_at(days_ago):
    day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
    return f"{day.isoformat()}T12:00:00Z"


def _play(profile_id, source_id, days_ago, spec, analysed=True, time_class="rapid"):
    """A game of the profile where the player is White (odd plies); `spec` from `_spec`."""
    conn = db.connect()
    try:
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
            " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
            " analyzed_at, analysis_engine_key)"
            " VALUES (?, ?, ?, 'white', 'loss', ?, '600+5', 1500, ?, 1500, 'Ruy Lopez', '', ?, ?)",
            (profile_id, source_id, _played_at(days_ago), time_class, f"opp-{source_id}",
             _played_at(0) if analysed else None, "e" if analysed else None),
        ).lastrowid
        for ply, (drop, quality, seconds) in sorted(spec.items()):
            fen, uci = LINE[ply - 1]
            san = chess.Board(fen).san(chess.Move.from_uci(uci))
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, time_spent, win_before,"
                " win_after, win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, 50.0, ?, ?, ?)",
                (game_id, ply, "white" if ply % 2 else "black", san, uci, fen, seconds,
                 None if drop is None else 50.0 - drop, drop, quality),
            )
        conn.commit()
    finally:
        conn.close()
    return game_id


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


def _one(root, name):
    found = _marked(root, name)
    assert len(found) == 1, (name, [el.attrs for el in found])
    return found[0]


def _numbers(text):
    return [value.replace(",", ".") for value in NUMBER.findall(text)]


def _is_current(element):
    value = element.attrs.get("aria-current")
    return value is not None and value.lower() != "false"


def _toggle(root):
    """[(time_class, label, current)] of the toggle links, in order."""
    toggle = _one(root, "data-time-class-toggle")
    links = []
    for el in _walk(toggle):
        if el.tag != "a":
            continue
        values = parse_qs(urlsplit(el.attrs.get("href", "")).query).get("time_class")
        assert values and len(values) == 1, el.attrs
        links.append((values[0], _text(el), _is_current(el)))
    return links


def _current_class(root):
    current = [value for value, _label, is_current in _toggle(root) if is_current]
    assert len(current) == 1, _toggle(root)
    return current[0]


def _label(root, time_class):
    labels = [label for value, label, _ in _toggle(root) if value == time_class]
    assert len(labels) == 1 and labels[0], (time_class, _toggle(root))
    return labels[0]


def _tiles(root):
    tiles = {}
    for tile in _marked(root, "data-key-number"):
        name = tile.attrs["data-key-number"]
        assert name not in tiles, ("two tiles with the same name", name)
        tiles[name] = tile
    return tiles


def _inner(element, name):
    found = [el for el in _walk(element) if name in el.attrs]
    assert len(found) == 1, (name, [el.attrs for el in found])
    return found[0]


def _deltas(tile):
    return [el for el in _walk(tile) if "data-delta" in el.attrs]


def _classes(element):
    return set(element.attrs.get("class", "").split())


def _game_ids(element):
    ids = []
    for el in _walk(element):
        if el.tag == "a":
            match = GAME_LINK.match(urlsplit(el.attrs.get("href", "")).path)
            if match:
                ids.append(int(match.group(1)))
    return ids


def _get(client, url):
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    return _parse(response.text)


# -------------------------------------------------------------------- tests


def test_dashboard_blocks(data_dir):
    _seed(data_dir)
    english = _catalogue("en")
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        seeded = [row[0] for row in conn.execute(
            "SELECT id FROM games ORDER BY played_at DESC").fetchall()]
    finally:
        conn.close()

    root = _get(_client(data_dir), URL)

    _one(root, "data-dashboard")
    assert not _marked(root, "data-dashboard-empty")

    # The weakness block: at least one card with all its parts.
    cards = _marked(root, "data-weakness-card")
    assert cards, "no weakness card"
    for rank, card in enumerate(cards, start=1):
        assert _numbers(_text(_inner(card, "data-rank"))) == [str(rank)], _text(card)
        category = _inner(card, "data-category")
        key = category.attrs["data-category"]
        assert _text(category) == english[f"category.{key}"], (key, _text(category))
        chip = _inner(card, "data-lens")
        lens = chip.attrs["data-lens"]
        assert lens in LENSES, lens
        assert _text(chip) == english[f"lens.{lens}"], (lens, _text(chip))
        assert _numbers(_text(_inner(card, "data-rating-points"))), _text(card)
        base = _numbers(_text(_inner(card, "data-base")))
        assert base and int(float(base[0])) >= 1, _text(card)
        card_text = _text(_inner(card, "data-card-text"))
        assert card_text and _numbers(card_text), card_text
    assert not _marked(root, "data-no-costs")

    # The plan-agreement line from the seeded review.
    agreement = _text(_one(root, "data-plan-agreement"))
    assert _matches(agreement, english["report.plan_agreement"]), agreement

    # Four key-number tiles.
    assert set(_tiles(root)) == TILES, list(_tiles(root))

    # Recent games: the three seeded games, newest first, each linking to its game view.
    rows = _marked(root, "data-recent-game")
    assert [_game_ids(row) for row in rows] == [[game_id] for game_id in seeded], \
        [_game_ids(row) for row in rows]


def test_time_class_toggle(data_dir):
    profile_id = _profile(data_dir, time_classes=("rapid", "blitz"))
    english = _catalogue("en")
    _play(profile_id, "r1", 5, _spec(4, {1: _m(20.0, "mistake", 10.0)}))
    client = _client(data_dir)

    # No analysed blitz game: the toggle stays, Blitz marked, a Rapid link, and the empty message.
    blitz = _get(client, f"{URL}?time_class=blitz")
    values = [value for value, _label, _current in _toggle(blitz)]
    assert "rapid" in values, values
    assert _current_class(blitz) == "blitz"
    message = _text(_one(blitz, "data-dashboard-empty"))
    assert _matches(message, english["dashboard.empty"]), message
    assert _label(blitz, "blitz") in message, (message, _label(blitz, "blitz"))
    assert str(WINDOW_DAYS) in _numbers(message), message
    assert not _marked(blitz, "data-weakness-card")
    assert _tiles(blitz) == {}

    # An unknown class: the default class, Rapid, with its dashboard.
    default = _get(client, URL)
    assert _current_class(default) == "rapid"
    unknown = _get(client, f"{URL}?time_class=purple")
    assert _current_class(unknown) == "rapid"
    assert [value for value, _l, _c in _toggle(unknown)] == [value for value, _l, _c in _toggle(default)]
    assert not _marked(unknown, "data-dashboard-empty")
    assert set(_tiles(unknown)) == TILES


def test_toggle_other_class(data_dir):
    _profile(data_dir, time_classes=("daily",))
    client = _client(data_dir)

    # Only daily enabled: Rapid, Blitz, Bullet, then Daily, then All; Daily is the default.
    page = _get(client, URL)
    assert [value for value, _label, _current in _toggle(page)] == ["rapid", "blitz", "bullet", "daily", "all"]
    assert _current_class(page) == "daily"

    # Rapid and blitz enabled: Rapid is the default, no Daily link.
    _settings(import__time_classes=["rapid", "blitz"])
    page = _get(_client(data_dir), URL)
    assert [value for value, _label, _current in _toggle(page)] == ["rapid", "blitz", "bullet", "all"]
    assert _current_class(page) == "rapid"


def test_dashboard_empty(data_dir):
    # The first run still redirects to the welcome screen.
    client = _client(data_dir)
    response = client.get(URL, follow_redirects=False)
    assert response.status_code in (302, 303, 307), response.status_code
    assert urlsplit(response.headers["location"]).path == "/welcome"

    # Past the first run, with no account: the existing empty state, no dashboard.
    _settings()
    root = _get(_client(data_dir), URL)
    states = _marked(root, "data-empty-state")
    assert len(states) == 1, [state.attrs for state in states]
    assert _text(states[0]), "the empty state has no text"
    assert not _marked(root, "data-dashboard")
    assert not _marked(root, "data-time-class-toggle")


def _headings_and_labels(root):
    dashboard = _one(root, "data-dashboard")
    headings = [_text(el) for el in _walk(dashboard) if el.tag in ("h1", "h2")]
    tiles = _tiles(root)
    labels = [_text(_inner(tiles[name], "data-label")) for name in sorted(tiles)]
    return headings, labels


def test_dashboard_polish(data_dir):
    english, polish = _catalogue("en"), _catalogue("pl")
    _seed(data_dir)

    en_headings, en_labels = _headings_and_labels(_get(_client(data_dir), URL))

    _settings(ui__language="pl")
    pl_headings, pl_labels = _headings_and_labels(_get(_client(data_dir), URL))

    assert en_headings and len(en_labels) == len(TILES), (en_headings, en_labels)
    assert len(pl_headings) == len(en_headings), (pl_headings, en_headings)
    assert len(pl_labels) == len(en_labels), (pl_labels, en_labels)
    # Each text comes from one catalogue key: its English value on the English page, its Polish one here.
    for en_text, pl_text in zip(en_headings + en_labels, pl_headings + pl_labels):
        assert en_text and pl_text, (en_text, pl_text)
        keys = [key for key, value in english.items() if isinstance(value, str) and _matches(en_text, value)]
        assert keys, (en_text, "English text not from en.json")
        assert any(isinstance(polish.get(key), str) and _matches(pl_text, polish[key]) for key in keys), (
            pl_text, {key: polish.get(key) for key in keys})
    assert pl_headings != en_headings
    assert pl_labels != en_labels


def test_tile_no_base(data_dir):
    profile_id = _profile(data_dir)
    # One analysed game: a player mistake, no clock; the opponent's blunder at 4 is the last move,
    # so no blunder is judged on either side.
    _play(profile_id, "quiet", 5, _spec(4, {1: _m(20.0, "mistake"), 4: _m(40.0, "blunder")}))

    root = _get(_client(data_dir), URL)

    tiles = _tiles(root)
    assert set(tiles) == TILES, list(tiles)
    for name in ("seconds_per_move", "luck", "awareness"):
        tile = tiles[name]
        assert _text(_inner(tile, "data-value")) == DASH, (name, _text(tile))
        assert _numbers(_text(_inner(tile, "data-base"))) == ["0"], (name, _text(tile))
        assert _deltas(tile) == [], (name, [el.attrs for el in _deltas(tile)])


def test_recent_unanalysed(data_dir):
    profile_id = _profile(data_dir)
    english = _catalogue("en")
    clean = _play(profile_id, "clean", 6, _spec(4))
    newest = _play(profile_id, "fresh", 2, _spec(4, {1: _m(40.0, "blunder"), 3: _m(20.0, "mistake")}),
                   analysed=False)

    root = _get(_client(data_dir), URL)

    rows = _marked(root, "data-recent-game")
    assert [_game_ids(row) for row in rows] == [[newest], [clean]], [_game_ids(row) for row in rows]
    fresh_summary = _text(_inner(rows[0], "data-errors"))
    clean_summary = _text(_inner(rows[1], "data-errors"))
    assert _matches(fresh_summary, english["dashboard.not_analysed"]), fresh_summary
    assert fresh_summary != clean_summary, (fresh_summary, clean_summary)


def test_delta_direction(data_dir):
    profile_id = _profile(data_dir)
    # Current window: 1 error per game, 30 s per move, the player's blunder at 1 unpunished by 2
    # (luck 100), the opponent's blunder at 4 unpunished by 5 (awareness 0).
    _play(profile_id, "now", 10, _spec(6, {
        1: _m(40.0, "blunder", 30.0), 2: _m(35.0), 3: _m(0.0, None, 30.0),
        4: _m(40.0, "blunder"), 5: _m(35.0, None, 30.0)}))
    # Previous window: 3 errors per game, 10 s per move, the player's blunder at 3 punished by 4
    # (luck 0), the opponent's blunder at 6 punished by 7 (awareness 100).
    _play(profile_id, "before", WINDOW_DAYS + 30, _spec(7, {
        1: _m(20.0, "mistake", 10.0), 3: _m(40.0, "blunder", 10.0), 5: _m(20.0, "mistake", 10.0),
        6: _m(40.0, "blunder"), 7: _m(0.0, None, 10.0)}))

    root = _get(_client(data_dir), URL)

    tiles = _tiles(root)
    expected = {"errors_per_game": "good", "seconds_per_move": "good", "luck": "muted", "awareness": "bad"}
    for name, meaning in expected.items():
        deltas = _deltas(tiles[name])
        assert len(deltas) == 1, (name, [el.attrs for el in deltas])
        marks = _classes(deltas[0]) & {"good", "bad", "muted"}
        assert marks == {meaning}, (name, deltas[0].attrs)


def test_no_weakness(data_dir):
    profile_id = _profile(data_dir)
    english = _catalogue("en")
    # Analysed games with no mistakes row and no review.
    _play(profile_id, "q1", 4, _spec(4, {1: _m(3.0, None, 12.0)}))
    _play(profile_id, "q2", 3, _spec(6))

    root = _get(_client(data_dir), URL)

    assert not _marked(root, "data-dashboard-empty")
    assert not _marked(root, "data-weakness-card")
    message = _text(_one(root, "data-no-costs"))
    assert _matches(message, english["dashboard.no_costs"]), message
    assert set(_tiles(root)) == TILES, list(_tiles(root))


def _svg(element):
    """The element itself when it is an <svg>, else the one <svg> inside it."""
    if element.tag == "svg":
        return element
    found = [el for el in _walk(element) if el.tag == "svg"]
    assert len(found) == 1, (element.attrs, len(found))
    return found[0]


def test_trend_chart(data_dir):
    weeks = 12
    _seed(data_dir)
    _settings(dashboard__trend_weeks=weeks)
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        played = [row[0] for row in conn.execute("SELECT played_at FROM games").fetchall()]
    finally:
        conn.close()
    today = datetime.now(timezone.utc).date()
    this_monday = today - timedelta(days=today.weekday())
    # Bucket index (oldest first) of each seeded game's Monday-started week.
    busy = set()
    for value in played:
        day = datetime.fromisoformat(value[:10]).date()
        monday = day - timedelta(days=day.weekday())
        busy.add(weeks - 1 - (this_monday - monday).days // 7)
    # Five games (plan 038 M5 adds one on the third game's day, plan 046 M2 one 30 days ago) in four weeks.
    assert len(played) == 5 and len(busy) == 4, (played, busy)

    root = _get(_client(data_dir), URL)

    # The trend SVG with one bar group per bucket and a <title> per non-empty week.
    chart = _one(root, "data-trend-chart")
    _svg(chart)
    groups = [el for el in _walk(chart) if "data-week" in el.attrs]
    assert len(groups) == weeks, [el.attrs for el in groups]
    titled = set()
    for index, group in enumerate(groups):
        titles = [el for el in _walk(group) if el.tag == "title"]
        if titles:
            assert len(titles) == 1, (index, len(titles))
            assert _numbers(_text(titles[0])), (index, _text(titles[0]))
            titled.add(index)
    assert titled == busy, (titled, busy)

    # The summary sentence.
    assert _text(_one(root, "data-trend-summary")), "the trend summary is empty"

    # "weekly · based on N games" with N the seeded games.
    base = _text(_one(root, "data-trend-base"))
    assert _numbers(base) == [str(len(played))], base

    # Four sparkline SVGs, one per key number.
    sparklines = [el for el in _walk(root) if "data-sparkline" in el.attrs]
    assert sorted(el.attrs["data-sparkline"] for el in sparklines) == sorted(TILES), \
        [el.attrs for el in sparklines]
    for sparkline in sparklines:
        _svg(sparkline)


# Card links (plan 038 M6 K11). Assumptions beyond those above:
# - a weakness card's link is the one <a> (the card itself or inside it) whose `href` path is `/mistakes`,
#   `/endgames` or `/openings`;
# - the card's per-game figure (win% lost over the games where the category occurred) is the element
#   carrying `data-per-game` inside the card, its value as its only number; its base is `data-base`;
# - the mistakes page markup is the one assumed in tests/web/test_mistakes_page.py: tabs `data-lens-tab`
#   (current one `aria-current="page"`), rows `data-category-row` with `data-cost` and `data-row-errors`
#   ("N errors in G games"), items `data-error-item` with chips carrying `data-category`, the subtitle
#   `data-games-base` ("based on N games", N the window's analysed games).
CARD_TARGETS = {"tactics": "/mistakes", "plans": "/mistakes", "other": "/mistakes",
                "endgames": "/endgames", "opening": "/openings"}


def _card_link(card):
    hrefs = {el.attrs.get("href", "") for el in [card, *_walk(card)]
             if el.tag == "a" and urlsplit(el.attrs.get("href", "")).path in set(CARD_TARGETS.values())}
    assert len(hrefs) == 1, (card.attrs, hrefs)
    return hrefs.pop()


def _card_lens_category(card):
    return _inner(card, "data-lens").attrs["data-lens"], _inner(card, "data-category").attrs["data-category"]


def _only_number(element):
    numbers = _numbers(_text(element))
    assert len(numbers) == 1, _text(element)
    return float(numbers[0])


def test_card_links(data_dir):
    from chess_coach.lenses import dictionary

    _seed(data_dir)
    client = _client(data_dir)

    root = _get(client, URL)
    time_class = _current_class(root)
    cards = _marked(root, "data-weakness-card")
    followed = [card for card in cards if _card_lens_category(card)[0] in ("tactics", "plans")]
    assert followed, [_card_lens_category(card) for card in cards]

    analysed = _sql_one(data_dir, "SELECT COUNT(*) FROM games WHERE analyzed_at IS NOT NULL"
                                  + ("" if time_class == "all" else " AND time_class = ?"),
                        () if time_class == "all" else (time_class,))
    for card in cards:
        lens, category = _card_lens_category(card)
        href = _card_link(card)
        assert urlsplit(href).path == CARD_TARGETS[lens], (lens, href)
        if CARD_TARGETS[lens] != "/mistakes":
            continue
        query = parse_qs(urlsplit(href).query)
        assert query.get("time_class") == [time_class], href
        assert query.get("lens") == [lens], href
        assert query.get("category") == [category], href

        # Following the link: only that category's items, the class, the lens and the row marked.
        page = _get(client, href)
        assert _current_class(page) == time_class
        tabs = [el for el in _walk(page) if "data-lens-tab" in el.attrs]
        assert [el.attrs["data-lens-tab"] for el in tabs if el.attrs.get("aria-current") == "page"] == [lens]
        items = [el for el in _walk(page) if "data-error-item" in el.attrs]
        assert items, href
        for item in items:
            chips = [el.attrs["data-category"] for el in _walk(item) if "data-category" in el.attrs]
            assert category in chips, (href, chips)
        rows = {el.attrs["data-category-row"]: el for el in _walk(page) if "data-category-row" in el.attrs}
        assert category in rows, (category, list(rows))
        row = rows[category]
        assert any(_is_current(el) for el in [row, *_walk(row)]), row.attrs

        # Each figure over its own base: the card over the games where the category occurred, the row over
        # the window's analysed games; both stand for the same win% lost.
        card_value, card_base = _only_number(_inner(card, "data-per-game")), _only_number(_inner(card, "data-base"))
        row_value = _only_number(_inner(row, "data-cost"))
        row_errors = [float(n) for n in _numbers(_text(_inner(row, "data-row-errors")))]
        page_base = _only_number(_one(page, "data-games-base"))
        assert page_base == analysed, (page_base, analysed)
        assert len(row_errors) == 2 and row_errors[1] == card_base, (row_errors, card_base)
        assert 1 <= card_base <= page_base, (card_base, page_base)
        assert abs(card_value * card_base - row_value * page_base) <= 0.5 * (card_base + page_base), (
            card_value, card_base, row_value, page_base)

    # Endgames and opening cards: only those lenses left, so their cards show.
    picked = {}
    for lens in ("endgames", "opening"):
        picked[lens] = sorted(key for key, value in dictionary.CATEGORIES.items() if value == lens)[0]
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        conn.execute("DELETE FROM mistakes WHERE lens NOT IN ('endgames', 'opening') OR lens IS NULL")
        conn.execute("DELETE FROM note_reviews")
        free = conn.execute(
            "SELECT m.game_id, m.ply FROM moves m JOIN games g ON g.id = m.game_id"
            " WHERE g.analyzed_at IS NOT NULL AND m.color = g.color"
            " AND NOT EXISTS (SELECT 1 FROM mistakes mk WHERE mk.game_id = m.game_id AND mk.ply = m.ply)"
            " ORDER BY m.game_id, m.ply LIMIT 2").fetchall()
        assert len(free) == 2, free
        for (game_id, ply), (lens, category) in zip(free, picked.items()):
            conn.execute("UPDATE moves SET win_drop = 30.0, quality = 'mistake' WHERE game_id = ? AND ply = ?",
                         (game_id, ply))
            conn.execute(
                "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                " VALUES (?, ?, ?, ?, 'mistake', ?)",
                (game_id, ply, lens, category, json.dumps({"phase": "endgame", "win_drop": 30.0})))
        conn.commit()
    finally:
        conn.close()

    root = _get(_client(data_dir), URL)
    links = {_card_lens_category(card)[0]: _card_link(card) for card in _marked(root, "data-weakness-card")}
    assert "endgames" in links and "opening" in links, links
    assert urlsplit(links["endgames"]).path == "/endgames", links
    assert urlsplit(links["opening"]).path == "/openings", links


def _sql_one(data_dir, query, params=()):
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        return conn.execute(query, params).fetchone()[0]
    finally:
        conn.close()


# Training block (plan 043 M5 K6). Assumptions beyond those above (the plan fixes the link `/train`, the
# `data-empty="none_due"` marker and the setting `training.seconds_per_position`; not the rest):
# - the training block is the one element carrying `data-training-block`; a profile without drills has none;
# - inside it: an element carrying `data-due-count` ("N positions due today", N its only number), an element
#   carrying `data-minutes` ("… about M minutes", M its only number) and an <a> whose `href` path is `/train`;
# - with drills but none due, the block itself or an element inside it carries `data-empty="none_due"`.


def _train_links(block):
    return [el for el in [block, *_walk(block)] if el.tag == "a" and urlsplit(el.attrs.get("href", "")).path == "/train"]


def test_training_block(data_dir):
    _seed(data_dir)
    seconds = Settings.load().get("training.seconds_per_position")
    assert seconds == 40, seconds

    # The seeded drills: 2 due today, about ceil(2 * 40 / 60) = 2 minutes, a link to /train.
    root = _get(_client(data_dir), URL)
    block = _one(root, "data-training-block")
    assert _numbers(_text(_inner(block, "data-due-count"))) == ["2"], _text(block)
    assert _numbers(_text(_inner(block, "data-minutes"))) == ["2"], _text(block)
    assert _train_links(block), block.attrs
    assert not [el for el in [block, *_walk(block)] if el.attrs.get("data-empty") == "none_due"]

    # Drills, none due: the none_due state, still with the link.
    later = (datetime.now().date() + timedelta(days=5)).isoformat()
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        conn.execute("UPDATE drills SET due_on = ?", (later,))
        conn.commit()
    finally:
        conn.close()
    root = _get(_client(data_dir), URL)
    block = _one(root, "data-training-block")
    assert [el for el in [block, *_walk(block)] if el.attrs.get("data-empty") == "none_due"], _text(block)
    assert _train_links(block), block.attrs

    # No drills: no block.
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        conn.execute("DELETE FROM drills")
        conn.commit()
    finally:
        conn.close()
    root = _get(_client(data_dir), URL)
    assert not _marked(root, "data-training-block")
