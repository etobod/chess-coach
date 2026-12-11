"""Plan 029 M2 (K4, K5), M4 (K6): storing a plan note from the game page."""

from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import chess
from fastapi.testclient import TestClient

from chess_coach import db, notes
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# API assumptions kept in one place (the milestone fixes the route
# `POST /games/{game_id}/notes/{ply}`, the form field `text`, the CSRF guard,
# the `HX-Request` partial, the 303 redirect, the 404 and the 400; not the
# markup):
# - the game is inserted by hand, as tests/test_notes.py does: White plays
#   1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5, ply 3 a blunder and ply 5 an inaccuracy
#   (the key moments), ply 1 none;
# - the CSRF token is read from the game page, as tests/web/test_security.py
#   reads it: a hidden input or a meta tag whose name contains "csrf"; a POST
#   carries it as that form field, as `csrf_token` and in `X-CSRF-Token`;
# - "the game page on that move" is `/games/<id>` with the query `ply=<n>`
#   (plan 017 M5's ply link);
# - the note partial is a fragment, not a whole page (no <html> element);
#   its message is checked for presence, never for wording;
# - a request without the token is refused with 403, as the existing guard
#   refuses the profile switcher.
# The app is created without entering the client as a context manager, so no
# startup sync runs.

BASE_URL = "http://127.0.0.1:8765"
MOVES = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "f8c5"]
DROPS = {3: (35.0, "blunder"), 5: (12.0, "inaccuracy")}
HTMX = {"HX-Request": "true"}


# ------------------------------------------------------------------ helpers


def _game(data_dir):
    """One analysed game of the current profile; returns (game id, unknown id)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    try:
        conn.execute("INSERT OR IGNORE INTO profiles (source, username) VALUES ('lichess', 'alice')")
        profile_id = conn.execute("SELECT id FROM profiles WHERE username = 'alice'").fetchone()[0]
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, color, result, pgn, analyzed_at, analysis_engine_key)"
            " VALUES (?, 'g-notes', 'white', 'loss', '', '2026-12-01T10:00:00Z', 'Stockfish 17|d18')",
            (profile_id,),
        ).lastrowid
        board = chess.Board()
        for ply, uci in enumerate(MOVES, start=1):
            move = chess.Move.from_uci(uci)
            drop, quality = DROPS.get(ply, (0.0, None))
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after,"
                " win_drop, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (game_id, ply, "white" if board.turn else "black", board.san(move), uci, board.fen(),
                 60.0, 60.0 - drop, drop, quality),
            )
            board.push(move)
        conn.commit()
        unknown_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1000 FROM games").fetchone()[0]
    finally:
        conn.close()

    settings = Settings.load()
    settings.set("profiles.current", "lichess:alice")
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.save()
    return game_id, unknown_id


def _client(data_dir):
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _stored(game_id):
    conn = db.connect()
    try:
        return notes.notes_of(conn, game_id)
    finally:
        conn.close()


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {k: (v if v is not None else "") for k, v in attrs}))

    def handle_data(self, data):
        self.text.append(data)


def _parse(html):
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _norm(text):
    return " ".join(text.split())


def _csrf(client, game_id):
    """(form fields, headers) carrying the CSRF token read from the game page."""
    page = client.get(f"/games/{game_id}")
    assert page.status_code == 200, page.status_code
    for _tag, attrs in _parse(page.text).tags:
        name = attrs.get("name", "")
        if "csrf" in name.lower():
            token = attrs.get("value") or attrs.get("content")
            if token:
                return {name: token, "csrf_token": token}, {"X-CSRF-Token": token}
    raise AssertionError("no CSRF token found on the game page")


def _fragment_text(response):
    page = _parse(response.text)
    assert all(tag != "html" for tag, _attrs in page.tags), "a whole page, not the note fragment"
    return _norm("".join(page.text))


# -------------------------------------------------------------------- tests


def test_post_note(data_dir):
    game_id, unknown_id = _game(data_dir)
    settings = Settings.load()
    settings.set("notes.max_chars", 50)
    settings.save()
    client = _client(data_dir)
    fields, headers = _csrf(client, game_id)

    # htmx: the note is saved and the fragment shows its text.
    text = "Develop the knight and castle short"
    saved = client.post(f"/games/{game_id}/notes/3", data={"text": text, **fields},
                        headers={**headers, **HTMX}, follow_redirects=False)

    assert saved.status_code == 200, saved.status_code
    assert text in _fragment_text(saved), saved.text
    assert _stored(game_id) == {3: text}

    # No htmx: the note is saved and a 303 leads back to the game page on that move.
    other = "Pin the knight on f6"
    redirected = client.post(f"/games/{game_id}/notes/5", data={"text": other, **fields},
                             headers=headers, follow_redirects=False)

    assert redirected.status_code == 303, redirected.status_code
    location = urlsplit(redirected.headers["location"])
    assert location.path == f"/games/{game_id}", redirected.headers["location"]
    assert parse_qs(location.query).get("ply") == ["5"], redirected.headers["location"]
    assert _stored(game_id) == {3: text, 5: other}

    # An unknown game: 404, nothing stored.
    missing = client.post(f"/games/{unknown_id}/notes/3", data={"text": text, **fields},
                          headers={**headers, **HTMX}, follow_redirects=False)

    assert missing.status_code == 404, missing.status_code
    assert _stored(unknown_id) == {}

    # Too long, with htmx: 400, the fragment keeps the typed text and adds a message.
    too_long = "Long plan " + "y" * 41
    assert len(too_long) == 51
    refused = client.post(f"/games/{game_id}/notes/3", data={"text": too_long, **fields},
                          headers={**headers, **HTMX}, follow_redirects=False)

    assert refused.status_code == 400, refused.status_code
    fragment = _fragment_text(refused)
    assert too_long in fragment, refused.text
    assert _norm(fragment.replace(too_long, "")), ("no message in the fragment", refused.text)
    assert _stored(game_id) == {3: text, 5: other}


def test_post_note_needs_csrf(data_dir):
    game_id, _unknown_id = _game(data_dir)
    client = _client(data_dir)

    with_htmx = client.post(f"/games/{game_id}/notes/3", data={"text": "Castle short"},
                            headers=HTMX, follow_redirects=False)
    without_htmx = client.post(f"/games/{game_id}/notes/5", data={"text": "Pin the knight"},
                               follow_redirects=False)

    assert with_htmx.status_code == 403, with_htmx.status_code
    assert without_htmx.status_code == 403, without_htmx.status_code
    assert _stored(game_id) == {}


# ------------------------------------------- plan 029 M4 (K6): plain form error

# Markup assumptions for M4 K6 (kept in one place, as in tests/web/test_game_page.py):
# - "the game page" is a whole page (an <html> element);
# - "on that ply" means the move-list entry `data-ply="<n>"` carrying
#   `aria-current` (not "false") is that ply, and no other (plan 017 M5);
# - the note box of a ply is the <textarea name="text"> inside a <form> whose
#   `action` or `hx-post` has the path `/games/<id>/notes/<n>`;
# - the message is checked for presence, never for wording: the error page's
#   text, with the typed text taken out, differs from the text of the plain
#   game page on that ply (`GET /games/<id>?ply=<n>`, no note stored).


class _Node:
    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = attrs
        self.children = []
        self.parts = []

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


_VOID = {"input", "meta", "br", "img", "hr", "link", "source", "area", "base", "col", "wbr"}


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = _Node("#root", {})
        self.stack = [self.root]
        self.text = []  # page text outside <script> and <style>

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, {k: (v if v is not None else "") for k, v in attrs})
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if any(node.tag == tag for node in self.stack[1:]):
            while len(self.stack) > 1:
                if self.stack.pop().tag == tag:
                    break

    def handle_data(self, data):
        if any(node.tag in ("script", "style") for node in self.stack):
            return
        self.text.append(data)
        for node in self.stack[1:]:
            node.parts.append(data)


def _tree(html):
    tree = _Tree()
    tree.feed(html)
    tree.close()
    return tree


def _current_plies(root):
    return sorted(
        node.attrs["data-ply"] for node in root.walk()
        if "data-ply" in node.attrs and "aria-current" in node.attrs
        and node.attrs["aria-current"].lower() != "false"
    )


def _box_texts(root, game_id, ply):
    texts = []
    for node in root.walk():
        if node.tag != "form":
            continue
        paths = {urlsplit(node.attrs.get(attr, "")).path.rstrip("/") for attr in ("action", "hx-post")}
        if f"/games/{game_id}/notes/{ply}" in paths:
            texts += [_norm("".join(box.parts)) for box in node.walk()
                      if box.tag == "textarea" and box.attrs.get("name") == "text"]
    return texts


def test_post_note_plain_form_error(data_dir):
    game_id, _unknown_id = _game(data_dir)
    settings = Settings.load()
    settings.set("notes.max_chars", 50)
    settings.save()
    client = _client(data_dir)
    fields, headers = _csrf(client, game_id)
    plain = client.get(f"/games/{game_id}?ply=3")
    assert plain.status_code == 200, plain.status_code
    plain_text = _norm("".join(_tree(plain.text).text))

    too_long = "Long plan " + "z" * 41
    assert len(too_long) == 51
    refused = client.post(f"/games/{game_id}/notes/3", data={"text": too_long, **fields},
                          headers=headers, follow_redirects=False)

    # 400 and the whole game page, not a redirect or a fragment.
    assert refused.status_code == 400, refused.status_code
    page = _tree(refused.text)
    assert any(node.tag == "html" for node in page.root.walk()), "a fragment, not the game page"

    # On that ply.
    assert _current_plies(page.root) == ["3"], _current_plies(page.root)

    # The typed text kept in that ply's box.
    assert too_long in _box_texts(page.root, game_id, 3), _box_texts(page.root, game_id, 3)

    # A message: the page reads differently from the plain page once the typed text is taken out.
    error_text = _norm("".join(page.text).replace(too_long, ""))
    assert error_text != plain_text, "no message on the error page"

    # Nothing stored.
    assert _stored(game_id) == {}


# ------------------------------------------- plan 029 M6 (K2): a save queues explain

# Assumptions for M6 K2 (kept in one place, as in tests/web/test_game_page.py):
# - the review status line inside the note fragment is the element carrying
#   `data-review-status="<s>"`, s being `no_key`, `budget`, `pending`,
#   `not_key_moment`, `failed_check` or `refused`;
# - jobs are rows of the `jobs` table; a settings change is made through
#   `coach settings set <key> <value>` (as tests/web/test_settings_page.py does);
# - `notes.*` are `notes.key_moments`, `notes.min_swing_pct`, `notes.max_chars`
#   and `notes.trend_plies` (plan 029 M1, M5).


def _explain_jobs():
    """Every `explain` job as (id, state), in id order."""
    conn = db.connect()
    try:
        return [tuple(row) for row in conn.execute(
            "SELECT id, state FROM jobs WHERE kind = 'explain' ORDER BY id").fetchall()]
    finally:
        conn.close()


def _finish_explain_jobs():
    conn = db.connect()
    try:
        conn.execute("UPDATE jobs SET state = 'done' WHERE kind = 'explain'")
        conn.commit()
    finally:
        conn.close()


def _review_statuses(response):
    page = _parse(response.text)
    assert all(tag != "html" for tag, _attrs in page.tags), "a whole page, not the note fragment"
    return [attrs["data-review-status"] for _tag, attrs in page.tags if "data-review-status" in attrs]


def _set_ai(api_key):
    settings = Settings.load()
    settings.set("ai.api_key", api_key)
    settings.set("ai.monthly_budget_usd", 100.0)
    settings.save()


def test_note_queues_explain(data_dir):
    from typer.testing import CliRunner

    from chess_coach.cli import app as cli_app

    game_id, _unknown_id = _game(data_dir)

    # Without a key: the note is saved, no explain job, the fragment says no_key.
    _set_ai("")
    client = _client(data_dir)
    fields, headers = _csrf(client, game_id)
    saved = client.post(f"/games/{game_id}/notes/5", data={"text": "Pin the knight", **fields},
                        headers={**headers, **HTMX}, follow_redirects=False)

    assert saved.status_code == 200, saved.status_code
    assert _stored(game_id) == {5: "Pin the knight"}
    assert _explain_jobs() == []
    assert _review_statuses(saved) == ["no_key"], saved.text

    # With a key: one explain job, the fragment says pending.
    _set_ai("sk-test")
    client = _client(data_dir)
    fields, headers = _csrf(client, game_id)
    saved = client.post(f"/games/{game_id}/notes/3", data={"text": "Castle short", **fields},
                        headers={**headers, **HTMX}, follow_redirects=False)

    assert saved.status_code == 200, saved.status_code
    assert _stored(game_id) == {3: "Castle short", 5: "Pin the knight"}
    assert len(_explain_jobs()) == 1, _explain_jobs()
    assert _review_statuses(saved) == ["pending"], saved.text

    # With a key, changing any notes.* setting queues explain.
    for key, value in (("notes.key_moments", "4"), ("notes.min_swing_pct", "15"),
                       ("notes.max_chars", "600"), ("notes.trend_plies", "8")):
        _finish_explain_jobs()
        before = len(_explain_jobs())
        result = CliRunner().invoke(cli_app, ["settings", "set", key, value])
        assert result.exit_code == 0, (key, result.output)
        after = _explain_jobs()
        assert len(after) == before + 1, (key, after)
        assert after[-1][1] == "queued", (key, after)
