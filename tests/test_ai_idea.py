"""Plan 087 M8: the idea of a drill's best move (dossier, check, cache, status).

The Claude client is the real `ClaudeClient` over a fake SDK object (no network),
as in tests/test_ai_explain.py.
"""

import json
from datetime import date, datetime
from types import SimpleNamespace

from chess_coach import db
from chess_coach.ai import idea, spend
from chess_coach.ai.client import ClaudeClient, Usage
from chess_coach.drills import add_drill
from chess_coach.settings import Settings

# API assumptions kept in one place (plan 087 M8 and its deviation fix them):
# - `idea.dossier(conn, settings, drill)`, `idea.check(text, dossier, language)` (a list of problems),
#   `idea.idea_one(conn, client, settings, drill)` -> {"status", "text"},
#   `idea.idea_status(conn, settings, drill)` -> "no_key" | "budget" | "no_line" | None;
# - `drill` is the dict `drills.get_drill` returns (id, game_id, ply, fen, best_move_uci, ...);
# - the drill's stored line is a `positions` row with `line_multipv >= 2` (`drills.stored_lines`).

# White: king e1, pawn e2, knight f3. Black: king e8, pawn d5. Move 30, ply 59.
# The player (White) played 30. e4?; the drill's best move is Nd4 and its stored line Nd4 Kd7 Kd2.
FEN = "4k3/8/8/3p4/8/5N2/4P3/4K3 w - - 0 30"
PLY = 59
PLAYED_UCI = "e2e4"
BEST_UCI = "f3d4"
DRILL_LINE = ["f3d4", "e8d7", "e1d2"]  # Nd4 Kd7 Kd2
OTHER_LINE = ["e2e3", "e8e7"]  # the second MultiPV line, not the drill's answer
GAME_LINE = ["e2e3"]  # the game analysis's line, which the idea must not use
NOTE = "I wanted to trap the king with my pawns."
MODEL = "claude-haiku-5-5"
GROUNDED = "Nd4 puts the knight in the middle. Black answers Kd7, and then Kd2 brings your king closer."


def _game_with_drill(conn, lines=(DRILL_LINE, OTHER_LINE)):
    """Alice's analysed game with the blunder at ply 59, its note and its drill; returns the drill dict."""
    from chess_coach import drills

    profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, player_rating, opponent_rating,"
        " url, pgn, analyzed_at, analysis_engine_key) VALUES (?, 'idea0001', '2026-11-01T10:00:00Z', 'white',"
        " 'loss', 1517, 1493, 'https://lichess.org/idea0001', '', '2026-12-01 10:00:00', 'test-engine')",
        (profile_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
        " VALUES (?, ?, 'white', 'e4', ?, ?, 60.0, 25.0, 35.0, 'blunder')",
        (game_id, PLY, PLAYED_UCI, FEN),
    )
    details = {"win_drop": 35.0, "phase": "endgame", "player_rating": 1517, "opponent_rating": 1493,
               "best_line": GAME_LINE, "reply_line": ["d5e4"],
               "motifs": {"missed": ["fork"], "allowed": ["mate"]}}
    conn.execute(
        "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
        " VALUES (?, ?, 'tactics', 'missed_opponent_threat', 'blunder', ?)",
        (game_id, PLY, json.dumps(details)),
    )
    conn.execute("INSERT INTO notes (game_id, ply, text) VALUES (?, ?, ?)", (game_id, PLY, NOTE))
    if lines:
        scores = [[120, None], [-40, None]][:len(lines)]
        conn.execute(
            "INSERT INTO positions (fen_key, engine_key, depth, score_cp, score_mate, best_move_uci, pv_uci,"
            " line_scores_json, line_multipv) VALUES (?, 'drill-engine', 14, 120, NULL, ?, ?, ?, ?)",
            (" ".join(FEN.split()[:4]), lines[0][0], json.dumps(list(lines)), json.dumps(scores), len(lines)),
        )
    conn.commit()
    drill_id = add_drill(conn, game_id, PLY, "auto", BEST_UCI, date(2026, 12, 1))
    return drills.get_drill(conn, drill_id, profile_id)


def _settings(api_key="sk-test", action="stop", budget=100.0):
    settings = Settings.load()
    settings.set("ai.api_key", api_key)
    settings.set("ai.model", MODEL)
    settings.set("ai.reask_count", 0)
    settings.set("ai.explanation_language", "en")
    settings.set("ai.budget_action", action)
    settings.set("ai.monthly_budget_usd", budget)
    settings.save()
    return settings


def _answer(text):
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=json.dumps({"explanation": text}))],
        usage=SimpleNamespace(input_tokens=1000, output_tokens=500, cache_read_input_tokens=0,
                              cache_creation_input_tokens=0),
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


class FakeSdk:
    """Gives the queued responses in order, one per call; a call past the queue fails the test."""

    def __init__(self, *responses):
        self.calls = []
        self._responses = list(responses)
        self.messages = SimpleNamespace(stream=self._stream, create=self._create)

    def _next(self, kwargs):
        self.calls.append(kwargs)
        assert self._responses, "unexpected client call"
        return self._responses.pop(0)

    def _stream(self, **kwargs):
        return _FakeStream(self._next(kwargs))

    def _create(self, **kwargs):
        return self._next(kwargs)


def _usage_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]


def _spend_today(conn, cost):
    usage = Usage(input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0)
    spend.record(conn, usage, cost, MODEL, 0, 0, at=datetime.now().astimezone())
    conn.commit()


# ---------------------------------------------------------------------- tests


def test_dossier_engine_facts_only(data_dir):
    """AC-14: only engine facts, from the drill's own stored line; no names, ratings, URL or note."""
    settings = _settings()
    conn = db.connect()
    try:
        drill = _game_with_drill(conn)
        facts = idea.dossier(conn, settings, drill)
    finally:
        conn.close()

    assert set(facts) == {"player_color", "move_number", "fen_before", "best_move", "best_line", "reply",
                          "win_percent_before", "win_percent_drop", "phase", "motifs"}
    assert facts["player_color"] == "white"
    assert facts["move_number"] == 30
    assert facts["fen_before"] == FEN
    assert facts["best_move"] == "Nd4"
    # The drill's stored line from its best move, not the other MultiPV line or the game analysis's line.
    assert facts["best_line"] == ["Nd4", "Kd7", "Kd2"]
    assert facts["reply"] == "Kd7"
    assert facts["win_percent_before"] == 60.0
    assert facts["win_percent_drop"] == 35.0
    assert facts["phase"] in ("opening", "middlegame", "endgame")
    assert facts["motifs"] == ["fork"]
    text = json.dumps(facts)
    for private in ("alice", "1517", "1493", "lichess", "idea0001", NOTE):
        assert private not in text, private


def test_check_against_stored_line(data_dir):
    """AC-14: a move or square outside the position and the drill's line fails the check."""
    settings = _settings()
    conn = db.connect()
    try:
        facts = idea.dossier(conn, settings, _game_with_drill(conn))
    finally:
        conn.close()

    assert idea.check(GROUNDED, facts, "en") == []
    # A king move that is not in the line.
    problems = idea.check("Ke2 is the plan after Nd4.", facts, "en")
    assert problems and any("Ke2" in p for p in problems), problems
    # The game analysis's move, not in the drill's line.
    assert idea.check("The idea is e3 and then a pawn race.", facts, "en")
    # A square neither in the position nor along the line.
    problems = idea.check("Nd4 also watches b5.", facts, "en")
    assert problems and any("b5" in p for p in problems), problems


def test_idea_asked_once_and_kept(data_dir):
    """AC-14, AC-15, AC-18: one call with the dossier and no category, the spend recorded, the text kept;
    the same drill again makes no call."""
    settings = _settings()
    conn = db.connect()
    try:
        drill = _game_with_drill(conn)
        sdk = FakeSdk(_answer(GROUNDED))
        first = idea.idea_one(conn, ClaudeClient(settings, sdk=sdk), settings, drill)
        assert first == {"status": "ok", "text": GROUNDED}
        assert len(sdk.calls) == 1
        sent = json.dumps(sdk.calls[0], default=str)
        schema = sdk.calls[0]["output_config"]["format"]["schema"]
        assert set(schema["properties"]) == {"explanation"}
        assert "Nd4" in sent and "Kd7" in sent
        for private in ("alice", "1517", "lichess", NOTE):
            assert private not in sent, private
        assert _usage_rows(conn) == 1
        assert spend.month_spend(conn, datetime.now().astimezone()) > 0

        again = idea.idea_one(conn, ClaudeClient(settings, sdk=FakeSdk()), settings, drill)
        assert again == first
        assert _usage_rows(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM drill_ideas").fetchone()[0] == 1
    finally:
        conn.close()


def test_failed_check_kept_not_asked_again(data_dir):
    """AC-14: a text naming a move outside the line is stored as failed and never shown or asked again."""
    settings = _settings()
    conn = db.connect()
    try:
        drill = _game_with_drill(conn)
        first = idea.idea_one(conn, ClaudeClient(settings, sdk=FakeSdk(_answer("Ke2 wins the pawn."))),
                              settings, drill)
        assert first["status"] == "failed_check"
        assert not first["text"]
        again = idea.idea_one(conn, ClaudeClient(settings, sdk=FakeSdk()), settings, drill)
        assert again["status"] == "failed_check"
        assert _usage_rows(conn) == 1
    finally:
        conn.close()


def test_idea_status(data_dir):
    """AC-18: no key, or Stop with the budget reached, or no reply in the line: no call is allowed."""
    conn = db.connect()
    try:
        drill = _game_with_drill(conn)
        assert idea.idea_status(conn, _settings(), drill) is None
        assert idea.idea_status(conn, _settings(api_key=""), drill) == "no_key"

        _spend_today(conn, 2.0)
        assert idea.idea_status(conn, _settings(action="stop", budget=1.0), drill) == "budget"
        # Info and Nothing never stop a call.
        assert idea.idea_status(conn, _settings(action="info", budget=1.0), drill) is None
        assert idea.idea_status(conn, _settings(action="nothing", budget=1.0), drill) is None
    finally:
        conn.close()


def test_no_line_without_stored_line(data_dir):
    """AC-18 (M8): a drill without a stored line from its best move has no reply or plan to explain."""
    conn = db.connect()
    try:
        drill = _game_with_drill(conn, lines=(OTHER_LINE, ["e1d2", "e8e7"]))
        assert idea.drill_line(conn, drill) == [BEST_UCI]
        assert idea.idea_status(conn, _settings(), drill) == "no_line"
    finally:
        conn.close()
