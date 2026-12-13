"""Plan 065 M2, M4 (AC-03, AC-04, AC-06, AC-08, AC-09, AC-13, AC-14): board marks on the game page."""

import json
from html.parser import HTMLParser
from pathlib import Path

import chess
import pytest
from fastapi.testclient import TestClient

import chess_coach
from chess_coach import annotations, db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# Assumptions kept in one place (the plan fixes the route `POST /games/{id}/annotations/{ply}`, its JSON body
# `{"marks": [...]}`, its answers, the `#game-data` and `#game-words` JSON, the button `data-clear-marks` and the
# keys dialog's `x` row; not the rest of the markup):
# - the game is inserted by hand, as tests/web/test_game_notes.py does: 1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5, analysed
#   or not;
# - the CSRF token is the content of `<meta name="csrf-token">`, sent in `X-CSRF-Token`;
# - the shown position is `?ply=<n>`, and without it the final position (plan 017);
# - the keys dialog is a <dl> of <dt><kbd>key</kbd></dt><dd>what it does</dd>;
# - text is matched against the catalogues, never against hard-coded wording.
# The app is created without entering the client as a context manager, so no startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
MOVES = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "f8c5"]
LOCALES = Path(chess_coach.__file__).parent / "locales"
ARROW = {"kind": "arrow", "orig": "g1", "dest": "f3", "colour": "primary"}
CIRCLE = {"kind": "circle", "orig": "e5", "dest": "e5", "colour": "alert"}


# ------------------------------------------------------------------ helpers


def _catalogue(language):
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def _setup(data_dir, analysed=True, language="en"):
    """One game of the current profile; returns (game id, unknown id)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    try:
        conn.execute("INSERT OR IGNORE INTO profiles (source, username) VALUES ('lichess', 'alice')")
        profile_id = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, color, result, pgn, analyzed_at, analysis_engine_key)"
            " VALUES (?, 'g-marks', 'white', 'loss', '', ?, ?)",
            (profile_id, "2026-12-01T10:00:00Z" if analysed else None, "Stockfish 17|d18" if analysed else None),
        ).lastrowid
        board = chess.Board()
        for ply, uci in enumerate(MOVES, start=1):
            move = chess.Move.from_uci(uci)
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (game_id, ply, "white" if board.turn else "black", board.san(move), uci, board.fen(),
                 50.0 if analysed else None, 50.0 if analysed else None, 0.0 if analysed else None),
            )
            board.push(move)
        conn.commit()
        unknown_id = game_id + 1000
    finally:
        conn.close()

    settings = Settings.load()
    settings.set("profiles.current", "lichess:alice")
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("ui.language", language)
    settings.save()
    return game_id, unknown_id


def _client(data_dir):
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _store(game_id, ply, marks):
    conn = db.connect()
    try:
        annotations.save_marks(conn, game_id, ply, marks, Settings.load())
    finally:
        conn.close()


def _stored(game_id):
    conn = db.connect()
    try:
        return annotations.marks_of(conn, game_id)
    finally:
        conn.close()


class _Page(HTMLParser):
    """Start tags with attributes, the text of `<script>` elements by id, and `<kbd>`/`<dd>` texts in order."""

    def __init__(self):
        super().__init__()
        self.tags = []
        self.scripts = {}
        self.keys = []
        self._script = None
        self._capture = None

    def handle_starttag(self, tag, attrs):
        attributes = {k: (v if v is not None else "") for k, v in attrs}
        self.tags.append((tag, attributes))
        if tag == "script" and attributes.get("id"):
            self._script = attributes["id"]
            self.scripts[self._script] = ""
        if tag in ("kbd", "dd"):
            self._capture = tag
            self.keys.append([tag, ""])

    def handle_endtag(self, tag):
        if tag == "script":
            self._script = None
        if tag == self._capture:
            self._capture = None

    def handle_data(self, data):
        if self._script:
            self.scripts[self._script] += data
        if self._capture:
            self.keys[-1][1] += data


def _parse(html):
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _token(client, game_id):
    page = client.get(f"/games/{game_id}")
    assert page.status_code == 200, page.status_code
    for tag, attrs in _parse(page.text).tags:
        if tag == "meta" and attrs.get("name") == "csrf-token" and attrs.get("content"):
            return attrs["content"]
    raise AssertionError("no <meta name=csrf-token> on the game page")


def _clear_buttons(page):
    return [attrs for tag, attrs in page.tags if "data-clear-marks" in attrs]


def _key_rows(page):
    """{key: what it does} of the keys dialog, whitespace-normalised."""
    rows, key = {}, None
    for tag, text in page.keys:
        if tag == "kbd":
            key = " ".join(text.split())
        elif key is not None:
            rows[key] = " ".join(text.split())
            key = None
    return rows


# -------------------------------------------------------------------- tests


@pytest.mark.parametrize("analysed", [True, False])
def test_page_carries_marks(data_dir, analysed):
    game_id, _unknown = _setup(data_dir, analysed=analysed)
    _store(game_id, 0, [CIRCLE])
    _store(game_id, 3, [CIRCLE, ARROW])
    client = _client(data_dir)

    page = client.get(f"/games/{game_id}?ply=3")

    assert page.status_code == 200, page.status_code
    # AC-06: never kept for Back/Forward.
    assert "no-store" in page.headers.get("cache-control", ""), page.headers
    # AC-03: string keys holding the ply numbers, only the plies with marks, each list in stored order.
    data = json.loads(_parse(page.text).scripts["game-data"])
    assert data["annotations"] == {"0": [CIRCLE], "3": [ARROW, CIRCLE]}


def test_page_without_marks(data_dir):
    game_id, _unknown = _setup(data_dir)
    page = _client(data_dir).get(f"/games/{game_id}")

    assert page.status_code == 200
    assert json.loads(_parse(page.text).scripts["game-data"])["annotations"] == {}


def test_post_marks(data_dir):
    game_id, unknown_id = _setup(data_dir)
    client = _client(data_dir)
    headers = {"X-CSRF-Token": _token(client, game_id)}

    saved = client.post(f"/games/{game_id}/annotations/3", json={"marks": [CIRCLE, ARROW]}, headers=headers)

    assert saved.status_code == 200, saved.text
    assert saved.json() == {"marks": [ARROW, CIRCLE]}
    assert _stored(game_id) == {3: [ARROW, CIRCLE]}

    # An empty list removes the position's marks.
    cleared = client.post(f"/games/{game_id}/annotations/3", json={"marks": []}, headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"marks": []}
    assert _stored(game_id) == {}

    # An unknown game: 404, nothing stored.
    missing = client.post(f"/games/{unknown_id}/annotations/3", json={"marks": [CIRCLE]}, headers=headers)
    assert missing.status_code == 404, missing.status_code
    assert _stored(unknown_id) == {}


@pytest.mark.parametrize("case, ply, body", [
    ("not JSON", 3, b"marks=e2e4"),
    ("JSON without marks", 3, json.dumps({"arrows": [ARROW]}).encode()),
    ("marks not a list", 3, json.dumps({"marks": "e2e4"}).encode()),
    ("JSON list", 3, json.dumps([ARROW]).encode()),
    ("arrow on one square", 3, json.dumps({"marks": [{**ARROW, "dest": "g1"}]}).encode()),
    ("unknown colour", 3, json.dumps({"marks": [{**CIRCLE, "colour": "pink"}]}).encode()),
    ("ply past the last", len(MOVES) + 1, json.dumps({"marks": [CIRCLE]}).encode()),
    ("too many", 3, json.dumps({"marks": [ARROW, CIRCLE, {**CIRCLE, "orig": "d4", "dest": "d4"}]}).encode()),
])
@pytest.mark.parametrize("language", ["en", "pl"])
def test_post_refused(data_dir, case, ply, body, language):
    game_id, _unknown = _setup(data_dir, language=language)
    settings = Settings.load()
    settings.set("notes.max_marks", 2)
    settings.save()
    _store(game_id, 3, [CIRCLE])
    client = _client(data_dir)
    headers = {"X-CSRF-Token": _token(client, game_id), "Content-Type": "application/json"}

    refused = client.post(f"/games/{game_id}/annotations/{ply}", content=body, headers=headers)

    assert refused.status_code == 400, (case, refused.status_code)
    # The message is one of the catalogue's mark errors, in the interface language.
    errors = {value.replace("{limit}", "2") for key, value in _catalogue(language).items()
              if key.startswith("game.marks.error.")}
    assert refused.json()["error"] in errors, (case, refused.json())
    assert _stored(game_id) == {3: [CIRCLE]}, case


def test_post_needs_csrf(data_dir):
    game_id, _unknown = _setup(data_dir)
    client = _client(data_dir)

    refused = client.post(f"/games/{game_id}/annotations/3", json={"marks": [CIRCLE]})

    assert refused.status_code == 403, refused.status_code
    assert _stored(game_id) == {}


@pytest.mark.parametrize("analysed", [True, False])
def test_clear_button_and_key_row(data_dir, analysed):
    game_id, _unknown = _setup(data_dir, analysed=analysed)
    _store(game_id, 3, [ARROW])
    client = _client(data_dir)
    words = _catalogue("en")

    # The shown position has marks: the button is enabled.
    marked = _parse(client.get(f"/games/{game_id}?ply=3").text)
    buttons = _clear_buttons(marked)
    assert len(buttons) == 1, buttons
    assert buttons[0].get("aria-disabled") != "true", buttons

    # The shown position has none (another ply, the final position by default): disabled when the page opens.
    for url in (f"/games/{game_id}?ply=2", f"/games/{game_id}", f"/games/{game_id}?ply=0"):
        page = _parse(client.get(url).text)
        assert [attrs.get("aria-disabled") for attrs in _clear_buttons(page)] == ["true"], url

    # The keys dialog has an `x` row with its text.
    assert _key_rows(marked).get("x") == " ".join(words["game.keys.clear"].split()), _key_rows(marked)


def test_polish_texts(data_dir):
    game_id, _unknown = _setup(data_dir, language="pl")
    _store(game_id, 3, [ARROW])
    client = _client(data_dir)
    polish = _catalogue("pl")

    page = _parse(client.get(f"/games/{game_id}?ply=3").text)

    button = _clear_buttons(page)[0]
    assert button.get("aria-label") == polish["game.clear_marks"]
    assert _key_rows(page).get("x") == " ".join(polish["game.keys.clear"].split())
    spoken = json.loads(page.scripts["game-words"])
    assert spoken["marks_cleared"] == polish["game.say.marks_cleared"]
    assert spoken["marks_failed"] == polish["game.say.marks_failed"]

    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert polish["settings.notes.max_marks"] in settings_page.text


def test_post_older_save_skipped(data_dir):
    # AC-06, AC-18: the stored list ends as the last list drawn, even when an earlier save of the same position
    # from the same page arrives after a later one (the page names itself in `page` and numbers its saves with a
    # rising `seq`).
    game_id, _unknown = _setup(data_dir)
    client = _client(data_dir)
    headers = {"X-CSRF-Token": _token(client, game_id)}
    page = "page-a"

    later = client.post(f"/games/{game_id}/annotations/3", json={"marks": [ARROW], "seq": 5, "page": page},
                        headers=headers)
    assert later.status_code == 200, later.text
    assert later.json() == {"marks": [ARROW]}

    # An older save of the same position and page arrives late: skipped, the answer is the stored list.
    older = client.post(f"/games/{game_id}/annotations/3", json={"marks": [CIRCLE], "seq": 4, "page": page},
                        headers=headers)
    assert older.status_code == 200, older.text
    assert older.json() == {"marks": [ARROW]}
    assert _stored(game_id) == {3: [ARROW]}

    # Another position keeps its own numbering.
    other = client.post(f"/games/{game_id}/annotations/2", json={"marks": [CIRCLE], "seq": 1, "page": page},
                        headers=headers)
    assert other.status_code == 200, other.text
    assert _stored(game_id) == {2: [CIRCLE], 3: [ARROW]}

    # A newer save replaces the list.
    newer = client.post(f"/games/{game_id}/annotations/3", json={"marks": [], "seq": 6, "page": page},
                        headers=headers)
    assert newer.status_code == 200, newer.text
    assert newer.json() == {"marks": []}
    assert _stored(game_id) == {2: [CIRCLE]}


def test_post_other_pages_never_dropped(data_dir):
    # AC-18: a save is stored unless a later save from the same page replaced it; a save from another page, or
    # from a page opened earlier, is stored whatever its number, and its answer is the list it stored.
    game_id, _unknown = _setup(data_dir)
    client = _client(data_dir)
    headers = {"X-CSRF-Token": _token(client, game_id)}

    def save(marks, seq, page):
        body = {"marks": marks, "seq": seq}
        if page is not None:
            body["page"] = page
        answer = client.post(f"/games/{game_id}/annotations/3", json=body, headers=headers)
        assert answer.status_code == 200, answer.text
        return answer.json()

    # The page opened earlier has sent many saves.
    assert save([ARROW], 9, "page-early") == {"marks": [ARROW]}
    assert _stored(game_id) == {3: [ARROW]}

    # A page opened later starts its numbering again: its first save is stored.
    assert save([CIRCLE], 1, "page-late") == {"marks": [CIRCLE]}
    assert _stored(game_id) == {3: [CIRCLE]}

    # The page opened earlier saves again, its own next number: stored over the later page's list.
    assert save([ARROW, CIRCLE], 10, "page-early") == {"marks": [ARROW, CIRCLE]}
    assert _stored(game_id) == {3: [ARROW, CIRCLE]}

    # The later page saves with a number lower than the earlier page's: still stored.
    assert save([], 2, "page-late") == {"marks": []}
    assert _stored(game_id) == {}

    # A save that names no page is never skipped.
    assert save([CIRCLE], 1, None) == {"marks": [CIRCLE]}
    assert _stored(game_id) == {3: [CIRCLE]}

    # Only a page's own older save is skipped, and its answer is the list really stored, not the one it sent.
    assert save([ARROW], 8, "page-early") == {"marks": [CIRCLE]}
    assert _stored(game_id) == {3: [CIRCLE]}


@pytest.mark.parametrize("seq", ["7", True, 1.5, [7]])
def test_post_bad_seq_refused(data_dir, seq):
    game_id, _unknown = _setup(data_dir)
    client = _client(data_dir)
    headers = {"X-CSRF-Token": _token(client, game_id)}

    refused = client.post(f"/games/{game_id}/annotations/3", json={"marks": [CIRCLE], "seq": seq}, headers=headers)

    assert refused.status_code == 400, (seq, refused.status_code)
    errors = {value for key, value in _catalogue("en").items() if key.startswith("game.marks.error.")}
    assert refused.json()["error"] in errors, refused.json()
    assert _stored(game_id) == {}
