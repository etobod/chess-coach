"""Plan 029 M5: the coach review of one plan note.

The Claude client is the real `ClaudeClient` over a fake SDK object (no network),
as in tests/test_ai_explain.py.
"""

import json
import sqlite3
from types import SimpleNamespace

import anthropic
import chess
import httpx
import pytest

from chess_coach import db
from chess_coach.ai import review
from chess_coach.ai.client import AiError, ClaudeClient
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

# ------------------------------------------------------------------- the game
#
# White: king e1, knight g1, pawn e2. Black: king e8, pawns c7 and d5.
# 29. Nf3 (ply 57) c6 (ply 58) 30. e4?? (ply 59, the key moment); the reply is
# 30... dxe4, the engine's best line 30. Nd4 Kd7.
START = "4k3/2p5/8/3p4/8/8/4P3/4K1N1 w - - 0 29"
MOVES = [(57, "white", "g1f3", 55.0, 54.0, None), (58, "black", "c7c6", 46.0, 44.0, None),
         (59, "white", "e2e4", 56.0, 25.0, "blunder")]
PLY = 59
BEST_LINE = ["f3d4", "e8d7"]  # Nd4 Kd7
REPLY_LINE = ["d5e4"]  # dxe4
NOTE = "I wanted to play Ng5 next and go after h7."
GROUNDED = "Your plan with Ng5 forgot dxe4: the pawn on d5 takes, and Nd4 kept it safe."
UNGROUNDED = "Ke2 was the better plan, and the bishop on c4 is lost."


def _facts(game_id):
    board = chess.Board(START)
    plies = []
    for ply, color, uci, before, after, quality in MOVES:
        move = chess.Move.from_uci(uci)
        last = ply == PLY
        plies.append(PlyFacts(
            ply=ply, color=color, san=board.san(move), uci=uci, fen_before=board.fen(), clock_after=None,
            time_spent=8.0, tension=True, eval_before_cp=40, eval_before_mate=None, eval_after_cp=-300 if last else 30,
            eval_after_mate=None, best_move_uci=BEST_LINE[0] if last else None, win_before=before, win_after=after,
            win_drop=before - after, quality=quality, player_color="white", phase="middlegame",
            best_line=list(BEST_LINE) if last else [], reply_line=list(REPLY_LINE) if last else [],
        ))
        board.push(move)
    return GameFacts(game_id=game_id, profile_id=1, color="white", result="loss", player_rating=1517,
                     opponent_rating=1483, url="https://lichess.org/hand0029", time_control="600+5",
                     opening_name="Center Game", plies=plies)


def _insert_game(conn):
    profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, color, result, player_rating, opponent_rating, pgn)"
        " VALUES (?, 'hand0029', 'white', 'loss', 1517, 1483, '')", (profile_id,)).lastrowid
    conn.commit()
    return game_id


def _settings(reask_count=1, trend_plies=3):
    settings = Settings.load()
    settings.set("ai.api_key", "sk-test")
    settings.set("ai.model", "claude-haiku-5-5")
    settings.set("ai.reask_count", reask_count)
    settings.set("notes.trend_plies", trend_plies)
    return settings


# ------------------------------------------------------------- the fake SDK


def _answer(text, category="ignoring_opponent_plan", agrees=False, stop_reason="end_turn"):
    body = (json.dumps({"category": category, "agrees": agrees, "explanation": text})
            if stop_reason == "end_turn" else text)
    return SimpleNamespace(
        stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=body)],
        usage=SimpleNamespace(input_tokens=1000, output_tokens=500, cache_read_input_tokens=0,
                              cache_creation_input_tokens=0),
    )


def _truncated():
    return _answer('{"category": "none", "agrees": true, "explanation": "Your plan', stop_reason="max_tokens")


def _refusal():
    return _answer("", stop_reason="refusal")


class _FakeStream:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        if isinstance(self._response, Exception):
            raise self._response
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._response


class FakeSdk:
    """Gives the queued responses in order, one per call (an exception is raised); a call past them fails."""

    def __init__(self, *responses):
        self.calls = []
        self._responses = list(responses)
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        assert self._responses, "unexpected client call"
        return _FakeStream(self._responses.pop(0))


def _spend_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]


def _reviews(conn, game_id):
    return [tuple(row) for row in conn.execute(
        "SELECT ply, status, category, agrees, text FROM note_reviews WHERE game_id = ? ORDER BY id", (game_id,))]


# ---------------------------------------------------------------------- tests


def test_dossier(data_dir):
    facts = _facts(1)
    settings = _settings(trend_plies=2)
    found = review.dossier(facts, PLY, NOTE, settings)
    board = chess.Board(START)
    board.push_uci("g1f3")
    board.push_uci("c7c6")
    expected_before = board.fen()
    board.push_uci("e2e4")

    # The engine facts of the move.
    assert found["fen_before"] == expected_before
    assert found["fen_after"] == board.fen()
    assert found["played_move"] == "e4"
    assert found["best_move"] == "Nd4"
    assert found["best_line"] == ["Nd4", "Kd7"]
    assert found["reply_line"] == ["dxe4"]
    assert (found["win_percent_before"], found["win_percent_after"]) == (56.0, 25.0)
    assert found["phase"] == "middlegame"
    assert found["key_moment"] == "blunder"
    # The trend: the last `notes.trend_plies` plies up to the move, the player's win% after each.
    assert [(entry["ply"], entry["move"], entry["player_win_percent_after"]) for entry in found["trend"]] == [
        (58, "c6", 56.0), (59, "e4", 25.0)]
    assert len(review.dossier(facts, PLY, NOTE, _settings(trend_plies=3))["trend"]) == 3
    # The note, as written.
    assert found["note"] == NOTE

    # No rating, URL, opening name or result of the game, and no key about ratings.
    text = json.dumps(found, ensure_ascii=False)
    for absent in ("1517", "1483", "lichess.org", "hand0029", "Center Game", "rating", "result"):
        assert absent not in text, absent


def test_check_note_facts(data_dir):
    facts = _facts(1)
    found = review.dossier(facts, PLY, NOTE, _settings(trend_plies=3))

    # A square and a move only the note holds (h7, Ng5) pass; so do the dossier's own.
    assert review.check(GROUNDED, found, "en") == []
    assert review.check("Ng5 aimed at h7.", found, "en") == []
    # Without the note they fail: the note is what makes them known.
    bare = review.dossier(facts, PLY, "I had no plan.", _settings(trend_plies=3))
    problems = review.check("Ng5 aimed at h7.", bare, "en")
    assert any("Ng5" in problem for problem in problems) and any("h7" in problem for problem in problems), problems

    # A trend move (29. Nf3, ply 57) passes; outside the trend it does not.
    assert review.check("After Nf3 you had time.", found, "en") == []
    short = review.dossier(facts, PLY, NOTE, _settings(trend_plies=2))
    assert any("Nf3" in problem for problem in review.check("After Nf3 you had time.", short, "en"))
    # A trend position backs a "piece on square" claim: the c7 pawn stood there before 29... c6.
    assert review.check("The pawn on c7 moved to c6.", found, "en") == []

    # A "piece on square" claim only the note's square holds fails: no knight ever stands on h7.
    problems = review.check("The knight on h7 is trapped.", found, "en")
    assert any("h7" in problem and "knight" in problem.lower() for problem in problems), problems


def test_review_reask_and_store(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        facts = _facts(game_id)

        def run(reask_count, *responses):
            conn.execute("DELETE FROM note_reviews")
            conn.commit()
            before = _spend_rows(conn)
            settings = _settings(reask_count)
            sdk = FakeSdk(*responses)
            review.review_one(conn, ClaudeClient(settings, sdk=sdk), settings, facts, PLY, NOTE, "en")
            return len(sdk.calls), _spend_rows(conn) - before, _reviews(conn, game_id)

        # Ungrounded, then grounded: the second answer is stored ok with its category and agreement.
        assert run(1, _answer(UNGROUNDED), _answer(GROUNDED)) == (
            2, 2, [(PLY, "ok", "ignoring_opponent_plan", 0, GROUNDED)])
        # Ungrounded every time: failed_check, no text.
        calls, spent, stored = run(1, _answer(UNGROUNDED), _answer(UNGROUNDED))
        assert (calls, spent) == (2, 2)
        assert [(status, text) for _, status, _, _, text in stored] == [("failed_check", None)]
        # A refusal: refused, no re-ask.
        calls, spent, stored = run(1, _refusal())
        assert (calls, spent) == (1, 1)
        assert [(status, text) for _, status, _, _, text in stored] == [("refused", None)]
        # A max_tokens stop is asked again, its spend recorded; the second answer is stored ok.
        assert run(1, _truncated(), _answer(GROUNDED, category="none", agrees=True)) == (
            2, 2, [(PLY, "ok", "none", 1, GROUNDED)])
        # An API error: no row, no spend row; the error goes up.
        before = _spend_rows(conn)
        conn.execute("DELETE FROM note_reviews")
        conn.commit()
        settings = _settings(1)
        error = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
        with pytest.raises(AiError):
            review.review_one(conn, ClaudeClient(settings, sdk=FakeSdk(error)), settings, facts, PLY, NOTE, "en")
        assert _reviews(conn, game_id) == []
        assert _spend_rows(conn) == before
    finally:
        conn.close()


def test_review_cache(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        facts = _facts(game_id)
        settings = _settings(1)

        first_sdk = FakeSdk(_answer(GROUNDED))
        first = review.review_one(conn, ClaudeClient(settings, sdk=first_sdk), settings, facts, PLY, NOTE, "en")
        assert len(first_sdk.calls) == 1

        # The same note and facts: no call, the stored review.
        second_sdk = FakeSdk()
        second = review.review_one(conn, ClaudeClient(settings, sdk=second_sdk), settings, facts, PLY, NOTE, "en")
        assert second_sdk.calls == []
        assert (second["status"], second["text"]) == (first["status"], first["text"]) == ("ok", GROUNDED)
        assert _spend_rows(conn) == 1

        # An edited note is a new input: one more call, a second row.
        edited = NOTE + " Then castle."
        third_sdk = FakeSdk(_answer(GROUNDED))
        review.review_one(conn, ClaudeClient(settings, sdk=third_sdk), settings, facts, PLY, edited, "en")
        assert len(third_sdk.calls) == 1
        assert len(_reviews(conn, game_id)) == 2
    finally:
        conn.close()


def test_schema_and_migration(data_dir):
    # The answer's category: only the two plan categories or none.
    answer_schema = review.schema()
    assert sorted(answer_schema["properties"]["category"]["enum"]) == sorted(
        ["aimless_plan", "ignoring_opponent_plan", "none"])
    assert answer_schema["properties"]["agrees"]["type"] == "boolean"
    assert set(answer_schema["required"]) == {"category", "agrees", "explanation"}

    conn = db.connect()
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        game_id = _insert_game(conn)
        insert = ("INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
                  " prompt_version, status, text) VALUES (?, ?, ?, ?, ?, 'en', 'm', 1, ?, ?)")
        conn.execute(insert, ("a", game_id, PLY, "aimless_plan", 0, "ok", "t"))
        conn.execute(insert, ("b", game_id, PLY, None, None, "failed_check", None))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("c", game_id, PLY, "missed_opponent_threat", 1, "ok", "t"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("d", game_id, PLY, "none", 1, "pending", None))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("a", game_id, PLY, "none", 1, "ok", "t"))
        conn.commit()
        assert len(_reviews(conn, game_id)) == 2
        # The rows go with their game.
        conn.execute("DELETE FROM games WHERE id = ?", (game_id,))
        conn.commit()
        assert _reviews(conn, game_id) == []
    finally:
        conn.close()
