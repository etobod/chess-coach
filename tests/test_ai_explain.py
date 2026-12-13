"""Plan 025 M3: the dossier, the grounding check and one explanation.

The Claude client is the real `ClaudeClient` over a fake SDK object (no network),
as in tests/test_ai_client.py.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import chess
import pytest

from chess_coach import db, i18n
from chess_coach.ai import explain
from chess_coach.ai.client import ClaudeClient
from chess_coach.lenses import dictionary
from chess_coach.lenses.facts import GameFacts, PlyFacts, build_facts
from chess_coach.settings import Settings

# API assumptions kept in one place (the plan names the functions, not every type):
# - `explain.dossier(facts, ply, row)` takes a `GameFacts`, the ply number and the
#   mistakes row as read by `SELECT * FROM mistakes` on a `db.connect()` connection;
# - `explain.check(text, dossier, language)` returns a list of problem strings,
#   each naming the offending token;
# - `explain.explain_one(conn, client, settings, facts, row, language)` stores its
#   result in the `explanations` table and returns the stored row, whose fields
#   read as `row["status"]` and `row["text"]`;
# - every client call adds one `ai_usage` row.

# ------------------------------------------------------------------- the game
#
# White: king e1, pawn e2, knight f3. Black: king e8, pawn d5. Move 30, ply 59.
# The player (White) plays 30. e4?, the reply is 30... dxe4; the engine's best
# line is 30. Nd4 Kd7.
# Squares in the dossier: e8, d5, f3, e2, e1 (before), e4 (after), d4, d7 (lines).
FEN_BEFORE = "4k3/8/8/3p4/8/5N2/4P3/4K3 w - - 0 30"
PLY = 59
PLAYED_UCI = "e2e4"
BEST_LINE = ["f3d4", "e8d7"]  # Nd4 Kd7
REPLY_LINE = ["d5e4"]  # dxe4
CATEGORY = "missed_opponent_threat"

GROUNDED_EN = (
    "After e4 the pawn on d5 takes with dxe4, and the knight on f3 cannot help. "
    "Nd4 was the better move."
)
GROUNDED_PL = (
    "Po e4 pion na d5 bije dxe4, a skoczek na f3 nie pomaga. "
    "Lepszy był ruch Nd4."
)
UNGROUNDED_EN = "Ke2 was the better move, and the knight on e4 is lost."


def _facts(game_id):
    board = chess.Board(FEN_BEFORE)
    ply = PlyFacts(
        ply=PLY, color="white", san=board.san(chess.Move.from_uci(PLAYED_UCI)), uci=PLAYED_UCI,
        fen_before=FEN_BEFORE, clock_after=None, time_spent=12.0, tension=True,
        eval_before_cp=40, eval_before_mate=None, eval_after_cp=-300, eval_after_mate=None,
        best_move_uci=BEST_LINE[0], win_before=60.0, win_after=25.0, win_drop=35.0,
        quality="blunder", player_color="white", phase="middlegame",
        best_line=list(BEST_LINE), reply_line=list(REPLY_LINE),
        tablebase_after=None, tablebase_before=None,
    )
    return GameFacts(game_id=game_id, profile_id=1, color="white", result="loss", player_rating=1500,
                     opponent_rating=1480, url="https://lichess.org/hand0001", time_control="600+5",
                     opening_name=None, plies=[ply])


def _insert_game(conn):
    profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, color, result, player_rating, opponent_rating, pgn)"
        " VALUES (?, 'hand0001', 'white', 'loss', 1500, 1480, '')",
        (profile_id,),
    ).lastrowid
    details = {
        "win_drop": 35.0, "phase": "middlegame", "player_rating": 1500, "opponent_rating": 1480,
        "best_line": list(BEST_LINE), "reply_line": list(REPLY_LINE),
    }
    conn.execute(
        "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
        " VALUES (?, ?, 'tactics', ?, 'blunder', ?)",
        (game_id, PLY, CATEGORY, json.dumps(details)),
    )
    conn.commit()
    return game_id


def _row(conn, game_id):
    return conn.execute("SELECT * FROM mistakes WHERE game_id = ? AND ply = ?", (game_id, PLY)).fetchone()


# ------------------------------------------------------------- the fake SDK


def _answer(text, stop_reason="end_turn"):
    """A hand-made stand-in for an SDK `Message` holding the JSON answer."""
    body = json.dumps({"category": CATEGORY, "explanation": text}) if stop_reason == "end_turn" else text
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=body)],
        usage=SimpleNamespace(
            input_tokens=1000, output_tokens=500, cache_read_input_tokens=0, cache_creation_input_tokens=0,
        ),
    )


def _truncated():
    return _answer('{"category": "missed_opponent_threat", "explanation": "After e4 the pa', "max_tokens")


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


def _settings(reask_count=1):
    settings = Settings.load()
    settings.set("ai.api_key", "sk-test")
    settings.set("ai.model", "claude-haiku-5-5")
    settings.set("ai.reask_count", reask_count)
    return settings


def _spend_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]


def _stored(conn, game_id):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT status, text FROM explanations WHERE game_id = ? AND ply = ?", (game_id, PLY)
        ).fetchall()
    ]


# ---------------------------------------------------------------------- tests


def test_grounding_check(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        dossier = explain.dossier(_facts(game_id), PLY, _row(conn, game_id))
    finally:
        conn.close()

    # Only dossier facts: no problems, in English and in Polish.
    assert explain.check(GROUNDED_EN, dossier, "en") == []
    assert explain.check(GROUNDED_PL, dossier, "pl") == []

    # A square absent from the dossier.
    problems = explain.check("Nd4 also covers b5.", dossier, "en")
    assert problems and any("b5" in p for p in problems), problems

    # A move absent from the dossier (its squares, e1 and e2, are in it).
    problems = explain.check("Ke2 was the better move.", dossier, "en")
    assert problems and any("Ke2" in p for p in problems), problems

    # A "knight on e4" claim: e4 is in the dossier, but no knight stands there.
    problems = explain.check("The knight on e4 is lost.", dossier, "en")
    assert problems and any("e4" in p and "knight" in p.lower() for p in problems), problems

    # A Polish move with a Polish piece letter, absent from the dossier.
    problems = explain.check("Lepszy był ruch Sf3.", dossier, "pl")
    assert problems and any("Sf3" in p for p in problems), problems


def test_reask_then_store(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        facts = _facts(game_id)

        def run(reask_count, *responses):
            conn.execute("DELETE FROM explanations")
            conn.commit()
            before = _spend_rows(conn)
            sdk = FakeSdk(*responses)
            client = ClaudeClient(_settings(reask_count), sdk=sdk)
            explain.explain_one(conn, client, _settings(reask_count), facts, _row(conn, game_id), "en")
            return len(sdk.calls), _spend_rows(conn) - before, _stored(conn, game_id)

        # Ungrounded, then grounded: the second text is stored ok; two calls, two spend rows.
        assert run(1, _answer(UNGROUNDED_EN), _answer(GROUNDED_EN)) == (2, 2, [("ok", GROUNDED_EN)])

        # No re-ask allowed: failed_check after one call.
        calls, spent, stored = run(0, _answer(UNGROUNDED_EN), _answer(GROUNDED_EN))
        assert (calls, spent) == (1, 1)
        assert [status for status, _ in stored] == ["failed_check"]

        # A truncated first answer uses the re-ask; the grounded second one is stored ok.
        assert run(1, _truncated(), _answer(GROUNDED_EN)) == (2, 2, [("ok", GROUNDED_EN)])

        # A truncated last answer: failed_check, each call with its spend row.
        calls, spent, stored = run(1, _answer(UNGROUNDED_EN), _truncated())
        assert (calls, spent) == (2, 2)
        assert [status for status, _ in stored] == ["failed_check"]
    finally:
        conn.close()


def test_cache_hit_no_call(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        facts = _facts(game_id)
        settings = _settings(1)

        first_sdk = FakeSdk(_answer(GROUNDED_EN))
        first = explain.explain_one(
            conn, ClaudeClient(settings, sdk=first_sdk), settings, facts, _row(conn, game_id), "en")
        assert len(first_sdk.calls) == 1
        assert _spend_rows(conn) == 1

        second_sdk = FakeSdk()
        second = explain.explain_one(
            conn, ClaudeClient(settings, sdk=second_sdk), settings, facts, _row(conn, game_id), "en")

        assert second_sdk.calls == []
        assert _spend_rows(conn) == 1
        assert _stored(conn, game_id) == [("ok", GROUNDED_EN)]
        assert (second["status"], second["text"]) == ("ok", GROUNDED_EN)
        assert (second["status"], second["text"]) == (first["status"], first["text"])
    finally:
        conn.close()


# ------------------------------------------------- dossier, hash and schema (K1, K2, K6)

_SEED_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"
# black_blunder_game.pgn of the seed: the player is Black and 3...Qg5 (ply 6) is a blunder.
_QG5_PLY = 6


@pytest.fixture(scope="module")
def _seeded_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed") / "ui-game"
    folder.mkdir()
    run = subprocess.run([sys.executable, "-B", str(_SEED_SCRIPT), str(folder)], capture_output=True, text=True,
                          timeout=300)
    assert run.returncode == 0, run.stderr
    return folder


@pytest.fixture
def _seeded(_seeded_template, tmp_path, monkeypatch):
    folder = tmp_path / "data"
    shutil.copytree(_seeded_template, folder)
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    return folder


def _qg5(conn):
    """(facts, mistakes row) of the player's 3...Qg5 in the seeded black_blunder_game.pgn."""
    game_id, engine_key = conn.execute(
        "SELECT id, analysis_engine_key FROM games WHERE source_game_id LIKE '%blund002%'").fetchone()
    row = conn.execute("SELECT ply, lens, category, severity, details_json FROM mistakes WHERE game_id = ? AND ply = ?",
                       (game_id, _QG5_PLY)).fetchone()
    assert row is not None, "the seeded game has no mistakes row for 3...Qg5"
    facts = build_facts(conn, game_id, Settings.load(), engine_key)
    mistake = {"ply": row[0], "lens": row[1], "category": row[2], "severity": row[3], "details": json.loads(row[4])}
    return facts, mistake


def _san_line(fen, ucis):
    board = chess.Board(fen)
    line = []
    for uci in ucis:
        move = chess.Move.from_uci(uci)
        line.append(board.san(move))
        board.push(move)
    return line


def _strings(value):
    """Every string inside a JSON-like value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def test_dossier_facts_only(_seeded):
    conn = db.connect()
    try:
        facts, mistake = _qg5(conn)
        url, opponent = conn.execute(
            "SELECT url, opponent_name FROM games WHERE id = ?", (facts.game_id,)).fetchone()
        username = conn.execute("SELECT username FROM profiles").fetchone()[0]
    finally:
        conn.close()
    ply = facts.by_ply()[_QG5_PLY]
    dossier = explain.dossier(facts, _QG5_PLY, mistake)
    texts = list(_strings(dossier))

    board = chess.Board(ply.fen_before)
    after = ply.board_after()
    assert ply.fen_before in texts
    assert after.fen() in texts
    assert board.san(chess.Move.from_uci(ply.uci)) in texts
    best = _san_line(ply.fen_before, ply.best_line)
    reply = _san_line(after.fen(), ply.reply_line)
    assert best and reply, "the seeded position has engine lines"
    # The lines appear whole and in order, in SAN.
    assert any(isinstance(value, list) and value == best for value in _lists(dossier))
    assert any(isinstance(value, list) and value == reply for value in _lists(dossier))
    assert mistake["category"] in texts
    assert i18n.t(f"category.{mistake['category']}", "en") in texts
    for forbidden in (url, opponent, username, "lichess.org"):
        assert forbidden and not any(forbidden in text for text in texts), forbidden


def _lists(value):
    if isinstance(value, list):
        yield value
        for item in value:
            yield from _lists(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _lists(item)


def test_input_hash(_seeded):
    conn = db.connect()
    try:
        facts, mistake = _qg5(conn)
    finally:
        conn.close()
    dossier = explain.dossier(facts, _QG5_PLY, mistake)
    version = explain.PROMPT_VERSION
    first = explain.input_hash(dossier, version, "claude-opus-5-5", "en")
    assert first == explain.input_hash(json.loads(json.dumps(dossier)), version, "claude-opus-5-5", "en")
    assert len(first) == 64 and int(first, 16) >= 0

    ply = facts.by_ply()[_QG5_PLY]
    # Another legal first move of the best line, so its SAN differs too.
    ply.best_line = ["h7h6"] if ply.best_line[:1] != ["h7h6"] else ["a7a6"]
    changed_line = explain.dossier(facts, _QG5_PLY, mistake)
    changed_category = explain.dossier(facts, _QG5_PLY, {**mistake, "category": "other_middlegame"})
    variants = {
        "line": explain.input_hash(changed_line, version, "claude-opus-5-5", "en"),
        "category": explain.input_hash(changed_category, version, "claude-opus-5-5", "en"),
        "language": explain.input_hash(dossier, version, "claude-opus-5-5", "pl"),
        "model": explain.input_hash(dossier, version, "claude-haiku-5-5", "en"),
        "version": explain.input_hash(dossier, version + 1, "claude-opus-5-5", "en"),
    }
    assert first not in variants.values()
    assert len(set(variants.values())) == len(variants)


def test_schema_fixes_category(_seeded):
    conn = db.connect()
    try:
        facts, mistake = _qg5(conn)
    finally:
        conn.close()
    category = mistake["category"]
    schema = explain.schema(category)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["category"]["enum"] == [category]
    assert schema["properties"]["explanation"]["type"] == "string"
    assert sorted(schema["required"]) == ["category", "explanation"]
    assert set(dictionary.CATEGORIES) - {category}, "other categories exist"


def test_check_follows_lines_and_repertoire(data_dir):
    """M3 code-review fixes: a piece on a square of the engine lines, and a repertoire move, are dossier facts."""
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        dossier = explain.dossier(_facts(game_id), PLY, _row(conn, game_id))
        repertoire_row = {"ply": PLY, "category": "left_repertoire",
                          "details": {"repertoire_moves": ["Nh4"]}}
        left = explain.dossier(_facts(game_id), PLY, repertoire_row)
    finally:
        conn.close()

    # The best line Nd4 Kd7 puts a knight on d4 and the king on d7.
    assert explain.check("After Nd4 the knight on d4 covers e2, and the king on d7 follows.", dossier, "en") == []
    problems = explain.check("The knight on d5 is strong.", dossier, "en")
    assert any("d5" in p and "knight" in p.lower() for p in problems), problems

    # A repertoire move of the lens details, its square and the piece it puts there.
    assert explain.check("Your repertoire move was Nh4, the knight on h4.", left, "en") == []
    assert any("Nh4" in p for p in explain.check("Your repertoire move was Nh4.", dossier, "en"))


# ------------------------------------------------- plan 060: motif tags stay out of the dossier (AC-06)


def _add_motifs(conn, game_id):
    """Give the row motif tags, the way plan 060's lenses write them."""
    details = json.loads(conn.execute("SELECT details_json FROM mistakes WHERE game_id = ? AND ply = ?",
                                      (game_id, PLY)).fetchone()[0])
    details["motifs"] = {"missed": ["fork"], "allowed": ["mate", "pin"]}
    conn.execute("UPDATE mistakes SET details_json = ? WHERE game_id = ? AND ply = ?",
                 (json.dumps(details), game_id, PLY))
    conn.commit()


def test_motifs_keep_dossier_and_hash(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        facts = _facts(game_id)
        plain = explain.dossier(facts, PLY, _row(conn, game_id))
        _add_motifs(conn, game_id)
        tagged = explain.dossier(facts, PLY, _row(conn, game_id))
    finally:
        conn.close()

    assert tagged == plain
    for language in ("en", "pl"):
        assert (explain.input_hash(tagged, explain.PROMPT_VERSION, "claude-haiku-5-5", language)
                == explain.input_hash(plain, explain.PROMPT_VERSION, "claude-haiku-5-5", language))


def test_motifs_keep_cached_explanation(data_dir):
    conn = db.connect()
    try:
        game_id = _insert_game(conn)
        facts = _facts(game_id)
        settings = _settings(1)
        first_sdk = FakeSdk(_answer(GROUNDED_EN))
        explain.explain_one(conn, ClaudeClient(settings, sdk=first_sdk), settings, facts, _row(conn, game_id), "en")
        assert len(first_sdk.calls) == 1

        _add_motifs(conn, game_id)
        second_sdk = FakeSdk()
        second = explain.explain_one(
            conn, ClaudeClient(settings, sdk=second_sdk), settings, facts, _row(conn, game_id), "en")

        assert second_sdk.calls == []
        assert _spend_rows(conn) == 1
        assert (second["status"], second["text"]) == ("ok", GROUNDED_EN)
    finally:
        conn.close()
