import io
import json
import sys
from pathlib import Path

import chess.pgn
import httpx

from chess_coach import analysis
from chess_coach import db as db_module
from chess_coach.engine.evaluate import Evaluator
from chess_coach.settings import Settings
from chess_coach.sources import http, lichess

# The import and analysis path follows tests/test_lenses.py::test_analysis_writes_mistakes:
# the game reaches the database through the Lichess import with an
# `httpx.MockTransport`, the fake engine is started through `engine.path`, and
# `analysis.analyze_game(game_id, evaluator, settings, conn)` analyses it.
# `mistakes` rows carry `game_id`, `ply` (1-based: 3...Qg5 is ply 6), `category`
# and `details_json` with `reply_line`, a list of UCI moves.

USERNAME = "alice"
OPPONENT = "zed"
SEED_GAME_ID = "blund002"  # black_blunder_game.pgn: alice is Black
QG5_PLY = 6
REPLY_FIRST = "f3g5"

_SEED_SCORES = json.loads(
    (Path(__file__).parent / "fixtures" / "seed_scores.json").read_text(encoding="utf-8")
)


# ---------------------------------------------------------------- fake engine


def _fen_key(board):
    return " ".join(board.fen().split()[:4])


def _install_fake_engine(tmp_path, fixtures_dir, scores):
    """Write the score table and a wrapper script; return the wrapper path."""
    folder = tmp_path / "fake_engine"
    folder.mkdir(parents=True, exist_ok=True)
    scores_file = folder / "scores.json"
    scores_file.write_text(json.dumps(scores), encoding="utf-8")
    count_file = folder / "go_count.txt"
    script = fixtures_dir / "fake_engine.py"
    if sys.platform == "win32":
        wrapper = folder / "fake_engine.bat"
        wrapper.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "{script}" --count "{count_file}" --scores "{scores_file}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = folder / "fake_engine.sh"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'exec "{sys.executable}" "{script}" --count "{count_file}" --scores "{scores_file}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrapper


def _read_pgn(fixtures_dir, name):
    return (fixtures_dir / name).read_text(encoding="utf-8")


def _scores(fixtures_dir, name):
    """The fake-engine table for a fixture game, from seed_scores.json."""
    game = chess.pgn.read_game(io.StringIO(_read_pgn(fixtures_dir, name)))
    entry = _SEED_SCORES[name]
    board = game.board()
    moves = list(game.mainline_moves())
    assert len(entry["lines"]) == len(moves)
    table = {}
    for move, lines in zip(moves, entry["lines"]):
        table[_fen_key(board)] = lines
        board.push(move)
    table[_fen_key(board)] = entry["final"]
    return table


# --------------------------------------------------------- importing the game


def _lichess_black_game(fixtures_dir):
    pgn = _read_pgn(fixtures_dir, "black_blunder_game.pgn")
    created_at = 1795200000000
    return {
        "id": SEED_GAME_ID,
        "rated": True,
        "variant": "standard",
        "speed": "rapid",
        "perf": "rapid",
        "createdAt": created_at,
        "lastMoveAt": created_at + 600000,
        "status": "resign",
        "winner": "white",
        "players": {
            "white": {"user": {"name": OPPONENT, "id": OPPONENT}, "rating": 1500},
            "black": {"user": {"name": USERNAME, "id": USERNAME}, "rating": 1500},
        },
        "clock": {"initial": 600, "increment": 5, "totalTime": 800},
        "pgn": pgn.strip() + "\n\n\n",
    }


def _fake_lichess(games):
    def handler(request):
        if not request.url.path.startswith(f"/api/games/user/{USERNAME}"):
            return httpx.Response(404)
        params = request.url.params
        selected = list(games)
        perf = params.get("perfType")
        if perf:
            selected = [g for g in selected if g["perf"] in perf.split(",")]
        if params.get("since") is not None:
            selected = [g for g in selected if g["createdAt"] >= int(params["since"])]
        if params.get("until") is not None:
            selected = [g for g in selected if g["createdAt"] <= int(params["until"])]
        selected.sort(key=lambda g: g["createdAt"], reverse=True)
        if params.get("max") is not None:
            selected = selected[: int(params["max"])]
        body = "".join(json.dumps(g) + "\n" for g in selected)
        return httpx.Response(200, text=body, headers={"Content-Type": "application/x-ndjson"})

    return handler


def _setup(tmp_path, fixtures_dir, scores, games):
    """Settings with the fake engine, saved; a profile with the games imported."""
    wrapper = _install_fake_engine(tmp_path, fixtures_dir, scores)
    settings = Settings.load()
    settings.set("engine.path", str(wrapper))
    settings.set("import.time_classes", ["rapid"])
    settings.set("import.max_games", 0)
    settings.save()

    conn = db_module.connect()
    try:
        cursor = conn.execute(
            "INSERT INTO profiles (source, username) VALUES ('lichess', ?)", (USERNAME,)
        )
        conn.commit()
        profile = {"id": cursor.lastrowid, "source": "lichess", "username": USERNAME}
        client = http.PoliteClient(
            settings,
            conn,
            transport=httpx.MockTransport(_fake_lichess(games)),
            sleep=lambda seconds: None,
        )
        lichess.import_games(profile, conn, client, settings)
    finally:
        conn.close()
    return settings


def _game_id(conn, source_game_id):
    row = conn.execute(
        "SELECT id FROM games WHERE source_game_id = ?", (source_game_id,)
    ).fetchone()
    assert row is not None, f"game {source_game_id} was not imported"
    return row[0]


def _analyze_game(source_game_id, settings):
    conn = db_module.connect()
    evaluator = Evaluator(settings, conn)
    try:
        analysis.analyze_game(_game_id(conn, source_game_id), evaluator, settings, conn)
    finally:
        close = getattr(evaluator, "close", None)
        if callable(close):
            close()
        conn.close()


# ---------------------------------------------------------------------- tests


def test_seed_blunder_category(data_dir, tmp_path, fixtures_dir):
    scores = _scores(fixtures_dir, "black_blunder_game.pgn")
    settings = _setup(tmp_path, fixtures_dir, scores, [_lichess_black_game(fixtures_dir)])

    _analyze_game(SEED_GAME_ID, settings)

    conn = db_module.connect()
    try:
        game_id = _game_id(conn, SEED_GAME_ID)
        rows = conn.execute(
            "SELECT category, details_json FROM mistakes WHERE game_id = ? AND ply = ?",
            (game_id, QG5_PLY),
        ).fetchall()
    finally:
        conn.close()

    # 3...Qg5 is the player's blunder; the engine's reply 4. Nxg5 wins the queen.
    assert len(rows) == 1, rows
    category, details_json = rows[0]
    assert category == "missed_opponent_threat"
    details = json.loads(details_json)
    assert details["reply_line"][:1] == [REPLY_FIRST], details["reply_line"]


# ------------------------------------------------------- hand-made facts (K1-K4)

from chess_coach.lenses import tactics as _tactics
from chess_coach.lenses.facts import GameFacts as _GameFacts
from chess_coach.lenses.facts import PlyFacts as _PlyFacts
from chess_coach.settings import Settings as _Settings


def _ply(ply, color, fen, uci, quality=None, win_drop=None, time_spent=None, tension=False, reply_line=(),
         tablebase_after=None, tablebase_before=None, eval_after_mate=None, player="white"):
    return _PlyFacts(
        ply=ply, color=color, san=uci, uci=uci, fen_before=fen, clock_after=None, time_spent=time_spent,
        tension=tension, eval_before_cp=0, eval_before_mate=None,
        eval_after_cp=None if eval_after_mate is not None else 0, eval_after_mate=eval_after_mate,
        best_move_uci=None, win_before=60.0, win_after=None if win_drop is None else 60.0 - win_drop,
        win_drop=win_drop, quality=quality, player_color=player, phase="middlegame",
        best_line=[], reply_line=list(reply_line), tablebase_after=tablebase_after,
        tablebase_before=tablebase_before,
    )


def _game(*plies, color="white"):
    return _GameFacts(game_id=1, profile_id=1, color=color, result="loss", player_rating=1500,
                      opponent_rating=1500, plies=list(plies))


def _categories(facts, settings, ply):
    return [c.category for c in _tactics.analyze(facts, settings) if c.ply == ply]


QUIET = "4k3/8/8/8/8/8/8/R3K3 w - - 0 30"
# White's knight goes to e4, where the d5 pawn takes it.
HANGING = "4k3/8/8/3p4/8/8/3N4/4K3 w - - 0 30"
# White's knight takes the d5 knight; the e6 pawn takes back.
TRADE = "4k3/8/4p3/3n4/8/2N5/8/4K3 w - - 0 30"
# After a quiet king move, Black takes the c3 knight and the b2 pawn takes back.
EQUAL_REPLY = "4k3/8/8/3n4/8/2N5/1P6/4K3 w - - 0 30"
# The rook leaves the back rank; Re1 mates.
BACK_RANK = "4r1k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 30"


def test_hasty_move():
    settings = _Settings()

    def hasty(**kwargs):
        defaults = {"quality": "blunder", "win_drop": 35.0, "time_spent": 4.0, "tension": True}
        defaults.update(kwargs)
        return "hasty_move" in _categories(_game(_ply(59, "white", QUIET, "a1a7", **defaults)), settings, 59)

    assert hasty()
    assert not hasty(time_spent=30.0)
    assert not hasty(tension=False)
    assert not hasty(time_spent=None)
    assert not hasty(quality="mistake", win_drop=25.0)


def test_missed_threat():
    settings = _Settings()

    def threat(fen, uci, reply, **kwargs):
        ply = _ply(59, "white", fen, uci, quality="blunder", win_drop=35.0, reply_line=reply, **kwargs)
        return "missed_opponent_threat" in _categories(_game(ply), settings, 59)

    # A knight lost within 4 plies of the reply line.
    assert threat(HANGING, "d2e4", ["e8d7", "e1d1", "d5e4"])
    # The player starts a trade that the reply line finishes evenly.
    assert not threat(TRADE, "c3d5", ["e6d5"])
    # The reply line only trades equal material.
    assert not threat(EQUAL_REPLY, "e1e2", ["d5c3", "b2c3"])
    # The reply line mates.
    assert threat(BACK_RANK, "d1d7", ["e8e1"], eval_after_mate=-1)
    # A move into a tablebase loss, from a position that was not lost.
    assert threat(QUIET, "e1e2", [], tablebase_after="loss", tablebase_before="draw")
    assert not threat(QUIET, "e1e2", [], tablebase_after="loss", tablebase_before="loss")


def test_missed_own_chance():
    settings = _Settings()
    # Black's previous move gave something away; White's reply gives part of it back.
    before = "4k3/8/8/8/8/8/8/R3K3 b - - 0 30"

    def own_chance(opponent_quality, opponent_drop, settings=settings):
        facts = _game(
            _ply(60, "black", before, "e8d8", quality=opponent_quality, win_drop=opponent_drop),
            _ply(61, "white", "3k4/8/8/8/8/8/8/R3K3 w - - 0 31", "a1a2", quality="mistake", win_drop=25.0),
        )
        return "missed_own_chance" in _categories(facts, settings, 61)

    assert own_chance("blunder", 40.0)
    assert not own_chance("inaccuracy", 15.0)
    shared = _Settings()
    shared.set("lenses.own_chance_share", 0.7)
    assert not own_chance("blunder", 40.0, shared)
    loose = _Settings()
    loose.set("lenses.opponent_min_quality", "inaccuracy")
    assert own_chance("inaccuracy", 15.0, loose)


def test_threat_settings():
    def threat(settings, fen, uci, reply):
        ply = _ply(59, "white", fen, uci, quality="blunder", win_drop=35.0, reply_line=reply)
        return "missed_opponent_threat" in _categories(_game(ply), settings, 59)

    short = _Settings()
    short.set("lenses.threat_pv_plies", 2)
    # The knight falls on the third ply of the reply line: beyond 2 plies.
    assert not threat(short, HANGING, "d2e4", ["e8d7", "e1d1", "d5e4"])
    assert threat(short, HANGING, "d2e4", ["d5e4"])

    large = _Settings()
    large.set("lenses.threat_material_pawns", 4)
    # A knight for a pawn is 3 pawns net: below 4.
    assert not threat(large, HANGING, "d2e4", ["d5e4"])
    large.set("lenses.threat_material_pawns", 3)
    assert threat(large, HANGING, "d2e4", ["d5e4"])
