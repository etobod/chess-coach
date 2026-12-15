"""Plan 043 M4: the answer route of the /train page."""

import sys
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import chess
from fastapi.testclient import TestClient

from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_evaluate import _install_fake_engine  # noqa: E402

# API assumptions kept in one place (plan 043 M4 fixes the route, its fields and its JSON names):
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765; the CSRF token is on
#   the dashboard page in an element whose name contains "csrf"; a POST carries it as that
#   field, as `csrf_token` and in the `X-CSRF-Token` header (as in tests/web/test_security.py);
# - the route schedules with today's date (`date.today()`), so the drill is added due today;
# - the fake engine of tests/test_evaluate.py is found through `engine.path`, so no real
#   engine is used. The app is created without entering the client as a context manager,
#   so no startup job runs.

BASE_URL = "http://127.0.0.1:8765"
START = chess.STARTING_FEN
BEST_UCI = "e2e4"
JSON = {"Accept": "application/json"}


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {k: (v if v is not None else "") for k, v in attrs}))


def _csrf_token(html):
    parser = _Tags()
    parser.feed(html)
    parser.close()
    for _tag, attrs in parser.tags:
        name = attrs.get("name", "")
        if "csrf" in name.lower():
            token = attrs.get("value") or attrs.get("content")
            if token:
                return name, token
    raise AssertionError("no CSRF token found on the page")


def _setup(data_dir, tmp_path, fixtures_dir):
    """Alice's analysed game with one drill on the start position, best move e2e4; returns its id."""
    from chess_coach.drills import add_drill

    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, {})
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("profiles.current", "lichess:alice")
    settings.set("ui.language", "en")
    settings.set("engine.path", str(wrapper))
    settings.save()

    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username, created_at) VALUES ('lichess', 'alice', '2026-01-01')"
        ).lastrowid
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (?, 'train1', '2026-11-01T00:00:00Z', 'white', 'loss', '', '2026-12-01T00:00:00Z')",
            (profile_id,),
        ).lastrowid
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
            " quality) VALUES (?, 1, 'white', 'a3', 'a2a3', ?, 60.0, 30.0, 30.0, 'blunder')",
            (game_id, START),
        )
        conn.commit()
        drill_id = add_drill(conn, game_id, 1, "auto", BEST_UCI, date.today())
        conn.commit()
    finally:
        conn.close()
    return drill_id


def _drill_state(drill_id):
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT box, due_on, reviews, last_reviewed_on FROM drills WHERE id = ?", (drill_id,)
        ).fetchone()
    finally:
        conn.close()
    return tuple(row)


def test_answer_route(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M4 K3: a right answer is scheduled once; bad requests get 404, 400 and 403 and change nothing."""
    drill_id = _setup(data_dir, tmp_path, fixtures_dir)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    page = client.get("/")
    assert page.status_code == 200, page.status_code
    field, token = _csrf_token(page.text)
    best_san = chess.Board(START).san(chess.Move.from_uci(BEST_UCI))

    def post(target_id, move, hints, with_token=True):
        data = {"move": move, "hints": hints}
        headers = dict(JSON)
        if with_token:
            data[field] = token
            data["csrf_token"] = token
            headers["X-CSRF-Token"] = token
        return client.post(f"/train/{target_id}/answer", data=data, headers=headers, follow_redirects=False)

    before = _drill_state(drill_id)
    assert before[0] == 1 and before[2] == 0, before

    unknown = post(drill_id + 1000, best_san, "0")
    assert unknown.status_code == 404, unknown.status_code
    assert _drill_state(drill_id) == before

    unreadable = post(drill_id, "zz", "0")
    assert unreadable.status_code == 400, unreadable.status_code
    assert _drill_state(drill_id) == before

    too_many_hints = post(drill_id, best_san, "4")
    assert too_many_hints.status_code == 400, too_many_hints.status_code
    assert _drill_state(drill_id) == before

    no_token = post(drill_id, best_san, "0", with_token=False)
    assert no_token.status_code == 403, no_token.status_code
    assert _drill_state(drill_id) == before

    first = post(drill_id, best_san, "0")
    assert first.status_code == 200, first.status_code
    answer = first.json()
    assert answer["correct"] is True
    assert answer["scheduled"] is True
    assert answer["box"] == 2

    again = post(drill_id, best_san, "0")
    assert again.status_code == 200, again.status_code
    assert again.json()["scheduled"] is False


# ---------------------------------------------------------------- plan 043 M5: the /train page
#
# Markup assumptions kept in one place (plan 043 M5 fixes the route `/train`, the query parameter
# `?drill=<id>`, the `data-empty` values `none_due` and `no_drills`, and the answer route of M4;
# not the rest of the markup):
# - the three tiles are elements carrying `data-tile="due"`, `data-tile="new"` and
#   `data-tile="learned"`, each holding its count as its only number;
# - each row of today's queue is an element carrying `data-queue-item="<drill_id>"`, in queue order;
# - the "you played <move> here" line is the one element carrying `data-you-played`; its text holds
#   the played move's SAN;
# - a board holder is an element carrying both `data-board` and `data-fen` (the full FEN);
# - the right column is the one element carrying `data-train-state="<idle|wrong|right>"`, its value
#   the state shown, and `data-drill="<drill_id>"` naming the drill it is about;
# - inside the idle state: an element carrying `data-game-date="<YYYY-MM-DD>"` (the game's date as an
#   attribute, whatever the displayed format), an element carrying `data-opponent` (its text holds
#   the opponent's name) and an element carrying `data-win-before` (the mover's win% before the
#   move as its only number);
# - the hint block is the one element carrying `data-hints`; inside it an element carrying
#   `data-hints-used` ("N of 3 used", N and 3 its only numbers, in that order);
# - the SAN form is a <form> with method post whose `action` path is `/train/<drill_id>/answer`,
#   holding an <input name="move"> and a hidden input whose name contains "csrf" with a value;
# - candidate move buttons would be <button> elements whose text is a legal SAN of the position;
# - the "none due" empty state is an element carrying `data-empty="none_due"`, holding an element
#   carrying `data-next-due="<YYYY-MM-DD>"` with a visible text; the "no drills" one an element
#   carrying `data-empty="no_drills"`.
# Seeded data come from `tools/seed_ui_data.py` (plan 043 M3: alice has four drills, two due on the
# seed day with one never reviewed, one due later, one in the last box).

import re  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
from datetime import timedelta  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402

from chess_coach import winpct  # noqa: E402

SEED_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "seed_ui_data.py"
VOID_TAGS = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
AFTER_E4 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"

# The drill position is the start position, White to move, best move e2e4. After e2e4 the engine
# scores the side to move (Black) at +200; after g2g4 at +600, so g4 loses far more than 10 win%.
M5_BAD_UCI = "g2g4"
M5_SCORES = {
    "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq -": [
        {"cp": 100, "pv": ["e2e4", "e7e5"]},
        {"cp": 90, "pv": ["d2d4", "d7d5"]},
    ],
    "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq -": [{"cp": 200, "pv": ["e7e5", "g1f3"]}],
    "rnbqkbnr/pppppppp/8/8/6P1/8/PPPPPP1P/RNBQKBNR b KQkq -": [{"cp": 600, "pv": ["d7d5", "f1g2"]}],
}


class _Node:
    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children = []


class _TreeParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = _Node("#root", {}, None)
        self._current = self.root

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        node = _Node(tag, attrs, self._current)
        self._current.children.append(node)
        if tag not in VOID_TAGS:
            self._current = node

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


def _tree(html):
    parser = _TreeParser()
    parser.feed(html)
    parser.close()
    return parser.root


def _all(node):
    for child in node.children:
        if isinstance(child, _Node):
            yield child
            yield from _all(child)


def _txt(node):
    parts = []

    def collect(current):
        for child in current.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.tag not in ("script", "style"):
                collect(child)

    collect(node)
    return " ".join("".join(parts).split())


def _with(node, name, value=None):
    return [el for el in _all(node) if name in el.attrs and (value is None or el.attrs[name] == value)]


def _single(node, name, value=None):
    found = _with(node, name, value)
    assert len(found) == 1, (name, value, [el.attrs for el in found])
    return found[0]


def _nums(text):
    return [float(value.replace(",", ".")) for value in NUMBER_RE.findall(text)]


def _boards(node):
    return [el for el in _all(node) if "data-board" in el.attrs and "data-fen" in el.attrs]


def _answer_forms(node):
    """{drill_id: form} of the forms posting to the answer route."""
    forms = {}
    for el in _all(node):
        if el.tag != "form":
            continue
        parts = urlsplit(el.attrs.get("action", "")).path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "train" and parts[2] == "answer" and parts[1].isdigit():
            forms[int(parts[1])] = el
    return forms


def _page(client, url):
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    return _tree(response.text)


def _seed_ui(data_dir):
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
    settings.set("ui.language", "en")
    settings.save()


def _profile_with_game(conn, username, source_id, fen, uci):
    """A profile with one analysed game whose ply 1 is `uci` played from `fen`; returns (profile, game)."""
    profile_id = conn.execute(
        "INSERT INTO profiles (source, username, created_at) VALUES ('lichess', ?, '2026-01-01')", (username,)
    ).lastrowid
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, opponent_name, pgn,"
        " analyzed_at) VALUES (?, ?, '2026-11-01T00:00:00Z', ?, 'loss', 'zed', '', '2026-12-01T00:00:00Z')",
        (profile_id, source_id, "white" if fen.split()[1] == "w" else "black"),
    ).lastrowid
    board = chess.Board(fen)
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
        " quality) VALUES (?, 1, ?, ?, ?, ?, 60.0, 30.0, 30.0, 'blunder')",
        (game_id, "white" if board.turn else "black", board.san(chess.Move.from_uci(uci)), uci, fen),
    )
    conn.commit()
    return profile_id, game_id


def test_train_page_shows_queue(data_dir):
    """Plan 043 M5 K1: seeded tiles 2/1/1, the two due drills queued, the first one's move, board, idle
    panel, hint block and SAN form with a CSRF token, and no candidate move buttons."""
    _seed_ui(data_dir)
    today = date.today()

    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        due = conn.execute(
            "SELECT d.id, d.game_id, d.ply, d.fen FROM drills d JOIN games g ON g.id = d.game_id"
            " JOIN profiles p ON p.id = g.profile_id WHERE p.username = 'alice' AND d.due_on <= ?"
            " ORDER BY d.id", (today.isoformat(),)).fetchall()
        assert len(due) == 2, due
        # Make the order of the due queue certain: the second seeded due drill is a day overdue,
        # so it is the oldest due and the first one shown. Its move's eval gives a 50% win chance.
        first, second = due[1], due[0]
        conn.execute("UPDATE drills SET due_on = ? WHERE id = ?",
                     ((today - timedelta(days=1)).isoformat(), first[0]))
        conn.execute("UPDATE moves SET eval_before_cp = 0, eval_before_mate = NULL WHERE game_id = ? AND ply = ?",
                     (first[1], first[2]))
        conn.commit()
        san, = conn.execute("SELECT san FROM moves WHERE game_id = ? AND ply = ?", (first[1], first[2])).fetchone()
        played_at, opponent = conn.execute(
            "SELECT played_at, opponent_name FROM games WHERE id = ?", (first[1],)).fetchone()
    finally:
        conn.close()
    assert opponent, "the seeded game has no opponent name"
    first_id, first_fen = first[0], first[3]

    root = _page(TestClient(create_app(data_dir), base_url=BASE_URL), "/train")

    # The three tiles: due today 2, new 1, learned 1.
    for name, count in (("due", 2), ("new", 1), ("learned", 1)):
        assert _nums(_txt(_single(root, "data-tile", name))) == [count], (name, _txt(_single(root, "data-tile", name)))

    # Today's queue: the two due drills, the overdue one first.
    queue = [int(el.attrs["data-queue-item"]) for el in _with(root, "data-queue-item")]
    assert queue == [first_id, second[0]], queue

    # The first due drill: its "you played" move and a board holder with its FEN.
    assert san in _txt(_single(root, "data-you-played")), (san, _txt(_single(root, "data-you-played")))
    assert [board.attrs["data-fen"] for board in _boards(root)] == [first_fen], [b.attrs for b in _boards(root)]

    # The idle panel: the game's date, the opponent, the mover's win% before the move.
    state = _single(root, "data-train-state")
    assert state.attrs["data-train-state"] == "idle", state.attrs
    assert state.attrs.get("data-drill") == str(first_id), state.attrs
    assert _single(state, "data-game-date").attrs["data-game-date"] == played_at[:10]
    assert opponent in _txt(_single(state, "data-opponent")), _txt(_single(state, "data-opponent"))
    assert _nums(_txt(_single(state, "data-win-before"))) == [winpct.win_pct(cp=0)], \
        _txt(_single(state, "data-win-before"))

    # The hint block: 0 of 3 used.
    hints = _single(root, "data-hints")
    assert _nums(_txt(_single(hints, "data-hints-used"))) == [0, 3], _txt(hints)

    # The SAN form for this drill, with a move field and a CSRF token.
    forms = _answer_forms(root)
    assert list(forms) == [first_id], list(forms)
    form = forms[first_id]
    assert form.attrs.get("method", "").lower() == "post", form.attrs
    inputs = [el for el in _all(form) if el.tag == "input"]
    assert [el for el in inputs if el.attrs.get("name") == "move"], [el.attrs for el in inputs]
    assert [el for el in inputs if "csrf" in el.attrs.get("name", "").lower() and el.attrs.get("value")], \
        [el.attrs for el in inputs]

    # No candidate move buttons.
    board = chess.Board(first_fen)
    legal_sans = {board.san(move) for move in board.legal_moves}
    candidates = [_txt(el) for el in _all(root) if el.tag == "button" and _txt(el) in legal_sans]
    assert candidates == [], candidates


def test_train_page_empty_states(data_dir):
    """Plan 043 M5 K2: none due shows `none_due` with the next due date; no drills shows `no_drills`;
    `?drill=` naming another profile's drill shows the profile's first due drill."""
    from chess_coach.drills import add_drill

    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("profiles.current", "lichess:alice")
    settings.set("ui.language", "en")
    settings.save()
    today = date.today()
    next_due = today + timedelta(days=5)

    conn = db.connect()
    try:
        _, alice_game = _profile_with_game(conn, "alice", "alice1", START, "a2a3")
        alice_drill = add_drill(conn, alice_game, 1, "auto", BEST_UCI, today)
        conn.execute("UPDATE drills SET due_on = ? WHERE id = ?", (next_due.isoformat(), alice_drill))
        conn.commit()
    finally:
        conn.close()
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    # Drills, none due: the none_due state with the next due date.
    root = _page(client, "/train")
    empty = _single(root, "data-empty")
    assert empty.attrs["data-empty"] == "none_due", empty.attrs
    when = _single(empty, "data-next-due")
    assert when.attrs["data-next-due"] == next_due.isoformat(), when.attrs
    assert _txt(when), "the next due date has no text"

    # No drill at all: the no_drills state.
    conn = db.connect()
    try:
        conn.execute("DELETE FROM drills")
        conn.commit()
    finally:
        conn.close()
    root = _page(client, "/train")
    empty = _single(root, "data-empty")
    assert empty.attrs["data-empty"] == "no_drills", empty.attrs

    # Another profile's drill named in ?drill=: alice's first due drill instead.
    conn = db.connect()
    try:
        alice_drill = add_drill(conn, alice_game, 1, "auto", BEST_UCI, today)
        _, bob_game = _profile_with_game(conn, "bob", "bob1", AFTER_E4, "a7a6")
        bob_drill = add_drill(conn, bob_game, 1, "auto", "e7e5", today)
        conn.commit()
        alice_fen, = conn.execute("SELECT fen FROM drills WHERE id = ?", (alice_drill,)).fetchone()
        bob_fen, = conn.execute("SELECT fen FROM drills WHERE id = ?", (bob_drill,)).fetchone()
    finally:
        conn.close()
    assert alice_fen != bob_fen

    root = _page(client, f"/train?drill={bob_drill}")
    assert not _with(root, "data-empty"), [el.attrs for el in _with(root, "data-empty")]
    assert [board.attrs["data-fen"] for board in _boards(root)] == [alice_fen], [b.attrs for b in _boards(root)]
    assert list(_answer_forms(root)) == [alice_drill], list(_answer_forms(root))
    assert _single(root, "data-train-state").attrs.get("data-drill") == str(alice_drill)


def test_answer_without_js(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M5 K3: posting the SAN form without JSON renders /train in the wrong or right state for
    that drill; the wrong render has a board holder with the FEN after the played move."""
    drill_id = _setup(data_dir, tmp_path, fixtures_dir)
    _install_fake_engine(tmp_path, fixtures_dir, M5_SCORES)  # the same wrapper, now with scores
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    root = _page(client, "/train")
    form = _answer_forms(root)[drill_id]
    token_inputs = [el for el in _all(form) if el.tag == "input" and "csrf" in el.attrs.get("name", "").lower()]
    assert token_inputs and token_inputs[0].attrs.get("value"), [el.attrs for el in _all(form)]
    field, token = token_inputs[0].attrs["name"], token_inputs[0].attrs["value"]

    def post(san):
        data = {"move": san, "hints": "0", field: token, "csrf_token": token}
        headers = {"Accept": "text/html", "X-CSRF-Token": token}
        response = client.post(f"/train/{drill_id}/answer", data=data, headers=headers, follow_redirects=False)
        assert response.status_code == 200, response.status_code
        assert "text/html" in response.headers.get("content-type", ""), response.headers.get("content-type")
        return _tree(response.text)

    start = chess.Board(START)
    bad_san = start.san(chess.Move.from_uci(M5_BAD_UCI))
    after_bad = chess.Board(START)
    after_bad.push_uci(M5_BAD_UCI)

    wrong = post(bad_san)
    state = _single(wrong, "data-train-state")
    assert state.attrs["data-train-state"] == "wrong", state.attrs
    assert state.attrs.get("data-drill") == str(drill_id), state.attrs
    assert after_bad.fen() in [board.attrs["data-fen"] for board in _boards(wrong)], \
        [b.attrs for b in _boards(wrong)]

    right = post(start.san(chess.Move.from_uci(BEST_UCI)))
    state = _single(right, "data-train-state")
    assert state.attrs["data-train-state"] == "right", state.attrs
    assert state.attrs.get("data-drill") == str(drill_id), state.attrs


def test_queue_from_settings(data_dir):
    """Plan 043 M5 K4: the queue rows' intervals and the spaced-repetition line come from
    `training.boxes`, and `training.queue_size` limits the queue."""
    _seed_ui(data_dir)
    settings = Settings.load()
    settings.set("training.boxes", [2, 4, 8, 16])
    settings.save()
    conn = sqlite3.connect(data_dir / "coach.sqlite3")
    try:
        box_one = conn.execute(
            "SELECT id FROM drills WHERE box = 1 AND due_on <= ? ORDER BY id", (date.today().isoformat(),)).fetchall()
    finally:
        conn.close()
    assert box_one, "the seed has no due drill in box 1"

    root = _page(TestClient(create_app(data_dir), base_url=BASE_URL), "/train")
    row = _single(root, "data-queue-item", str(box_one[0][0]))
    assert _nums(_txt(_single(row, "data-interval"))) == [2], _txt(row)
    line = _single(root, "data-boxes-line")
    assert _nums(_txt(line))[:4] == [2, 4, 8, 16], _txt(line)

    settings = Settings.load()
    settings.set("training.queue_size", 1)
    settings.save()
    root = _page(TestClient(create_app(data_dir), base_url=BASE_URL), "/train")
    assert len(_with(root, "data-queue-item")) == 1


# ---------------------------------------------------------------- plan 087 M8-M10: the idea of the move
#
# API assumptions kept in one place (plan 087 M8/M9 fix the route and the JSON names):
# - `POST /train/<id>/idea` answers JSON `{"status", "text"}`: `no_key` or `budget` with no call, `ok` with
#   the text; the answer JSON adds `idea_url`, `continuation` (None without a stored line of two moves or
#   more, else a dict whose `san` lists the moves) and `game_explanation` (the game's stored text or None);
# - the drill's stored line is a `positions` row with `line_multipv >= 2`, its first line from the best move;
# - every `ClaudeClient` gets a fake SDK by wrapping `__init__`, as in tests/test_ai_job.py.

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from chess_coach.ai.client import ClaudeClient, Usage  # noqa: E402

import test_ai_job  # noqa: E402

IDEA_FEN = test_ai_job._middle(30)
IDEA_PLY = test_ai_job._BADGED_PLY
IDEA_BEST = "d2d4"
IDEA_LINE = ["d2d4", "d7d5", "b1c3"]  # d4 d5 Nc3
IDEA_TEXT = "d4 takes the centre. Black answers d5, and Nc3 then brings a knight out."


class _IdeaSdk:
    """Answers an explanation request (schema with a category) with test_ai_job's text and an idea request
    with IDEA_TEXT; records every call."""

    def __init__(self):
        self.calls = []
        self.messages = SimpleNamespace(stream=self._stream, create=self._create)

    def _respond(self, kwargs):
        self.calls.append(kwargs)
        properties = kwargs["output_config"]["format"]["schema"]["properties"]
        if "category" in properties:
            return test_ai_job._answer(properties["category"]["enum"][0])
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=json.dumps({"explanation": IDEA_TEXT}))],
            usage=SimpleNamespace(input_tokens=800, output_tokens=300, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0),
        )

    def _stream(self, **kwargs):
        return test_ai_job._FakeStream(self._respond(kwargs))

    def _create(self, **kwargs):
        return self._respond(kwargs)


@pytest.fixture
def idea_sdk(monkeypatch):
    holder = SimpleNamespace(sdk=_IdeaSdk())
    real_init = ClaudeClient.__init__

    def init(self, settings, *args, **kwargs):
        real_init(self, settings, sdk=holder.sdk)

    monkeypatch.setattr(ClaudeClient, "__init__", init)
    return holder


def _idea_setup(data_dir, api_key="sk-test", explained=True, with_line=True):
    """Alice's analysed game with the blunder at ply 41 and its drill (best d4); returns the drill id.
    With `explained` the game's explanation is written by the explain job first."""
    from chess_coach.drills import add_drill

    data_dir.mkdir(parents=True, exist_ok=True)
    test_ai_job._settings(api_key=api_key)
    settings = Settings.load()
    settings.set("profiles.current", "lichess:alice")
    settings.save()
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username, created_at) VALUES ('lichess', 'alice', '2026-01-01')"
        ).lastrowid
        game_id = test_ai_job._insert_game(conn, profile_id, "idea0001", "2026-11-01T10:00:00Z", IDEA_FEN)
        if with_line:
            conn.execute(
                "INSERT INTO positions (fen_key, engine_key, depth, score_cp, score_mate, best_move_uci, pv_uci,"
                " line_scores_json, line_multipv) VALUES (?, 'drill-engine', 14, 40, NULL, ?, ?, ?, 2)",
                (" ".join(IDEA_FEN.split()[:4]), IDEA_BEST, json.dumps([IDEA_LINE, ["c2c4", "e7e5"]]),
                 json.dumps([[40, None], [10, None]])),
            )
        conn.commit()
        drill_id = add_drill(conn, game_id, IDEA_PLY, "auto", IDEA_BEST, date.today())
        conn.commit()
    finally:
        conn.close()
    if explained and api_key:
        test_ai_job._run_explain()
    return drill_id


def _idea_post(client, url, data=None, with_token=True):
    page = client.get("/")
    field, token = _csrf_token(page.text)
    data = dict(data or {})
    headers = dict(JSON)
    if with_token:
        data[field] = token
        data["csrf_token"] = token
        headers["X-CSRF-Token"] = token
    return client.post(url, data=data, headers=headers, follow_redirects=False)


def _usage_count():
    conn = db.connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]
    finally:
        conn.close()


def test_answer_json_has_idea_continuation_and_game_explanation(data_dir, idea_sdk):
    """AC-13, AC-16, AC-17: the answer gives the idea route, the drill's stored line to step and the game's
    stored explanation; giving them makes no Claude call."""
    drill_id = _idea_setup(data_dir)
    calls = len(idea_sdk.sdk.calls)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    response = _idea_post(client, f"/train/{drill_id}/answer", {"move": "d4", "hints": "0"})

    assert response.status_code == 200, response.status_code
    answer = response.json()
    assert answer["correct"] is True
    assert answer["idea_url"] == f"/train/{drill_id}/idea"
    assert answer["continuation"]["san"] == ["d4", "d5", "Nc3"]
    assert answer["game_explanation"] == test_ai_job.TEXT
    assert len(idea_sdk.sdk.calls) == calls


def test_answer_json_without_line_or_explanation(data_dir, idea_sdk):
    """AC-16, AC-17: without the game's explanation there is none, without a stored line no continuation;
    a wrong answer gets the idea route too."""
    drill_id = _idea_setup(data_dir, explained=False, with_line=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    answer = _idea_post(client, f"/train/{drill_id}/answer", {"move": "a3", "hints": "0"}).json()

    assert answer["correct"] is False
    assert answer["idea_url"] == f"/train/{drill_id}/idea"
    assert answer["game_explanation"] is None
    assert answer["continuation"] is None
    assert idea_sdk.sdk.calls == []


def _explain_job_states():
    conn = db.connect()
    try:
        return [row[0] for row in conn.execute("SELECT state FROM jobs WHERE kind = 'explain' ORDER BY id")]
    finally:
        conn.close()


def test_idea_route_writes_once_and_reuses(data_dir, idea_sdk):
    """Plan 093 AC-10, AC-13 (rewrites plan 087's test, as the plan's Risks say): the route never calls Claude;
    an idea not stored yet answers `pending` and queues one AI job, the job writes it once, then the route
    shows it with no call."""
    drill_id = _idea_setup(data_dir, explained=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    jobs_before = _explain_job_states()

    first = _idea_post(client, f"/train/{drill_id}/idea")
    assert first.status_code == 200, first.status_code
    assert first.json() == {"status": "pending", "text": None}
    assert idea_sdk.sdk.calls == []
    assert _usage_count() == 0
    queued = _explain_job_states()
    assert queued == jobs_before + ["queued"], queued

    # A second ask while it waits reuses the queued job.
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "pending", "text": None}
    assert _explain_job_states() == queued

    from chess_coach import jobs

    job_id = jobs.queued_ids("explain")[-1]
    jobs.run_job(job_id)
    idea_calls = [call for call in idea_sdk.sdk.calls
                  if "category" not in call["output_config"]["format"]["schema"]["properties"]]
    assert len(idea_calls) == 1
    calls, usage_rows = len(idea_sdk.sdk.calls), _usage_count()

    for _ in range(2):
        again = _idea_post(client, f"/train/{drill_id}/idea")
        assert again.json() == {"status": "ok", "text": IDEA_TEXT}
    assert len(idea_sdk.sdk.calls) == calls
    assert _usage_count() == usage_rows


def test_ideas_written_ahead_by_the_ai_pass(data_dir, idea_sdk):
    """Plan 093 AC-06: after an AI pass the drill with a line of 2 moves or more has its idea, so a right
    answer and the idea route make no call; a drill without such a line gets none."""
    drill_id = _idea_setup(data_dir, explained=True)
    idea_calls = [call for call in idea_sdk.sdk.calls
                  if "category" not in call["output_config"]["format"]["schema"]["properties"]]
    assert len(idea_calls) == 1
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM drill_ideas WHERE drill_id = ?", (drill_id,)).fetchone()[0] == 1
    finally:
        conn.close()
    calls = len(idea_sdk.sdk.calls)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    answer = _idea_post(client, f"/train/{drill_id}/answer", {"move": "d4", "hints": "0"}).json()
    assert answer["correct"] is True
    idea = _idea_post(client, f"/train/{drill_id}/idea")
    assert idea.json() == {"status": "ok", "text": IDEA_TEXT}
    assert len(idea_sdk.sdk.calls) == calls


def test_idea_not_written_without_line(data_dir, idea_sdk):
    """Plan 093 AC-06: a drill whose line has no reply gets no idea call; the route says `no_line`."""
    drill_id = _idea_setup(data_dir, explained=True, with_line=False)
    idea_calls = [call for call in idea_sdk.sdk.calls
                  if "category" not in call["output_config"]["format"]["schema"]["properties"]]
    assert idea_calls == []
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "no_line", "text": None}
    assert len([call for call in idea_sdk.sdk.calls
                if "category" not in call["output_config"]["format"]["schema"]["properties"]]) == 0


def test_idea_pending_reuses_running_job(data_dir, idea_sdk):
    """Plan 093 AC-13: `pending` while an AI job runs adds no queued one; the running job takes it in."""
    from chess_coach import jobs

    drill_id = _idea_setup(data_dir, explained=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    conn = db.connect()
    try:
        conn.execute("DELETE FROM jobs WHERE kind = 'explain'")
        conn.execute("INSERT INTO jobs (kind, params_json, state) VALUES ('explain', '{}', 'running')")
        conn.commit()
    finally:
        conn.close()

    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "pending", "text": None}
    assert _explain_job_states() == ["running"]
    assert jobs.queued_ids("explain") == []
    assert idea_sdk.sdk.calls == []


def test_idea_route_no_key_and_budget_no_call(data_dir, idea_sdk):
    """AC-18: no key, or Stop with the budget reached, answers a status with no Claude call."""
    from datetime import datetime

    from chess_coach.ai import spend

    drill_id = _idea_setup(data_dir, api_key="", explained=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "no_key", "text": None}

    settings = Settings.load()
    settings.set("ai.api_key", "sk-test")
    settings.set("ai.budget_action", "stop")
    settings.set("ai.monthly_budget_usd", 1.0)
    settings.save()
    conn = db.connect()
    try:
        usage = Usage(input_tokens=1, output_tokens=1, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, 1.5, test_ai_job.MODEL, 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "budget", "text": None}
    assert idea_sdk.sdk.calls == []


def test_idea_route_kept_text_without_key_or_over_budget(data_dir, idea_sdk):
    """AC-15: a drill whose idea is already kept shows that text again with no Claude call, also after the
    key is removed and with Stop and the budget reached."""
    from datetime import datetime

    from chess_coach.ai import spend

    # Plan 093 D-17: the idea is written ahead by the AI job (the route no longer writes it).
    drill_id = _idea_setup(data_dir, explained=True)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "ok", "text": IDEA_TEXT}
    calls = len(idea_sdk.sdk.calls)
    usage_rows = _usage_count()

    settings = Settings.load()
    settings.set("ai.api_key", "")
    settings.save()
    without_key = _idea_post(client, f"/train/{drill_id}/idea")
    assert without_key.status_code == 200, without_key.status_code
    assert without_key.json() == {"status": "ok", "text": IDEA_TEXT}

    settings = Settings.load()
    settings.set("ai.api_key", "sk-test")
    settings.set("ai.budget_action", "stop")
    settings.set("ai.monthly_budget_usd", 1.0)
    settings.save()
    conn = db.connect()
    try:
        usage = Usage(input_tokens=1, output_tokens=1, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, 1.5, test_ai_job.MODEL, 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()
    over_budget = _idea_post(client, f"/train/{drill_id}/idea")
    assert over_budget.status_code == 200, over_budget.status_code
    assert over_budget.json() == {"status": "ok", "text": IDEA_TEXT}

    assert len(idea_sdk.sdk.calls) == calls
    assert _usage_count() == usage_rows + 1  # only the spend row written above


def test_idea_route_refuses(data_dir, idea_sdk):
    """Plan 087 (TEST-PLAN b, new POST route): no CSRF token is refused; another drill id is not found."""
    drill_id = _idea_setup(data_dir, explained=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    assert _idea_post(client, f"/train/{drill_id}/idea", with_token=False).status_code == 403
    assert _idea_post(client, f"/train/{drill_id + 1000}/idea").status_code == 404
    assert idea_sdk.sdk.calls == []


class _FailingIdeaSdk(_IdeaSdk):
    """As _IdeaSdk, but every idea request (schema without a category) fails with a bad request."""

    def _respond(self, kwargs):
        properties = kwargs["output_config"]["format"]["schema"]["properties"]
        if "category" not in properties:
            self.calls.append(kwargs)
            raise test_ai_job.anthropic.BadRequestError(
                "bad request", response=test_ai_job.httpx.Response(400, request=test_ai_job._request()), body=None)
        return super()._respond(kwargs)


def _idea_calls(sdk):
    return [call for call in sdk.calls if "category" not in call["output_config"]["format"]["schema"]["properties"]]


def test_failed_idea_not_asked_again_on_visits(data_dir, idea_sdk):
    """Plan 093 AC-16: a drill whose idea call failed in the AI pass is not asked again on each visit or click,
    and the idea route does not answer `pending` (the "being prepared" note) for it."""
    from chess_coach import jobs

    idea_sdk.sdk = _FailingIdeaSdk()
    drill_id = _idea_setup(data_dir, explained=True)
    assert len(_idea_calls(idea_sdk.sdk)) == 1
    calls, usage_rows, job_states = len(idea_sdk.sdk.calls), _usage_count(), _explain_job_states()
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    for _ in range(3):
        assert client.get(f"/train?drill={drill_id}").status_code == 200
        answer = _idea_post(client, f"/train/{drill_id}/answer", {"move": "d4", "hints": "0"}).json()
        assert answer["correct"] is True
        idea = _idea_post(client, f"/train/{drill_id}/idea")
        assert idea.status_code == 200, idea.status_code
        assert idea.json() == {"status": "failed", "text": None}

    # No call, no spend and no new AI pass from these visits; a restart of the app queues none for it either.
    assert len(idea_sdk.sdk.calls) == calls
    assert _usage_count() == usage_rows
    assert _explain_job_states() == job_states
    assert jobs.queue_explain_on_start() is None
    assert _explain_job_states() == job_states


def test_failed_idea_kept_across_later_jobs_until_model_changes(data_dir, idea_sdk):
    """Plan 093 AC-16 (QA round 4): a later AI pass, with a new mistake to explain, does not ask again for an
    idea whose call failed, and the route still answers `failed`; after a model change the next pass asks."""
    from chess_coach import jobs
    from chess_coach.ai import models as ai_models

    idea_sdk.sdk = _FailingIdeaSdk()
    drill_id = _idea_setup(data_dir, explained=True)
    assert len(_idea_calls(idea_sdk.sdk)) == 1
    client = TestClient(create_app(data_dir), base_url=BASE_URL)

    conn = db.connect()
    try:
        profile_id = conn.execute("SELECT id FROM profiles ORDER BY id LIMIT 1").fetchone()[0]
        test_ai_job._insert_game(conn, profile_id, "idea0002", "2026-11-02T10:00:00Z", test_ai_job._middle(24))
        conn.commit()
    finally:
        conn.close()
    calls = len(idea_sdk.sdk.calls)
    job_id = jobs.queue_explain()
    jobs.run_job(job_id)
    assert _explain_job_states()[-1] == "done"
    assert len(idea_sdk.sdk.calls) == calls + 1  # the new mistake's explanation only
    assert len(_idea_calls(idea_sdk.sdk)) == 1
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "failed", "text": None}

    settings = Settings.load()
    settings.set("ai.model", next(m for m in ai_models.ids() if m != test_ai_job.MODEL))
    settings.save()
    jobs.run_job(jobs.queue_explain())
    assert len(_idea_calls(idea_sdk.sdk)) == 2


def test_poll_finds_idea_stored_as_the_pass_ends(data_dir, idea_sdk, monkeypatch):
    """Plan 093 AC-15 (QA round 4): when the AI pass stores the idea and ends between the route's first look and
    its check for a running pass, a poll answers the stored idea, not `failed`."""
    from chess_coach import jobs

    drill_id = _idea_setup(data_dir, explained=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "pending", "text": None}
    job_id = jobs.queued_ids("explain")[-1]
    real_active = jobs.active
    ran = []

    def active_after_the_pass(kind):
        if kind == "explain" and not ran:
            ran.append(True)
            jobs.run_job(job_id)
        return real_active(kind)

    monkeypatch.setattr(jobs, "active", active_after_the_pass)
    again = _idea_post(client, f"/train/{drill_id}/idea", {"poll": "1"})
    assert ran
    assert again.json() == {"status": "ok", "text": IDEA_TEXT}


class _AuthFailingSdk(_IdeaSdk):
    """As _IdeaSdk, but every request fails with an authentication error (a revoked key)."""

    def _respond(self, kwargs):
        self.calls.append(kwargs)
        raise test_ai_job.anthropic.AuthenticationError(
            "invalid x-api-key", response=test_ai_job.httpx.Response(401, request=test_ai_job._request()), body=None)


def test_pending_idea_not_shown_forever_after_pass_ends(data_dir, idea_sdk):
    """Plan 093 AC-16: when the AI pass ends without writing a drill's idea (here a key error fails it), the
    page's next ask of the idea route no longer answers `pending`, and that ask queues no new pass."""
    from chess_coach import jobs

    drill_id = _idea_setup(data_dir, explained=False)
    client = TestClient(create_app(data_dir), base_url=BASE_URL)
    assert _idea_post(client, f"/train/{drill_id}/idea").json() == {"status": "pending", "text": None}
    assert _explain_job_states() == ["queued"]

    idea_sdk.sdk = _AuthFailingSdk()
    try:
        jobs.run_job(jobs.queued_ids("explain")[-1])
    except Exception:  # noqa: BLE001 - the failed job is checked through its stored row
        pass
    assert _explain_job_states() == ["failed"]

    again = _idea_post(client, f"/train/{drill_id}/idea", {"poll": "1"})
    assert again.status_code == 200, again.status_code
    assert again.json() == {"status": "failed", "text": None}
    assert _explain_job_states() == ["failed"]


IDEA_NOTE_KEYS = ("train.idea.writing", "train.idea.no_key", "train.idea.budget", "train.idea.failed",
                  "train.idea.pending")
# The title word of the idea section ("The idea of the move" / "Idea ruchu") and its Polish case forms.
IDEA_WORD = {"en": re.compile(r"\bideas?\b", re.IGNORECASE),
             "pl": re.compile(r"\bide(a|i|\u0119|\u0105|e|om|ami|ach)\b", re.IGNORECASE)}
OTHER_WORD = {"en": re.compile(r"explanation", re.IGNORECASE), "pl": re.compile(r"wyja\u015bn", re.IGNORECASE)}


def test_idea_notes_use_the_title_word():
    """Plan 093 AC-17: every note of the Training idea area names the text with the word of the section title,
    in English and Polish, and none calls it an explanation."""
    from chess_coach import i18n

    for language in ("en", "pl"):
        texts = i18n.catalogue(language)
        assert IDEA_WORD[language].search(texts["train.idea.title"]), (language, texts["train.idea.title"])
        for key in IDEA_NOTE_KEYS:
            assert IDEA_WORD[language].search(texts[key]), (language, key, texts[key])
            assert not OTHER_WORD[language].search(texts[key]), (language, key, texts[key])
