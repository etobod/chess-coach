"""Plan 025 M4: the `explain` job.

The job builds its own `ClaudeClient`; the tests hand that client a fake SDK
object (no network), as in tests/test_ai_client.py and tests/test_ai_explain.py.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import anthropic
import chess
import httpx
import pytest

from chess_coach import db, jobs
from chess_coach.ai import models as ai_models
from chess_coach.ai import review
from chess_coach.ai import spend
from chess_coach.ai.client import ClaudeClient, Usage
from chess_coach.settings import Settings

# API assumptions kept in one place (the plan names the behaviour, not every call):
# - the job is queued with `jobs.queue("explain", {})` and run with `jobs.run_job`;
#   a failed job may make `run_job` raise, the stored row is checked instead;
# - `jobs.get_many([id])[0]` gives `state` and the parsed `stats`; a failed job's
#   cause is `{"cause": ...}` in `jobs.stats_json` (tests/web/test_final_review_007.py);
# - the job asks through `ClaudeClient(settings, sdk=None)`, so wrapping its
#   `__init__` hands every client the fake SDK; every SDK call goes through
#   `messages.stream(...)` and carries the JSON schema in `output_config`;
# - one stored explanation per explained mistake, in the `explanations` table, in
#   the order they were written (ascending `id`).

MODEL = "claude-haiku-5-5"
# A text with no square, move or piece claim: it passes the grounding check of any dossier.
TEXT = "This move gave away most of the advantage."

_START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
_BADGED_PLY = 41


def _middle(move_number):
    return f"rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 {move_number}"


def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------- the games


def _insert_game(conn, profile_id, source_game_id, played_at, fen, game_level_row=False):
    """An analysed game of the player (White): ply 1 without a badge, ply 41 a blunder.

    The blunder has a mistakes row. With `game_level_row`, ply 1 (no quality badge)
    has a game-level `bad_opening` row too.
    """
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, player_rating,"
        " opponent_rating, pgn, analyzed_at, analysis_engine_key)"
        " VALUES (?, ?, ?, 'white', 'loss', 1500, 1480, '', ?, 'test-engine')",
        (profile_id, source_game_id, played_at, _now_text()),
    ).lastrowid
    for ply, fen_before, uci, win_before, win_drop, quality in (
        (1, _START, "e2e4", 50.0, 0.0, None),
        (_BADGED_PLY, fen, "g1f3", 60.0, 35.0, "blunder"),
    ):
        san = chess.Board(fen_before).san(chess.Move.from_uci(uci))
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before,"
            " win_after, win_drop, quality) VALUES (?, ?, 'white', ?, ?, ?, ?, ?, ?, ?)",
            (game_id, ply, san, uci, fen_before, win_before, win_before - win_drop, win_drop, quality),
        )
    details = {
        "win_drop": 35.0, "phase": "middlegame", "player_rating": 1500, "opponent_rating": 1480,
        "best_line": [], "reply_line": [],
    }
    conn.execute(
        "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
        " VALUES (?, ?, 'other', 'other_middlegame', 'blunder', ?)",
        (game_id, _BADGED_PLY, json.dumps(details)),
    )
    if game_level_row:
        conn.execute(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
            " VALUES (?, 1, 'other', 'bad_opening', 'game', ?)",
            (game_id, json.dumps({**details, "win_drop": 0.0, "phase": "opening"})),
        )
    return game_id


def _three_games():
    """Three analysed games, inserted so that id order is not played_at order.

    Returns (newest, middle, oldest) game ids. The newest game also has a
    game-level row on its unbadged ply 1, which sorts before ply 41.
    """
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        middle = _insert_game(conn, profile_id, "expl0001", "2026-11-01T10:00:00Z", _middle(22))
        newest = _insert_game(conn, profile_id, "expl0002", "2026-12-01T10:00:00Z", _middle(21),
                              game_level_row=True)
        oldest = _insert_game(conn, profile_id, "expl0003", "2026-09-01T10:00:00Z", _middle(23))
        conn.commit()
        return newest, middle, oldest
    finally:
        conn.close()


def _settings(api_key="sk-test", budget=100.0):
    settings = Settings.load()
    settings.set("app.first_run_done", True)
    settings.set("app.auto_sync_on_start", False)
    settings.set("ui.language", "en")
    settings.set("ai.explanation_language", "en")
    settings.set("ai.api_key", api_key)
    settings.set("ai.model", MODEL)
    settings.set("ai.reask_count", 0)
    settings.set("ai.monthly_budget_usd", budget)
    settings.save()
    return settings


def _explanations():
    conn = db.connect()
    try:
        return [tuple(row) for row in conn.execute(
            "SELECT game_id, ply, status FROM explanations ORDER BY id").fetchall()]
    finally:
        conn.close()


def _clear_explanations():
    conn = db.connect()
    try:
        conn.execute("DELETE FROM explanations")
        conn.commit()
    finally:
        conn.close()


def _run_explain():
    job_id = jobs.queue("explain", {})
    try:
        jobs.run_job(job_id)
    except Exception:  # noqa: BLE001 - a failed job is checked through its stored row
        pass
    job = jobs.get_many([job_id])[0]
    conn = db.connect()
    try:
        stats_json = conn.execute("SELECT stats_json FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
    finally:
        conn.close()
    return job, json.loads(stats_json) if stats_json else {}


# ------------------------------------------------------------- the fake SDK


def _answer(category):
    """A hand-made stand-in for an SDK `Message` holding a grounded JSON answer."""
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=json.dumps({"category": category, "explanation": TEXT}))],
        usage=SimpleNamespace(
            input_tokens=1000, output_tokens=500, cache_read_input_tokens=0, cache_creation_input_tokens=0,
        ),
    )


class _FakeStream:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._response


def _request():
    return httpx.Request("POST", "https://api.anthropic.com/v1/messages")


class FakeSdk:
    """Answers every call with the category its schema allows; `errors` maps a call index to an SDK error."""

    def __init__(self, errors=None):
        self.calls = []
        self._errors = dict(errors or {})
        self.messages = SimpleNamespace(stream=self._stream, create=self._create)

    def _respond(self, kwargs):
        index = len(self.calls)
        self.calls.append(kwargs)
        if index in self._errors:
            raise self._errors[index]
        category = kwargs["output_config"]["format"]["schema"]["properties"]["category"]["enum"][0]
        return _answer(category)

    def _stream(self, **kwargs):
        return _FakeStream(self._respond(kwargs))

    def _create(self, **kwargs):
        return self._respond(kwargs)

    def sent_text(self):
        """Every request as one text, to look for what was sent."""
        return [json.dumps(call, default=str) for call in self.calls]


@pytest.fixture
def fake_sdk(monkeypatch):
    """Every `ClaudeClient` the job builds gets the returned fake SDK; the real SDK is never built."""
    holder = SimpleNamespace(sdk=FakeSdk())
    real_init = ClaudeClient.__init__

    def init(self, settings, *args, **kwargs):
        real_init(self, settings, sdk=holder.sdk)

    def no_real_sdk(*args, **kwargs):
        raise AssertionError("the real Anthropic SDK was built in a test")

    monkeypatch.setattr(ClaudeClient, "__init__", init)
    monkeypatch.setattr(anthropic, "Anthropic", no_real_sdk)
    return holder


# ---------------------------------------------------------------------- tests


def test_explain_all_newest_first(data_dir, fake_sdk):
    newest, middle, oldest = _three_games()
    _settings()

    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert job["stats"]["written"] == 3, job["stats"]
    assert job["stats"]["stopped"] is None, job["stats"]
    # No per-run cap (plan 087 M2): every waiting mistake in one run, the newest game's first.
    assert _explanations() == [(newest, _BADGED_PLY, "ok"), (middle, _BADGED_PLY, "ok"),
                               (oldest, _BADGED_PLY, "ok")]
    assert len(fake_sdk.sdk.calls) == 3
    # The game-level row on the unbadged ply 1 is never sent: no request holds its position.
    assert not any(_START in text for text in fake_sdk.sdk.sent_text())
    assert all(ply != 1 for _, ply, _ in _explanations())


def test_budget_stops(data_dir, fake_sdk):
    _three_games()
    _settings(budget=1.0)
    conn = db.connect()
    try:
        usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, 1.0, MODEL, 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()

    job, _ = _run_explain()

    assert fake_sdk.sdk.calls == []
    assert job["state"] == "done", job
    assert job["stats"]["stopped"] == "budget", job["stats"]
    assert job["stats"]["written"] == 0, job["stats"]
    assert _explanations() == []


def test_no_key_and_auth(data_dir, fake_sdk):
    newest, middle, oldest = _three_games()

    # No API key: done at once, no call.
    _settings(api_key="")
    job, _ = _run_explain()
    assert fake_sdk.sdk.calls == []
    assert job["state"] == "done", job
    assert job["stats"]["stopped"] == "no_key", job["stats"]
    assert _explanations() == []

    # An authentication error fails the job with cause ai_auth.
    _settings()
    fake_sdk.sdk = FakeSdk(errors={0: anthropic.AuthenticationError(
        "invalid x-api-key", response=httpx.Response(401, request=_request()), body=None)})
    job, stats = _run_explain()
    assert job["state"] == "failed", job
    assert stats.get("cause") == "ai_auth", stats
    assert _explanations() == []

    # A bad request on the first row only: that row is skipped, the others are explained.
    _clear_explanations()
    fake_sdk.sdk = FakeSdk(errors={0: anthropic.BadRequestError(
        "bad request", response=httpx.Response(400, request=_request()), body=None)})
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert job["stats"]["errors"] == 1, job["stats"]
    assert job["stats"]["written"] == 2, job["stats"]
    assert len(fake_sdk.sdk.calls) == 3
    assert _explanations() == [(middle, _BADGED_PLY, "ok"), (oldest, _BADGED_PLY, "ok")]


def test_language_follows_ui(data_dir, fake_sdk):
    """K4: `ai.explanation_language` `ui` with `ui.language` `pl` asks for Polish and stores it as Polish."""
    from chess_coach.ai import explain

    _three_games()
    settings = _settings()
    settings.set("ai.explanation_language", "ui")
    settings.set("ui.language", "pl")
    settings.save()

    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert len(fake_sdk.sdk.calls) == 3
    assert explain.system_prompt("pl") != explain.system_prompt("en")
    assert all(call["system"] == explain.system_prompt("pl") for call in fake_sdk.sdk.calls)
    conn = db.connect()
    try:
        assert [row[0] for row in conn.execute("SELECT language FROM explanations")] == ["pl"] * 3
    finally:
        conn.close()


def _explain_job_states():
    conn = db.connect()
    try:
        return [row[0] for row in conn.execute("SELECT state FROM jobs WHERE kind = 'explain' ORDER BY id")]
    finally:
        conn.close()


def test_explain_queued_on_start(data_dir, fake_sdk):
    """Plan 025 final review: the app's start queues an explain job only when a mistake waits for one."""
    from fastapi.testclient import TestClient

    from chess_coach.web.app import create_app

    _three_games()
    # Without a key: nothing is queued.
    _settings(api_key="")
    with TestClient(create_app(data_dir)):
        pass
    assert _explain_job_states() == []

    # With a key and unexplained mistakes: one job.
    _settings()
    with TestClient(create_app(data_dir)):
        pass
    assert _explain_job_states() == ["queued"]

    # Once every mistake is explained, a start queues none: the history keeps real jobs.
    conn = db.connect()
    try:
        conn.execute("DELETE FROM jobs WHERE kind = 'explain'")
        conn.commit()
    finally:
        conn.close()
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert len(_explanations()) == 3
    with TestClient(create_app(data_dir)):
        pass
    assert _explain_job_states() == ["done"]

    # Plan 093 AC-03 (rewrites "another model queues one", as plan 093's Risks say): a text stored under
    # one model stays valid under another, so the next start queues none.
    settings = Settings.load()
    settings.set("ai.model", next(m for m in ai_models.ids() if m != MODEL))
    settings.set("ai.explanation_language", "pl")
    settings.save()
    with TestClient(create_app(data_dir)):
        pass
    assert _explain_job_states() == ["done"]


def test_no_explain_on_start_when_text_shared(data_dir, fake_sdk):
    """Plan 093 AC-18: at the app's start no explain job is queued when every mistake has a stored text, its
    own or one found through a shared dossier (the same position and move in another game)."""
    from fastapi.testclient import TestClient

    from chess_coach.web.app import create_app

    newest, _middle, _oldest = _three_games()
    _settings()
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert len(_explanations()) == 3

    # A later game with the newest game's position and blunder: the same dossier, so its text is shared.
    shared = _add_game("expl0006", "2026-12-13T10:00:00Z", 21)
    assert all(game != shared for game, _ply, _status in _explanations())
    conn = db.connect()
    try:
        conn.execute("DELETE FROM jobs WHERE kind = 'explain'")
        conn.commit()
    finally:
        conn.close()
    with TestClient(create_app(data_dir)):
        pass
    assert _explain_job_states() == []

    # A mistake in a new position has no text at all: the start queues one job.
    _add_game("expl0007", "2026-12-14T10:00:00Z", 26)
    with TestClient(create_app(data_dir)):
        pass
    assert _explain_job_states() == ["queued"]


def test_explain_reads_settings_when_it_runs(data_dir, fake_sdk):
    """Plan 025 final review: a model saved while the job is queued is the one the run uses."""
    _three_games()
    stale = _settings()
    other = next(m for m in ai_models.ids() if m != MODEL)
    settings = Settings.load()
    settings.set("ai.model", other)
    settings.save()

    conn = db.connect()
    try:
        jobs.RUNNERS["explain"]({}, conn, stale, lambda done, total, message: None)
        assert [row[0] for row in conn.execute("SELECT model FROM explanations")] == [other] * 3
    finally:
        conn.close()
    assert [call["model"] for call in fake_sdk.sdk.calls] == [other] * 3


# ------------------------------------------- plan 029 M6 (K1): note reviews in the explain job

# API assumptions for plan 029 M6 K1 (kept in one place):
# - a note is stored with `notes.save_note(conn, game_id, ply, text, settings)` (plan 029 M2);
#   ply 41 of each game above is a key moment (the player's 35 pp blunder);
# - a review request is told apart from an explanation request by its JSON schema,
#   which has an `agrees` property (plan 029 M5); the fake answers it with
#   `{category, agrees, explanation}`, the category being the first its schema allows;
# - each review is a `note_reviews` row (plan 029 M5); the job's stats carry
#   `reviewed`, also when it is 0.

NOTE_TEXT = "I wanted to attack on the kingside."


def _is_review(call):
    return "agrees" in call["output_config"]["format"]["schema"]["properties"]


class ReviewAwareSdk(FakeSdk):
    """As FakeSdk, but a note review request gets an answer with `agrees`."""

    def _respond(self, kwargs):
        index = len(self.calls)
        self.calls.append(kwargs)
        if index in self._errors:
            raise self._errors[index]
        category = kwargs["output_config"]["format"]["schema"]["properties"]["category"]["enum"][0]
        if not _is_review(kwargs):
            return _answer(category)
        body = json.dumps({"category": category, "agrees": True, "explanation": TEXT})
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=body)],
            usage=SimpleNamespace(
                input_tokens=1000, output_tokens=500, cache_read_input_tokens=0, cache_creation_input_tokens=0,
            ),
        )


def _store_note(game_id, ply, text):
    from chess_coach import notes

    conn = db.connect()
    try:
        notes.save_note(conn, game_id, ply, text, Settings.load())
        conn.commit()
    finally:
        conn.close()


def _note_reviews():
    conn = db.connect()
    try:
        return [tuple(row) for row in conn.execute(
            "SELECT game_id, ply, status FROM note_reviews ORDER BY id").fetchall()]
    finally:
        conn.close()


def test_explain_reviews_notes(data_dir, fake_sdk):
    newest, middle, oldest = _three_games()
    _settings()
    _store_note(newest, _BADGED_PLY, NOTE_TEXT)
    _store_note(middle, _BADGED_PLY, NOTE_TEXT)
    fake_sdk.sdk = ReviewAwareSdk()

    # Two notes and three mistakes wait: one run does all five, the reviews first.
    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert job["stats"]["reviewed"] == 2, job["stats"]
    assert job["stats"]["written"] == 3, job["stats"]
    assert job["stats"]["stopped"] is None, job["stats"]
    assert len(fake_sdk.sdk.calls) == 5
    assert [_is_review(call) for call in fake_sdk.sdk.calls] == [True, True, False, False, False]
    assert sorted(_note_reviews()) == sorted([(newest, _BADGED_PLY, "ok"), (middle, _BADGED_PLY, "ok")])
    assert len(_explanations()) == 3

    # The next run: everything has a current text, so no call.
    fake_sdk.sdk = ReviewAwareSdk()
    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert job["stats"]["reviewed"] == 0, job["stats"]
    assert job["stats"]["written"] == 0, job["stats"]
    assert fake_sdk.sdk.calls == []
    assert len(_note_reviews()) == 2

    # A new note with the month's budget used up: no call, the run stops on the budget.
    _store_note(oldest, _BADGED_PLY, NOTE_TEXT)
    _settings(budget=1.0)
    conn = db.connect()
    try:
        usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, 1.0, MODEL, 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()
    fake_sdk.sdk = ReviewAwareSdk()
    job, _ = _run_explain()

    assert fake_sdk.sdk.calls == []
    assert job["state"] == "done", job
    assert job["stats"]["stopped"] == "budget", job["stats"]
    assert job["stats"]["reviewed"] == 0, job["stats"]
    assert len(_note_reviews()) == 2

    # With budget again, that note is reviewed.
    _settings(budget=100.0)
    fake_sdk.sdk = ReviewAwareSdk()
    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert job["stats"]["reviewed"] == 1, job["stats"]
    assert len(fake_sdk.sdk.calls) == 1 and _is_review(fake_sdk.sdk.calls[0])
    assert _note_reviews()[-1] == (oldest, _BADGED_PLY, "ok")


def test_note_waiting_on_start(data_dir):
    """Plan 029 M6 K3: a note on a key moment without a current review waits; an edited one waits again."""
    settings = _settings()
    newest, _, _ = _three_games()
    conn = db.connect()
    try:
        # No mistake waits, so only the notes decide.
        conn.execute("DELETE FROM mistakes")
        conn.commit()
        assert jobs.explain_waiting(conn, settings) is False

        # Ply 1 is no key moment (no drop, no phase change): its note does not wait.
        conn.execute("INSERT INTO notes (game_id, ply, text) VALUES (?, 1, 'Open the centre.')", (newest,))
        conn.commit()
        assert jobs.explain_waiting(conn, settings) is False
        assert jobs.queue_explain_on_start(conn) is None

        # Ply 41, the blunder, is a key moment: its note waits for a review.
        conn.execute("INSERT INTO notes (game_id, ply, text, updated_at)"
                     " VALUES (?, ?, 'Attack the king.', '2026-12-01T10:00:00Z')", (newest, _BADGED_PLY))
        conn.commit()
        assert jobs.explain_waiting(conn, settings) is True

        # Plan 093 AC-09 (rewrites "a review in another language does not count"): a review at an older prompt
        # version does not count; one at the current version counts under any language and model.
        insert = ("INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
                  " prompt_version, status, text, created_at) VALUES (?, ?, ?, 'none', 1, ?, ?, ?, 'ok', 't', ?)")
        conn.execute(insert, ("old-row", newest, _BADGED_PLY, "en", MODEL, review.PROMPT_VERSION - 1,
                              "2026-12-01T11:00:00Z"))
        conn.commit()
        assert jobs.explain_waiting(conn, settings) is True
        other_model = next(m for m in ai_models.ids() if m != MODEL)
        conn.execute(insert, ("pl-row", newest, _BADGED_PLY, "pl", other_model, review.PROMPT_VERSION,
                              "2026-12-01T11:00:00Z"))
        conn.commit()
        assert jobs.explain_waiting(conn, settings) is False

        # The note edited after its review waits again, and the app's start queues the job.
        conn.execute("UPDATE notes SET text = 'Attack the king, then castle.', updated_at = '2026-12-02T10:00:00Z'"
                     " WHERE game_id = ? AND ply = ?", (newest, _BADGED_PLY))
        conn.commit()
        assert jobs.explain_waiting(conn, settings) is True
        assert jobs.queue_explain_on_start(conn) is not None
    finally:
        conn.close()


# ------------------------------------------- plan 060: motif tags make no new request (AC-06)


def test_explain_job_ignores_motifs(data_dir, fake_sdk):
    _three_games()
    _settings()
    job, _ = _run_explain()
    assert job["state"] == "done", job
    calls = len(fake_sdk.sdk.calls)
    stored = _explanations()
    assert calls == 3 and len(stored) == 3, (calls, stored)

    # The lenses add motif tags to every row after the explanations were stored.
    conn = db.connect()
    try:
        for row_id, details in conn.execute("SELECT id, details_json FROM mistakes").fetchall():
            data = json.loads(details)
            data["motifs"] = {"missed": ["fork"], "allowed": ["mate"]}
            conn.execute("UPDATE mistakes SET details_json = ? WHERE id = ?", (json.dumps(data), row_id))
        conn.commit()
    finally:
        conn.close()

    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert len(fake_sdk.sdk.calls) == calls
    assert _explanations() == stored


# ------------------------------------------- plan 087: the budget action and no per-run cap


def _spent_this_month(cost):
    conn = db.connect()
    try:
        usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
        spend.record(conn, usage, cost, MODEL, 0, 0, at=datetime.now().astimezone())
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("action", ["nothing", "info"])
def test_budget_action_nothing_or_info_keeps_explaining(data_dir, fake_sdk, action):
    """AC-01: with Nothing or Info an explain run over the budget still calls Claude for every mistake."""
    newest, middle, oldest = _three_games()
    settings = _settings(budget=1.0)
    settings.set("ai.budget_action", action)
    settings.save()
    _spent_this_month(2.0)

    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert job["stats"]["stopped"] is None, job["stats"]
    assert job["stats"]["written"] == 3, job["stats"]
    assert len(fake_sdk.sdk.calls) == 3
    assert _explanations() == [(newest, _BADGED_PLY, "ok"), (middle, _BADGED_PLY, "ok"),
                               (oldest, _BADGED_PLY, "ok")]


def test_budget_action_stop_stops(data_dir, fake_sdk):
    """AC-01: with Stop chosen an explain run over the budget stops with `stopped: "budget"` and no call."""
    _three_games()
    settings = _settings(budget=1.0)
    settings.set("ai.budget_action", "stop")
    settings.save()
    _spent_this_month(1.0)

    job, _ = _run_explain()

    assert fake_sdk.sdk.calls == []
    assert job["stats"]["stopped"] == "budget", job["stats"]
    assert _explanations() == []


def test_one_run_explains_thirty(data_dir, fake_sdk):
    """AC-11: with 30 mistakes waiting and the budget not reached, one explain job writes all 30; the progress
    total counts only what waits."""
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        for index in range(30):
            _insert_game(conn, profile_id, f"many{index:04d}", f"2026-10-{index + 1:02d}T10:00:00Z",
                         _middle(10 + index))
        conn.commit()
    finally:
        conn.close()
    _settings()

    job, _ = _run_explain()

    assert job["state"] == "done", job
    assert job["stats"]["written"] == 30, job["stats"]
    assert job["stats"]["stopped"] is None, job["stats"]
    assert len(fake_sdk.sdk.calls) == 30
    assert len(_explanations()) == 30
    conn = db.connect()
    try:
        done, total = conn.execute("SELECT done, total FROM jobs WHERE kind = 'explain'").fetchone()
        assert (done, total) == (30, 30)
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE stats_json LIKE '%\"cap\"%'").fetchone()[0] == 0
    finally:
        conn.close()

    # Two new mistakes later: the next run counts "of 2", not every stored explanation too.
    conn = db.connect()
    try:
        profile_id = conn.execute("SELECT id FROM profiles").fetchone()[0]
        for index in range(2):
            _insert_game(conn, profile_id, f"late{index:04d}", f"2026-11-{index + 1:02d}T10:00:00Z",
                         _middle(60 + index))
        conn.commit()
    finally:
        conn.close()
    job, _ = _run_explain()
    assert job["stats"]["written"] == 2, job["stats"]
    conn = db.connect()
    try:
        done, total = conn.execute(
            "SELECT done, total FROM jobs WHERE kind = 'explain' ORDER BY id DESC LIMIT 1").fetchone()
        assert (done, total) == (2, 2)
    finally:
        conn.close()


def _account_chain(monkeypatch, games, start=None):
    """Queue an account's jobs as the Games Update button does and run every queued sync, analyze and
    explain job in order; the analysis is a stand-in that stores `games` analysed games."""
    from chess_coach.web import accounts

    def analyze(params, conn, settings, progress):
        for index in range(games):
            _insert_game(conn, params["profile_id"], f"chain{index:04d}", f"2026-12-{index + 1:02d}T10:00:00Z",
                         _middle(30 + index))
        conn.commit()
        return {"games": games}

    monkeypatch.setitem(jobs.RUNNERS, "sync", lambda params, conn, settings, progress: {"games": games})
    monkeypatch.setitem(jobs.RUNNERS, "analyze", analyze)
    monkeypatch.setitem(jobs.RUNNERS, "drills", lambda params, conn, settings, progress: {})
    conn = db.connect()
    try:
        profile_id = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        conn.commit()
    finally:
        conn.close()
    if start is None:
        accounts.queue_profile_jobs(profile_id)
    else:
        start(profile_id)
    ran = []
    while True:
        queued = [job_id for kind in ("sync", "analyze", "explain") for job_id in jobs.queued_ids(kind)]
        if not queued:
            return ran
        job_id = min(queued)
        try:
            jobs.run_job(job_id)
        except Exception:  # noqa: BLE001 - the stored row is checked instead
            pass
        ran.append(jobs.get_many([job_id])[0])


def test_account_chain_explains_new_mistakes(data_dir, fake_sdk, monkeypatch):
    """AC-12: after the account's sync and analysis, with a key, every new mistake is explained with no click."""
    _settings()

    ran = _account_chain(monkeypatch, 4)

    assert [job["kind"] for job in ran] == ["sync", "analyze", "explain"], ran
    assert all(job["state"] == "done" for job in ran), ran
    assert ran[-1]["stats"]["written"] == 4, ran[-1]["stats"]
    assert len(_explanations()) == 4
    assert len(fake_sdk.sdk.calls) == 4


def test_account_chain_stopped_by_budget_stop(data_dir, fake_sdk, monkeypatch):
    """AC-12: the budget action Stop with the budget reached stops the chain's explanations."""
    settings = _settings(budget=1.0)
    settings.set("ai.budget_action", "stop")
    settings.save()
    _spent_this_month(1.0)

    ran = _account_chain(monkeypatch, 2)

    assert [job["kind"] for job in ran] == ["sync", "analyze", "explain"], ran
    assert ran[-1]["stats"]["stopped"] == "budget", ran[-1]["stats"]
    assert fake_sdk.sdk.calls == []
    assert _explanations() == []


def test_update_button_chain_explains_new_mistakes(data_dir, fake_sdk, monkeypatch, tmp_path):
    """Plan 088 AC-12: the Games page Update click, with an engine and a key, ends in every new mistake explained
    with no other click."""
    import re

    from fastapi.testclient import TestClient

    from chess_coach.engine import setup as engine_setup
    from chess_coach.web.app import create_app

    settings = _settings()
    settings.set("profiles.current", "lichess:alice")
    settings.save()
    engine = tmp_path / "stockfish.exe"
    engine.write_bytes(b"")
    monkeypatch.setattr(engine_setup, "find_engine", lambda settings: engine)

    def click(profile_id):
        client = TestClient(create_app(data_dir), base_url="http://127.0.0.1:8765")
        page = client.get("/games")
        assert page.status_code == 200, page.status_code
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        answer = client.post("/games/update", data={"csrf_token": token, "query": ""},
                             headers={"X-CSRF-Token": token, "HX-Request": "true"}, follow_redirects=False)
        assert answer.status_code == 200, answer.status_code

    ran = _account_chain(monkeypatch, 3, start=click)

    assert [job["kind"] for job in ran] == ["sync", "analyze", "explain"], ran
    assert all(job["state"] == "done" for job in ran), ran
    assert len(_explanations()) == 3
    assert len(fake_sdk.sdk.calls) == 3


# ------------------------------------------- plan 093: one AI job takes triggers in; texts kept across models


def _profile_id():
    conn = db.connect()
    try:
        return conn.execute("SELECT id FROM profiles ORDER BY id LIMIT 1").fetchone()[0]
    finally:
        conn.close()


def _add_game(source_game_id, played_at, move_number):
    """One more analysed game of the player with a blunder at ply 41; its id."""
    conn = db.connect()
    try:
        game_id = _insert_game(conn, _profile_id(), source_game_id, played_at, _middle(move_number))
        conn.commit()
        return game_id
    finally:
        conn.close()


def _explanation_rows():
    conn = db.connect()
    try:
        return [tuple(row) for row in conn.execute(
            "SELECT game_id, ply, model, language FROM explanations ORDER BY id").fetchall()]
    finally:
        conn.close()


class TriggerSdk(ReviewAwareSdk):
    """As ReviewAwareSdk; before answering its first call it runs `on_first` once."""

    def __init__(self, on_first):
        super().__init__()
        self._on_first = on_first

    def _respond(self, kwargs):
        if self._on_first is not None:
            hook, self._on_first = self._on_first, None
            hook()
        return super()._respond(kwargs)


def test_running_explain_takes_in_new_mistake(data_dir, fake_sdk):
    """Plan 093 AC-02: during an explain run a finished analysis, a saved note and a settings change add no
    queued explain job; the mistake that came in during the run is explained by that same job."""
    newest, middle, oldest = _three_games()
    _settings()
    added = []

    def mid_run():
        added.append(_add_game("expl0004", "2026-12-10T10:00:00Z", 24))
        jobs.queue_explain()  # what a finished analysis and a saved note do
        before = jobs.explain_values(Settings.load())
        before["ai.api_key"] = "sk-old"
        jobs.queue_explain_if_changed(before, Settings.load())  # a key change
        assert _explain_job_states() == ["running"]

    fake_sdk.sdk = TriggerSdk(mid_run)
    job, _ = _run_explain()

    assert added
    assert job["state"] == "done", job
    assert _explain_job_states() == ["done"]
    assert job["stats"]["written"] == 4, job["stats"]
    assert sorted(game for game, _ply, _status in _explanations()) == sorted([newest, middle, oldest, added[0]])
    assert len(fake_sdk.sdk.calls) == 4


@pytest.mark.parametrize("change", ["model", "language"])
def test_model_or_language_change_buys_nothing(data_dir, fake_sdk, change):
    """Plan 093 AC-03, AC-04: texts stored under one model and language make no call after a change of either;
    a new mistake is explained with the new model or in the new language."""
    _three_games()
    _settings()
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert len(fake_sdk.sdk.calls) == 3

    other_model = next(m for m in ai_models.ids() if m != MODEL)
    settings = Settings.load()
    if change == "model":
        settings.set("ai.model", other_model)
    else:
        settings.set("ai.explanation_language", "pl")
    settings.save()
    fake_sdk.sdk = FakeSdk()

    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert fake_sdk.sdk.calls == []
    assert job["stats"]["written"] == 0, job["stats"]
    assert len(_explanation_rows()) == 3

    new_game = _add_game("expl0005", "2026-12-12T10:00:00Z", 25)
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert len(fake_sdk.sdk.calls) == 1
    rows = _explanation_rows()
    assert len(rows) == 4
    game_id, _ply, model, language = rows[-1]
    assert game_id == new_game
    if change == "model":
        assert (model, language) == (other_model, "en")
    else:
        assert (model, language) == (MODEL, "pl")


@pytest.mark.parametrize("change", ["model", "language"])
def test_shared_text_reused_after_model_or_language_change(data_dir, fake_sdk, change):
    """Plan 093 AC-03, AC-04, AC-18 (QA round 4): a game whose mistake has another game's dossier reuses that
    game's text written under the old model or language, with no call, and nothing waits for it at start."""
    newest, _middle, _oldest = _three_games()
    _settings()
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert len(_explanation_rows()) == 3

    settings = Settings.load()
    if change == "model":
        settings.set("ai.model", next(m for m in ai_models.ids() if m != MODEL))
    else:
        settings.set("ai.explanation_language", "pl")
    settings.save()
    fake_sdk.sdk = FakeSdk()
    shared = _add_game("expl0006", "2026-12-13T10:00:00Z", 21)

    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert fake_sdk.sdk.calls == []
    assert job["stats"]["written"] == 0, job["stats"]
    assert all(game != shared for game, _ply, _model, _language in _explanation_rows())
    assert len(_explanation_rows()) == 3
    conn = db.connect()
    try:
        assert jobs.explain_waiting(conn, Settings.load()) is False
    finally:
        conn.close()


def test_start_check_skips_mistakes_with_a_shared_text(data_dir, fake_sdk, monkeypatch):
    """Plan 093 AC-19: a mistake whose text the AI pass found through a shared dossier gets no facts built at the
    next starts; one that came in after the pass is checked once, then skipped; a new analysis of that game
    checks it again."""
    _three_games()
    _settings()
    settled = _add_game("expl0005", "2026-01-01T10:00:00Z", 21)
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert all(game != settled for game, _ply, _model, _language in _explanation_rows())

    built = []
    real_build = jobs.build_facts

    def counting(conn, game_id, settings, engine_key):
        built.append(game_id)
        return real_build(conn, game_id, settings, engine_key)

    monkeypatch.setattr(jobs, "build_facts", counting)
    conn = db.connect()
    try:
        assert jobs.explain_waiting(conn, Settings.load()) is False
    finally:
        conn.close()
    assert built == []

    shared = _add_game("expl0006", "2026-12-13T10:00:00Z", 21)
    for expected in ([shared], [], []):
        built.clear()
        conn = db.connect()
        try:
            assert jobs.explain_waiting(conn, Settings.load()) is False
        finally:
            conn.close()
        assert built == expected

    # New mistake rows (a new analysis) drop the record, so the mistake is checked again.
    conn = db.connect()
    try:
        rows = conn.execute("SELECT game_id, ply, lens, category, severity, details_json FROM mistakes"
                            " WHERE game_id = ?", (shared,)).fetchall()
        conn.execute("DELETE FROM mistakes WHERE game_id = ?", (shared,))
        conn.executemany("INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                         " VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        built.clear()
        assert jobs.explain_waiting(conn, Settings.load()) is False
    finally:
        conn.close()
    assert built == [shared]


@pytest.mark.parametrize("ending", ["done", "failed"])
def test_explain_trigger_after_last_check_is_kept(data_dir, monkeypatch, ending):
    """Plan 093 AC-08, AC-12: a trigger a running explain job takes in after its last check for work queues one
    explain job when it ends, done or failed; with no trigger nothing follows."""
    _settings()

    def runner(trigger):
        def run(params, conn, settings, progress):
            if trigger:
                jobs.queue_explain()
            if ending == "failed":
                raise RuntimeError("the network went away")
            return {"written": 0, "reviewed": 0, "ideas": 0, "failed_check": 0, "refused": 0, "errors": 0,
                    "cost_usd": 0.0, "stopped": None}
        return run

    for trigger, states in ((False, [ending]), (True, [ending, "queued"])):
        conn = db.connect()
        try:
            conn.execute("DELETE FROM jobs")
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setitem(jobs.RUNNERS, "explain", runner(trigger))
        job_id = jobs.queue("explain", {})
        try:
            jobs.run_job(job_id)
        except Exception:  # noqa: BLE001 - a failed job is checked through its stored row
            pass
        assert _explain_job_states() == states, (trigger, _explain_job_states())


def test_reviews_kept_across_model_language_and_notes_settings(data_dir, fake_sdk, monkeypatch):
    """Plan 093 AC-09, AC-11: a stored note review makes no call after a model, language or `notes` setting
    change; an edited note and a raised review prompt version get a new review."""
    newest, _middle, _oldest = _three_games()
    _settings()
    _store_note(newest, _BADGED_PLY, NOTE_TEXT)
    fake_sdk.sdk = ReviewAwareSdk()
    job, _ = _run_explain()
    assert job["stats"]["reviewed"] == 1, job["stats"]
    assert len(_note_reviews()) == 1

    settings = Settings.load()
    settings.set("ai.model", next(m for m in ai_models.ids() if m != MODEL))
    settings.set("ai.explanation_language", "pl")
    settings.set("notes.trend_plies", int(settings.get("notes.trend_plies")) + 2)
    settings.set("notes.max_chars", int(settings.get("notes.max_chars")) + 100)
    settings.save()
    fake_sdk.sdk = ReviewAwareSdk()
    job, _ = _run_explain()
    assert job["state"] == "done", job
    assert fake_sdk.sdk.calls == []
    conn = db.connect()
    try:
        assert jobs.explain_waiting(conn, Settings.load()) is False
    finally:
        conn.close()

    # The note edited later (the stored times have whole seconds, so the review is moved an hour back):
    # reviewed again.
    _age_reviews()
    _store_note(newest, _BADGED_PLY, NOTE_TEXT + " Then castle.")
    job, _ = _run_explain()
    assert job["stats"]["reviewed"] == 1, job["stats"]
    assert len(fake_sdk.sdk.calls) == 1 and _is_review(fake_sdk.sdk.calls[0])

    # A raised review prompt version: reviewed again.
    monkeypatch.setattr(review, "PROMPT_VERSION", review.PROMPT_VERSION + 1)
    fake_sdk.sdk = ReviewAwareSdk()
    job, _ = _run_explain()
    assert job["stats"]["reviewed"] == 1, job["stats"]
    assert [_is_review(call) for call in fake_sdk.sdk.calls] == [True]


def _age_reviews():
    """Every stored review written an hour earlier than it was."""
    conn = db.connect()
    try:
        conn.execute("UPDATE note_reviews SET created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-1 hour')")
        conn.commit()
    finally:
        conn.close()


def test_note_edited_during_its_review_is_reviewed_again(data_dir, fake_sdk):
    """Plan 093 AC-09: a note edited while the AI pass asks for the review of its old text still gets a review
    of the new text; the old text's review is not taken for it."""
    newest, _middle, _oldest = _three_games()
    _settings()
    _store_note(newest, _BADGED_PLY, NOTE_TEXT)

    def edit_note():
        _store_note(newest, _BADGED_PLY, NOTE_TEXT + " Then castle.")

    fake_sdk.sdk = TriggerSdk(edit_note)
    job, _ = _run_explain()
    assert job["state"] == "done", job
    review_calls = [call for call in fake_sdk.sdk.calls if _is_review(call)]
    assert review_calls and NOTE_TEXT + " Then castle." not in json.dumps(review_calls[0], default=str)

    # The old text's review must not stand for the new text: the edited note is reviewed with its own text.
    fake_sdk.sdk = ReviewAwareSdk()
    _run_explain()
    review_calls += [call for call in fake_sdk.sdk.calls if _is_review(call)]
    assert any(NOTE_TEXT + " Then castle." in json.dumps(call, default=str) for call in review_calls)
