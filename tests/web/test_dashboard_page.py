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

    # Recent games: the newest seeded games up to `dashboard.recent_games`, newest first, each linking to its
    # game view.
    from chess_coach.settings import Settings

    shown = seeded[:int(Settings.load().get("dashboard.recent_games"))]
    assert len(shown) < len(seeded), "the seed no longer has more games than the recent list shows"
    rows = _marked(root, "data-recent-game")
    assert [_game_ids(row) for row in rows] == [[game_id] for game_id in shown], \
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
    # Six games (plan 038 M5 adds one on the third game's day, plan 046 M2 one 30 days ago, plan 062 one on the
    # second game's day) in four weeks.
    assert len(played) == 6 and len(busy) == 4, (played, busy)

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


# ---------------------------------------------------------------- plan 062 M5: clock and results
#
# API assumptions (plan 062 AC-06 fixes the data attributes; not the rest of the markup):
# - a clock figure's name is its element's text without the `data-value` and `data-base` texts; its value
#   is `data-value` ("—" or a number), its base `data-base`;
# - a tilt group's score and errors per game are the numbers of `data-score` and `data-errors`, its base
#   `data-base`; a cause row's games and an ending's games are the number of its `data-games`;
# - the losses block's base is the `data-base` that is a direct part of the block, not of a row.

FIGURES = ["pressure_rate", "calm_rate", "fast_blunder_rate", "slow_blunder_rate", "time_deviation"]
WIDTH = re.compile(r"width:\s*([\d.]+)%")


def _at(days_ago, minutes):
    """An ISO UTC time `days_ago` days before today at 12:00 plus `minutes`."""
    moment = datetime.combine(datetime.now(timezone.utc).date() - timedelta(days=days_ago),
                              datetime.min.time(), timezone.utc) + timedelta(hours=12, minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clock_game(profile_id, source_id, played_at, result, termination, time_class="rapid", clocks=(),
                analysed=True):
    """A White game on LINE; `clocks` as (clock_after, time_spent, quality) for its first plies."""
    conn = db.connect()
    try:
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, termination, time_class,"
            " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn, analyzed_at,"
            " analysis_engine_key) VALUES (?, ?, ?, 'white', ?, ?, ?, '600+5', 1500, ?, 1500, 'Ruy Lopez', '',"
            " ?, ?)",
            (profile_id, source_id, played_at, result, termination, time_class, f"opp-{source_id}",
             _played_at(0) if analysed else None, "e" if analysed else None),
        ).lastrowid
        for ply, (clock_after, seconds, quality) in enumerate(clocks, start=1):
            fen, uci = LINE[ply - 1]
            drop = {"blunder": 35.0, "mistake": 20.0, None: 0.0}[quality]
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, clock_after, time_spent,"
                " win_before, win_after, win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 50.0, ?, ?, ?)",
                (game_id, ply, "white" if ply % 2 else "black", chess.Board(fen).san(chess.Move.from_uci(uci)),
                 uci, fen, clock_after, seconds, 50.0 - drop, drop, quality),
            )
        conn.commit()
    finally:
        conn.close()
    return game_id


def _own_text(element, skip):
    """The element's text without the texts of its descendants carrying any attribute of `skip`."""
    parts = []

    def collect(node):
        for child in node.children:
            if isinstance(child, str):
                parts.append(child)
            elif not any(name in child.attrs for name in skip):
                collect(child)

    collect(element)
    return " ".join("".join(parts).split())


def _figures(root):
    section = _one(root, "data-clock-results")
    block = _inner(section, "data-clock")
    figures = [el for el in _walk(block) if "data-clock-figure" in el.attrs]
    return {el.attrs["data-clock-figure"]: el for el in figures}, [el.attrs["data-clock-figure"] for el in figures]


def _tilt(root):
    block = _inner(_one(root, "data-clock-results"), "data-tilt")
    groups = {}
    for el in _walk(block):
        if "data-tilt-group" in el.attrs:
            groups[el.attrs["data-tilt-group"]] = (
                _numbers(_text(_inner(el, "data-score"))), _numbers(_text(_inner(el, "data-errors"))),
                _text(_inner(el, "data-base")))
    return groups


def _losses(root):
    block = _inner(_one(root, "data-clock-results"), "data-losses")
    causes = [(el.attrs["data-loss-cause"], _numbers(_text(_inner(el, "data-games"))),
               WIDTH.search(_inner(el, "data-bar").attrs.get("style", "")), _own_text(el, {"data-games"}))
              for el in _walk(block) if "data-loss-cause" in el.attrs]
    endings = [(el.attrs["data-loss-ending"], _numbers(_text(_inner(el, "data-games"))),
                _own_text(el, {"data-games"}))
               for el in _walk(block) if "data-loss-ending" in el.attrs]
    return block, causes, endings


def _order(root, names):
    """The document position of the first element carrying each attribute of `names`."""
    positions = {}
    for index, el in enumerate(_walk(root)):
        for name in names:
            if name in el.attrs and name not in positions:
                positions[name] = index
    return positions


def _clock_setup(data_dir):
    """Rapid: a lost game on time with clocks, a win 20 minutes later, a lost game resigned without clocks.

    Blitz: one win. Bullet: one game not analysed.
    """
    profile_id = _profile(data_dir, time_classes=("rapid", "blitz", "bullet"))
    clocks = [(500.0, 100.0, None), (590.0, 10.0, None), (300.0, 200.0, "blunder"), (580.0, 10.0, None),
              (30.0, 270.0, "mistake"), (570.0, 10.0, None), (20.0, 15.0, "blunder"), (560.0, 10.0, None)]
    _clock_game(profile_id, "lost-on-time", _at(10, 0), "loss", "timeout", clocks=clocks)
    _clock_game(profile_id, "win-after", _at(10, 20), "win", "resigned",
                clocks=[(590.0, 15.0, None), (590.0, 10.0, None)])
    _clock_game(profile_id, "resigned", _at(5, 0), "loss", "resigned",
                clocks=[(None, None, "mistake"), (None, None, None)])
    _clock_game(profile_id, "blitz-win", _at(3, 0), "win", "checkmated", time_class="blitz",
                clocks=[(170.0, 10.0, None), (175.0, 5.0, None)])
    _clock_game(profile_id, "bullet", _at(2, 0), "loss", "timeout", time_class="bullet", analysed=False)
    return profile_id


def test_clock_results_section(data_dir):
    """Plan 062 AC-06: the section's place, its three blocks and their parts on the rapid games."""
    from chess_coach.lenses import clock_results, dashboard

    _clock_setup(data_dir)
    english = _catalogue("en")
    root = _get(_client(data_dir), f"{URL}?time_class=rapid")

    # After the key-number tiles, before the trend.
    order = _order(root, ["data-key-number", "data-clock-results", "data-trend-chart"])
    assert order["data-key-number"] < order["data-clock-results"] < order["data-trend-chart"], order
    section = _one(root, "data-clock-results")
    assert _matches(_text([el for el in _walk(section) if el.tag == "h2"][0]), english["dashboard.clock.title"])

    # The clock block: five figures in order, each a name, a value or "—", and a base text.
    figures, names = _figures(root)
    assert names == FIGURES, names
    conn = db.connect()
    try:
        since, until = dashboard.window(datetime.now().date(), WINDOW_DAYS)
        expected = clock_results.clock(conn, 1, Settings.load(), since, until, "rapid")
    finally:
        conn.close()
    for name in FIGURES:
        element = figures[name]
        label = _own_text(element, {"data-value", "data-base"})
        assert label == english[f"dashboard.clock.figure.{name}"], (name, label)
        value = _text(_inner(element, "data-value"))
        stat = expected[name]
        if stat.value is None:
            assert value == DASH, (name, value)
        else:
            assert [float(number) for number in _numbers(value)] == [round(stat.value, 1)], (name, value, stat)
        base = _text(_inner(element, "data-base"))
        assert base and _numbers(base), (name, base)
    assert expected["pressure_rate"].value is not None and expected["calm_rate"].value is not None, expected
    note = _inner(section, "data-no-clock")
    assert note.attrs["data-no-clock"] == "1", note.attrs
    assert _matches(_text(note), english["dashboard.clock.no_clock.one"]) and _numbers(_text(note)) == ["1"]

    # The tilt block: the win 20 minutes after the loss; the two losses in the other group.
    tilt = _tilt(root)
    assert list(tilt) == ["after_loss", "other"], list(tilt)
    score, errors, base = tilt["after_loss"]
    assert [float(n) for n in score] == [100.0] and [float(n) for n in errors] == [0.0], tilt["after_loss"]
    assert _matches(base, english["dashboard.tilt.base.one"]) and _numbers(base) == ["1"], base
    score, errors, base = tilt["other"]
    assert [float(n) for n in score] == [0.0] and [float(n) for n in errors] == [2.0], tilt["other"]
    assert _numbers(base) == ["2"], base

    # The losses block: on time and outplayed, half each; ended on time and resigned.
    block, causes, endings = _losses(root)
    assert sorted((key, games) for key, games, _width, _name in causes) == [("outplayed", ["1"]),
                                                                           ("timeout", ["1"])], causes
    for key, _games, width, name in causes:
        assert width and float(width.group(1)) == 50.0, (key, width)
        assert name.startswith(english[f"dashboard.losses.cause.{key}"]), (key, name)
    assert [(key, games) for key, games, _name in endings] == [("resigned", ["1"]), ("timeout", ["1"])], endings
    for key, _games, name in endings:
        assert name == english[f"dashboard.losses.ending.{key}"], (key, name)
    own_bases = [el for el in _walk(block) if "data-base" in el.attrs
                 and not any(name in node.attrs for node in _ancestors_to(el, block)
                             for name in ("data-loss-cause", "data-loss-ending"))]
    assert len(own_bases) == 1 and _numbers(_text(own_bases[0])) == ["2"], [_text(el) for el in own_bases]
    assert not [el for el in _walk(block) if "data-no-losses" in el.attrs]


def _ancestors_to(element, stop):
    node = element.parent
    while node is not None and node is not stop:
        yield node
        node = node.parent


def test_clock_results_toggle(data_dir):
    """Plan 062 AC-06: the class toggle changes the figures; no analysed game in the window, no section."""
    profile_id = _clock_setup(data_dir)
    client = _client(data_dir)

    blitz = _get(client, f"{URL}?time_class=blitz")
    tilt = _tilt(blitz)
    assert _numbers(tilt["after_loss"][2]) == ["0"] and _numbers(tilt["other"][2]) == ["1"], tilt
    assert [float(n) for n in tilt["other"][0]] == [100.0], tilt
    block, causes, endings = _losses(blitz)
    assert causes == [] and endings == [], (causes, endings)
    assert [el for el in _walk(block) if "data-no-losses" in el.attrs], _text(block)
    assert not [el for el in _walk(_one(blitz, "data-clock-results")) if "data-no-clock" in el.attrs]

    # Every class: the rapid and blitz games together.
    every = _get(client, f"{URL}?time_class=all")
    assert _numbers(_tilt(every)["other"][2]) == ["3"], _tilt(every)

    # Bullet has only a game not analysed; a window with no game at all.
    assert not _marked(_get(client, f"{URL}?time_class=bullet"), "data-clock-results")
    _clock_game(profile_id, "old-blitz", _at(WINDOW_DAYS + 30, 0), "loss", "timeout", time_class="daily")
    _settings(import__time_classes=["rapid", "blitz", "bullet", "daily"])
    assert not _marked(_get(_client(data_dir), f"{URL}?time_class=daily"), "data-clock-results")


def test_clock_results_gap_setting(data_dir):
    """Plan 062 AC-07: a gap of 10 minutes leaves the win 20 minutes after the loss in the other group."""
    _clock_setup(data_dir)
    _settings(dashboard__tilt_gap_minutes=10)
    tilt = _tilt(_get(_client(data_dir), f"{URL}?time_class=rapid"))
    assert _numbers(tilt["after_loss"][2]) == ["0"] and _numbers(tilt["other"][2]) == ["3"], tilt


def test_clock_results_polish(data_dir):
    """Plan 062 AC-12: the section's titles, figure, cause and ending names come from the Polish catalogue."""
    _clock_setup(data_dir)
    polish = _catalogue("pl")
    _settings(ui__language="pl")
    root = _get(_client(data_dir), f"{URL}?time_class=rapid")
    section = _one(root, "data-clock-results")
    titles = [_text(el) for el in _walk(section) if el.tag in ("h2", "h3", "h4")]
    for key in ("dashboard.clock.title", "dashboard.clock.heading", "dashboard.tilt.heading",
                "dashboard.losses.heading", "dashboard.losses.causes", "dashboard.losses.endings"):
        assert polish[key] in titles, (key, polish[key], titles)
    figures, _names = _figures(root)
    for name, element in figures.items():
        assert _own_text(element, {"data-value", "data-base"}) == polish[f"dashboard.clock.figure.{name}"], name
    _block, causes, endings = _losses(root)
    for key, _games, _width, name in causes:
        assert name.startswith(polish[f"dashboard.losses.cause.{key}"]), (key, name)
    for key, _games, name in endings:
        assert name == polish[f"dashboard.losses.ending.{key}"], (key, name)


def test_clock_results_seeded(data_dir):
    """Plan 062 AC-13: the seeded data fills the clock figures, the after-loss group and a cause row."""
    _seed(data_dir)
    root = _get(_client(data_dir), URL)
    figures, _names = _figures(root)
    for name in ("pressure_rate", "calm_rate", "fast_blunder_rate", "slow_blunder_rate"):
        value = _text(_inner(figures[name], "data-value"))
        assert value != DASH and _numbers(value), (name, value)
    tilt = _tilt(root)
    assert int(_numbers(tilt["after_loss"][2])[0]) >= 1, tilt
    _block, causes, _endings = _losses(root)
    assert causes, "no cause row on the seeded data"
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        terminations = {row[0] for row in conn.execute("SELECT termination FROM games")}
    finally:
        conn.close()
    assert terminations <= {"resigned", "checkmated", "timeout", "agreed"}, terminations


def test_clock_results_base_plural(data_dir):
    """Plan 062 AC-14: the after-a-loss base texts use the plural forms; one game reads "based on 1 game"."""
    _clock_setup(data_dir)
    tilt = _tilt(_get(_client(data_dir), f"{URL}?time_class=rapid"))
    assert tilt["after_loss"][2] == "based on 1 game", tilt["after_loss"]
    assert tilt["other"][2] == "based on 2 games", tilt["other"]

    # Polish: one game takes the `one` form, two games the `few` form, from the Polish catalogue.
    polish = _catalogue("pl")
    _settings(ui__language="pl")
    tilt = _tilt(_get(_client(data_dir), f"{URL}?time_class=rapid"))
    assert tilt["after_loss"][2] == polish["dashboard.tilt.base.one"].format(count=1), tilt["after_loss"]
    assert tilt["other"][2] == polish["dashboard.tilt.base.few"].format(count=2), tilt["other"]


def test_clock_results_no_clock_plural(data_dir):
    """Plan 062 AC-17: the no-clock note uses the plural forms; one game reads "1 game without a clock"."""
    profile_id = _clock_setup(data_dir)
    note = _inner(_one(_get(_client(data_dir), f"{URL}?time_class=rapid"), "data-clock-results"), "data-no-clock")
    assert "1 game without a clock" in _text(note), _text(note)
    assert "1 games" not in _text(note), _text(note)

    # A second rapid game without a clock: the English plural.
    _clock_game(profile_id, "resigned-again", _at(4, 0), "loss", "resigned",
                clocks=[(None, None, None), (None, None, None)])
    note = _inner(_one(_get(_client(data_dir), f"{URL}?time_class=rapid"), "data-clock-results"), "data-no-clock")
    assert note.attrs["data-no-clock"] == "2", note.attrs
    assert "2 games without a clock" in _text(note), _text(note)

    # Polish: two games take the `few` form of the Polish catalogue.
    polish = _catalogue("pl")
    _settings(ui__language="pl")
    note = _inner(_one(_get(_client(data_dir), f"{URL}?time_class=rapid"), "data-clock-results"), "data-no-clock")
    assert _text(note) == polish["dashboard.clock.no_clock.few"].format(count=2), _text(note)


def test_clock_results_errors_format(data_dir):
    """Plan 062 AC-18: errors per game read with one decimal, the format of the key-number tiles."""
    profile_id = _clock_setup(data_dir)
    # A draw without errors a week ago follows a win: the other group has 4 errors in 3 games.
    _clock_game(profile_id, "draw-later", _at(7, 0), "draw", "agreed",
                clocks=[(590.0, 10.0, None), (590.0, 10.0, None)])
    root = _get(_client(data_dir), f"{URL}?time_class=rapid")
    block = _inner(_one(root, "data-clock-results"), "data-tilt")
    errors = {el.attrs["data-tilt-group"]: _text(_inner(el, "data-errors"))
              for el in _walk(block) if "data-tilt-group" in el.attrs}
    assert errors == {"after_loss": "0.0", "other": "1.3"}, errors

    # The key-number tile writes errors per game the same way: 4 errors in 4 rapid games.
    tile = _text(_inner(_tiles(root)["errors_per_game"], "data-value"))
    assert tile == "1.0", tile
