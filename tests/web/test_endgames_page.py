"""Endgames page (plan 046 M3, K1-K5, K8)."""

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

import pytest
from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db
from chess_coach.lenses import endgame_stats
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (plan 046 M3 fixes the route `/endgames`, the query parameter
# `time_class`, the markers `data-empty="no_games"` and `data-empty="no_winning"`, the settings
# `dashboard.window_days`, `thresholds.endgame_max_non_pawn_material`, `thresholds.endgame_no_queens`,
# `endgames.weak_conversion_pct`, `ui.language`, the catalogue keys `endgames.type.<t>`, and the link
# `/games/<id>?ply=<flagged ply>`; not the rest of the markup):
# - the page is the one element carrying `data-endgames`; the no-account empty state is an element carrying
#   `data-empty-state` (the existing `empty.html`), with no `data-endgames`;
# - the empty states are elements carrying `data-empty="no_games"` or `data-empty="no_winning"`;
# - the subtitle is the one element carrying `data-endgames-subtitle`; its text holds
#   `thresholds.endgame_max_non_pawn_material` as a number; the "no queens" part is an element carrying
#   `data-no-queens` inside it, present only when `thresholds.endgame_no_queens` is on;
# - each card is an element carrying `data-endgame-card="<name>"` with name `conversion`, `thrown` or `drop`;
#   inside each card an element carrying `data-card-title` (its title, the text of one catalogue key);
# - inside the conversion card: an element carrying `data-conversion-pct` (the %, its only number) and one
#   carrying `data-conversion-count` ("M of N", M and N its only numbers, in that order);
# - inside the thrown card: an element carrying `data-thrown-count` (its only number the thrown wins), one
#   carrying `data-thrown-draws` (its only number the draws) and one carrying `data-rating-points`
#   ("≈ P rating points ...", P its only number);
# - each conversion-by-type row is an element carrying `data-type-row="<type>"` (pawn, minor, rook,
#   rook_minor, queen); inside it an element carrying `data-type-name` (the translated type name) and the
#   bar, an element carrying `data-bar`; a bar below `endgames.weak_conversion_pct` also carries `data-weak`;
# - each thrown-wins row is an element carrying `data-thrown-row`; inside it an element carrying
#   `data-opponent` (its text holds the opponent's name), the chip, an element carrying
#   `data-move-kind="forcing"` or `data-move-kind="quiet"`, and the row link, the row itself or an <a> inside
#   it whose `href` is `/games/<id>?ply=<flagged ply>`.
# The seeded data come from `tools/seed_ui_data.py` (profile lichess:alice; the endgame game is the one game
# with a `wasted_win` mistake row, rapid, drawn, played 30 days ago), seeded once and copied per test. The
# app is created without entering the client as a context manager, so no startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
URL = "/endgames"
SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
LOCALES = Path(chess_coach.__file__).parent / "locales"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
GAME_LINK = re.compile(r"^/games/(\d+)$")
CARDS = ("conversion", "thrown", "drop")
WINDOW_DAYS = 90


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


def _endgame_game(data_dir):
    """(game_id, flagged ply, opponent_name) of the seeded endgame game."""
    rows = _sql(data_dir, "SELECT game_id, ply FROM mistakes WHERE category = 'wasted_win'")
    assert len(rows) == 1, rows
    game_id, ply = rows[0]
    opponent = _sql(data_dir, "SELECT opponent_name FROM games WHERE id = ?", (game_id,))[0][0]
    assert opponent, game_id
    return game_id, ply, opponent


def _played_at(days_ago):
    day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
    return f"{day.isoformat()}T12:00:00Z"


def _profile(data_dir):
    """A current profile `lichess:alice` with no games; returns its id."""
    data_dir.mkdir(parents=True, exist_ok=True)
    _settings(profiles__current="lichess:alice", import__time_classes=["rapid"],
              dashboard__window_days=WINDOW_DAYS)
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        conn.commit()
    finally:
        conn.close()
    return profile_id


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


def _empty_states(root):
    return [el.attrs["data-empty"] for el in _all(root, "data-empty")]


def _cards(root):
    cards = {}
    for el in _all(root, "data-endgame-card"):
        name = el.attrs["data-endgame-card"]
        assert name in CARDS, name
        assert name not in cards, ("two cards with the same name", name)
        cards[name] = el
    return cards


def _type_rows(root):
    rows = {}
    for el in _all(root, "data-type-row"):
        name = el.attrs["data-type-row"]
        assert name not in rows, ("two rows for one type", name)
        rows[name] = el
    return rows


def _row_links(row):
    """(game id, ply values) of each game link of the row."""
    links = []
    for el in _self_and_walk(row):
        if el.tag != "a":
            continue
        href = el.attrs.get("href", "")
        match = GAME_LINK.match(urlsplit(href).path)
        if match:
            links.append((int(match.group(1)), parse_qs(urlsplit(href).query).get("ply")))
    return links


def _get(client, url):
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    return _parse(response.text)


# -------------------------------------------------------------------- tests


def test_endgames_page_seeded(seeded):
    game_id, ply, opponent = _endgame_game(seeded)
    cost_k = Settings.load().get("lenses.cost_k")

    root = _get(_client(seeded), URL)

    _one(root, "data-endgames")
    assert _empty_states(root) == [], _empty_states(root)
    cards = _cards(root)
    assert set(cards) == set(CARDS), list(cards)

    # Conversion: 0% and "0 of 1".
    conversion = cards["conversion"]
    assert _numbers(_text(_inner(conversion, "data-conversion-pct"))) == [0.0], _text(conversion)
    assert _numbers(_text(_inner(conversion, "data-conversion-count"))) == [0.0, 1.0], _text(conversion)

    # Thrown wins: 1, of them 1 draw, worth cost_k * (1 - 0.5) rating points.
    thrown = cards["thrown"]
    assert _numbers(_text(_inner(thrown, "data-thrown-count"))) == [1.0], _text(thrown)
    assert _numbers(_text(_inner(thrown, "data-thrown-draws"))) == [1.0], _text(thrown)
    assert _numbers(_text(_inner(thrown, "data-rating-points"))) == [cost_k * 0.5], _text(thrown)

    # The drop card has content.
    assert _text(cards["drop"]), "the drop card is empty"

    # One conversion-by-type row: Rook.
    assert list(_type_rows(root)) == ["rook"], list(_type_rows(root))

    # One thrown-wins row: the opponent, a Forcing chip, the link to the decisive move.
    rows = _all(root, "data-thrown-row")
    assert len(rows) == 1, [row.attrs for row in rows]
    row = rows[0]
    assert opponent in _text(_inner(row, "data-opponent")), (opponent, _text(row))
    assert _inner(row, "data-move-kind").attrs["data-move-kind"] == "forcing", _text(row)
    assert _row_links(row) == [(game_id, [str(ply)])], (_row_links(row), game_id, ply)


def test_endgames_empty_states(data_dir, _seeded_template, tmp_path, monkeypatch):
    # No account: the existing empty state, no page.
    _settings()
    root = _get(_client(data_dir), URL)
    states = _marked(root, "data-empty-state")
    assert len(states) == 1, [state.attrs for state in states]
    assert _text(states[0]), "the empty state has no text"
    assert not _marked(root, "data-endgames")

    # A profile whose only analysed game is outside the window: no_games.
    profile_id = _profile(data_dir)
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class,"
            " time_control, player_rating, opponent_name, opponent_rating, opening_name, pgn,"
            " analyzed_at, analysis_engine_key)"
            " VALUES (?, 'old', ?, 'white', 'loss', 'rapid', '600+5', 1500, 'bob', 1500, 'Ruy Lopez', '', ?, 'e')",
            (profile_id, _played_at(WINDOW_DAYS + 30), _played_at(0)))
        conn.commit()
    finally:
        conn.close()
    root = _get(_client(data_dir), URL)
    assert _empty_states(root) == ["no_games"], _empty_states(root)
    assert not _all(root, "data-thrown-row")

    # A profile with games in the window, none reaching a winning endgame: the seeded data in a second
    # data folder, the endgame game moved out of the window. no_winning, the drop card still shown.
    other = tmp_path / "other"
    shutil.copytree(_seeded_template, other)
    monkeypatch.setenv("CHESS_COACH_DATA", str(other))
    source, username = _sql(other, "SELECT source, username FROM profiles")[0]
    _settings(profiles__current=f"{source}:{username}", dashboard__window_days=WINDOW_DAYS)
    game_id, _ply, _opponent = _endgame_game(other)
    _sql(other, "UPDATE games SET played_at = ? WHERE id = ?", (_played_at(WINDOW_DAYS * 4), game_id),
         commit=True)
    assert _sql(other, "SELECT COUNT(*) FROM games WHERE analyzed_at IS NOT NULL AND played_at >= ?",
                (_played_at(WINDOW_DAYS - 1),))[0][0] >= 1

    root = _get(_client(other), URL)

    _one(root, "data-endgames")
    assert _empty_states(root) == ["no_winning"], _empty_states(root)
    assert "drop" in _cards(root), list(_cards(root))
    assert _text(_cards(root)["drop"]), "the drop card is empty"
    assert not _all(root, "data-thrown-row")


def _endgame_class(data_dir):
    game_id, _ply, _opponent = _endgame_game(data_dir)
    return _sql(data_dir, "SELECT time_class, played_at FROM games WHERE id = ?", (game_id,))[0]


def test_endgames_filters(seeded):
    time_class, played_at = _endgame_class(seeded)
    assert time_class == "rapid", time_class
    assert not _sql(seeded, "SELECT 1 FROM games WHERE time_class = 'blitz' AND analyzed_at IS NOT NULL")
    client = _client(seeded)

    # The seeded profile has no blitz game: no_games.
    blitz = _get(client, f"{URL}?time_class=blitz")
    assert _empty_states(blitz) == ["no_games"], _empty_states(blitz)
    assert not _all(blitz, "data-thrown-row")
    assert not _type_rows(blitz)

    # A 20-day window: the endgame game, 30 days old, drops out; the newer seeded games stay.
    days_old = (datetime.now(timezone.utc).date() - datetime.fromisoformat(played_at[:10]).date()).days
    assert days_old == 30, played_at
    _settings(dashboard__window_days=20)
    narrow = _get(_client(seeded), f"{URL}?time_class=rapid")
    assert _empty_states(narrow) == ["no_winning"], _empty_states(narrow)
    assert not _all(narrow, "data-thrown-row")
    assert not _type_rows(narrow)


def test_endgames_subtitle_settings(seeded):
    _settings(thresholds__endgame_max_non_pawn_material=10, thresholds__endgame_no_queens=True)
    root = _get(_client(seeded), URL)
    subtitle = _one(root, "data-endgames-subtitle")
    assert 10.0 in _numbers(_text(subtitle)), _text(subtitle)
    assert _text(_inner(subtitle, "data-no-queens")), "the no-queens part is empty"

    # No-queens off: the part is gone, the material limit stays.
    _settings(thresholds__endgame_no_queens=False)
    root = _get(_client(seeded), URL)
    subtitle = _one(root, "data-endgames-subtitle")
    assert not _all(subtitle, "data-no-queens"), _text(subtitle)
    assert 10.0 in _numbers(_text(subtitle)), _text(subtitle)


def _weak_rows(root):
    """{type: carries data-weak} of the bar of each conversion-by-type row."""
    return {name: "data-weak" in _inner(row, "data-bar").attrs for name, row in _type_rows(root).items()}


def test_endgames_weak_bar_setting(seeded):
    default = Settings.load().get("endgames.weak_conversion_pct")
    assert default == 55, default

    # Rook converted 0%, below 55: the weak marker.
    assert _weak_rows(_get(_client(seeded), URL)) == {"rook": True}

    # The setting at 0: nothing is below it, no bar is weak.
    _settings(endgames__weak_conversion_pct=0)
    root = _get(_client(seeded), URL)
    assert _weak_rows(root) == {"rook": False}
    assert not _all(root, "data-weak")


def _titles_and_types(root):
    cards = _cards(root)
    titles = [_text(_inner(cards[name], "data-card-title")) for name in CARDS if name in cards]
    types = {name: _text(_inner(row, "data-type-name")) for name, row in _type_rows(root).items()}
    return titles, types


def test_endgames_polish(seeded):
    english, polish = _catalogue("en"), _catalogue("pl")

    en_titles, en_types = _titles_and_types(_get(_client(seeded), URL))
    _settings(ui__language="pl")
    pl_titles, pl_types = _titles_and_types(_get(_client(seeded), URL))

    # Type names: the catalogue's `endgames.type.<t>` value in each language.
    assert list(pl_types) == ["rook"], pl_types
    assert en_types == {"rook": english["endgames.type.rook"]}, en_types
    assert pl_types == {"rook": polish["endgames.type.rook"]}, pl_types

    # Card titles: three, each the value of one `endgames.*` key, English here and Polish there.
    assert len(en_titles) == len(pl_titles) == len(CARDS), (en_titles, pl_titles)
    for en_text, pl_text in zip(en_titles, pl_titles):
        keys = [key for key, value in english.items()
                if key.startswith("endgames.") and isinstance(value, str) and _matches(en_text, value)]
        assert keys, (en_text, "English title not from an endgames.* key")
        assert any(isinstance(polish.get(key), str) and _matches(pl_text, polish[key]) for key in keys), (
            pl_text, {key: polish.get(key) for key in keys})
    assert pl_titles != en_titles, pl_titles


@pytest.mark.parametrize("ratio, shown", [(0.5, False), (1.0, False), (2.0, True)])
def test_drop_ratio_sentence(seeded, monkeypatch, ratio, shown):
    # "Your endgames cost N× more" only when the endgame drop really is larger than the middlegame one.
    real = endgame_stats.summary

    def summary(games, settings):
        stats = real(games, settings)
        stats["ratio"] = ratio
        return stats

    monkeypatch.setattr(endgame_stats, "summary", summary)
    drop = _cards(_get(_client(seeded), URL))["drop"]
    sentence = _pattern(_catalogue("en")["endgames.drop.ratio"])
    assert (sentence.search(" ".join(_text(drop).split())) is not None) is shown, _text(drop)
