"""Fill a data folder with two analysed fixture games, for the UI checks.

Usage: python -B tools/seed_ui_data.py <folder>

The folder is emptied first. It gets one Lichess profile with the fixture games
`blunder_game.pgn` and `mate_game.pgn`, analysed with the fake engine of
`tests/fixtures/fake_engine.py` and the score tables of
`tests/fixtures/seed_scores.json`, so no network and no Stockfish are needed.
The settings turn off the sync on start and the welcome screen. A White
repertoire (`WHITE_REPERTOIRE`) is stored before the analysis, so the games have
repertoire exits, and the opening tree keeps nodes of a single game. The player's
first flagged move with a mistakes row gets one stored `ok` explanation under its
real cache key, and one Claude call of the current month is recorded in
`ai_usage`. The third game's largest-swing key moment gets a plan note with one
stored `ok` coach review under its real cache key; no network is used.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import chess.pgn

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
USERNAME = "alice"
# The fixture games, with what their PGN headers do not say. Each is played `days_ago` days before the
# seed runs, at PLAYED_HOUR UTC: inside the dashboard window, one per Monday-started week.
GAMES = (
    {"file": "blunder_game.pgn", "days_ago": 15, "eco": "C50", "opening": "Italian Game",
     "player_rating": 1500, "opponent_rating": 1460, "termination": "resign"},
    {"file": "mate_game.pgn", "days_ago": 8, "eco": "C23", "opening": "Bishop's Opening",
     "player_rating": 1508, "opponent_rating": 1622, "termination": "mate"},
    {"file": "black_blunder_game.pgn", "days_ago": 1, "eco": "C50", "opening": "Italian Game",
     "player_rating": 1504, "opponent_rating": 1480, "termination": "resign"},
)
# `mate_game.pgn` leaves it by the player's 2.Bc4, `blunder_game.pgn` by the opponent's 3...Qg5.
PLAYED_HOUR = 18
WHITE_REPERTOIRE = "1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5 *\n"


def played_at(days_ago: int) -> str:
    """The ISO time `days_ago` days before today (UTC), at PLAYED_HOUR."""
    day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
    return f"{day.isoformat()}T{PLAYED_HOUR:02d}:00:00Z"


def fen_key(board: chess.Board) -> str:
    return " ".join(board.fen().split()[:4])


def score_table(scores: dict) -> dict[str, list]:
    """The fake engine's table: each position of the fixture games mapped to its lines."""
    table: dict[str, list] = {}
    for name, entry in scores.items():
        game = chess.pgn.read_game(io.StringIO((FIXTURES / name).read_text(encoding="utf-8")))
        board = game.board()
        moves = list(game.mainline_moves())
        if len(moves) != len(entry["lines"]):
            raise ValueError(f"{name}: {len(moves)} moves but {len(entry['lines'])} score lines")
        for move, lines in zip(moves, entry["lines"]):
            table[fen_key(board)] = lines
            board.push(move)
        if entry.get("final"):
            table[fen_key(board)] = entry["final"]
    return table


def write_engine(folder: Path, table: dict) -> Path:
    """A wrapper that starts the fake engine with this Python and the score table."""
    engine_dir = folder / "fake_engine"
    engine_dir.mkdir(parents=True, exist_ok=True)
    scores_file = engine_dir / "scores.json"
    scores_file.write_text(json.dumps(table), encoding="utf-8")
    count_file = engine_dir / "go_count.txt"
    script = FIXTURES / "fake_engine.py"
    if sys.platform == "win32":
        wrapper = engine_dir / "fake_engine.bat"
        wrapper.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "{script}" --count "{count_file}" --scores "{scores_file}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = engine_dir / "fake_engine.sh"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'exec "{sys.executable}" "{script}" --count "{count_file}" --scores "{scores_file}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrapper

# The stored explanation of the player's 3...Qg5 in `black_blunder_game.pgn`, per explanation language.
EXPLANATION = {
    "en": "Qg5 puts the queen on g5, where the knight on f3 attacks it: White answers Nxg5 and wins the queen"
          " for nothing. Before you move a piece, look at what the opponent's pieces already hit. Nf6 develops"
          " a piece and keeps the queen safe.",
    "pl": "Po Qg5 hetman stoi na g5, a skoczek z f3 go atakuje: białe grają Nxg5 i zdobywają hetmana za darmo."
          " Zanim postawisz figurę, sprawdź, co już biją figury przeciwnika. Lepsze było Nf6: rozwój figury"
          " i hetman w bezpiecznym miejscu.",
}


def store_explanation(conn, settings) -> None:
    """One `ok` explanation, under the real cache key of the first flagged player move with a mistakes row."""
    from chess_coach.ai import explain
    from chess_coach.lenses.facts import build_facts

    row = conn.execute(
        "SELECT m.id, m.game_id, m.ply, m.lens, m.category, m.severity, m.details_json, g.analysis_engine_key"
        " FROM mistakes m JOIN games g ON g.id = m.game_id"
        " JOIN moves mv ON mv.game_id = m.game_id AND mv.ply = m.ply"
        " WHERE mv.quality IS NOT NULL AND m.category IS NOT NULL ORDER BY g.id, m.ply, m.id"
    ).fetchone()
    facts = build_facts(conn, row[1], settings, row[7])
    model, language = settings.get("ai.model"), explain.language(settings)
    key = explain.input_hash(explain.dossier(facts, row[2], row[:7]), explain.PROMPT_VERSION, model, language)
    conn.execute(
        "INSERT INTO explanations (input_hash, game_id, ply, category, language, model, prompt_version, status, text)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 'ok', ?)",
        (key, row[1], row[2], row[4], language, model, explain.PROMPT_VERSION, EXPLANATION[language]),
    )
    conn.commit()


def record_spend(conn, settings) -> None:
    """One Claude call of this month in `ai_usage`, priced like the stored explanation, so the spend line has data."""
    from chess_coach.ai import models, spend
    from chess_coach.ai.client import Usage

    model = settings.get("ai.model")
    usage = Usage(input_tokens=1200, output_tokens=900, cache_read_tokens=0, cache_write_tokens=0)
    cost = models.cost_usd(model, usage.input_tokens, usage.output_tokens)
    game_id, ply = conn.execute("SELECT game_id, ply FROM explanations ORDER BY id").fetchone()
    spend.record(conn, usage, cost, model, game_id, ply)
    conn.commit()


NOTE = "I wanted to trade the light-squared bishops and push the h-pawn before castling."


def store_note(conn, settings) -> None:
    """One plan note, on the largest-swing key moment of the third game (the player as Black)."""
    from chess_coach import notes

    game_id = conn.execute("SELECT id FROM games ORDER BY id LIMIT 1 OFFSET 2").fetchone()[0]
    swings = [moment for moment in notes.game_key_moments(conn, game_id, settings) if moment["win_drop"] is not None]
    moment = max(swings, key=lambda found: found["win_drop"])
    notes.save_note(conn, game_id, moment["ply"], NOTE, settings)


# The coach review of the seeded note, per explanation language; it names only the dossier's moves and pieces.
REVIEW = {
    "en": "Your plan skipped what the knight on f3 already hits: after Qg5 White answers Nxg5 and wins the queen."
          " Nf6 first develops and keeps the queen safe, so the bishop trade and the h-pawn push can wait.",
    "pl": "Twój plan pominął to, co skoczek na f3 już atakuje: po Qg5 białe grają Nxg5 i zdobywają hetmana."
          " Nf6 najpierw rozwija figurę i chroni hetmana, a wymiana gońców i marsz piona h mogą poczekać.",
}


def store_review(conn, settings) -> None:
    """One `ok` coach review of the seeded note, under its real cache key."""
    from chess_coach import notes
    from chess_coach.ai import explain, review
    from chess_coach.lenses.facts import build_facts

    game_id, ply, text = conn.execute("SELECT game_id, ply, text FROM notes ORDER BY game_id, ply").fetchone()
    facts = build_facts(conn, game_id, settings, notes.engine_key(conn, game_id))
    facts_of_note = review.dossier(facts, ply, text, settings)
    language, model = explain.language(settings), settings.get("ai.model")
    words = REVIEW[language]
    problems = review.check(words, facts_of_note, language)
    if problems:
        raise SystemExit(f"the seeded review fails the fact check: {problems}")
    conn.execute(
        "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model, prompt_version,"
        " status, text) VALUES (?, ?, ?, 'ignoring_opponent_plan', 0, ?, ?, ?, 'ok', ?)",
        (explain.input_hash(facts_of_note, review.PROMPT_VERSION, model, language), game_id, ply, language, model,
         review.PROMPT_VERSION, words),
    )
    conn.commit()


def seed(folder: Path) -> int:
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    os.environ["CHESS_COACH_DATA"] = str(folder)

    # Imported after the data folder is set, so every module reads it.
    from chess_coach import analysis, db, profiles, repertoire
    from chess_coach.engine.evaluate import Evaluator
    from chess_coach.settings import Settings
    from chess_coach.sources.common import GameRow, ImportResult, store_game

    scores = json.loads((FIXTURES / "seed_scores.json").read_text(encoding="utf-8"))
    settings = Settings.load()
    settings.set("engine.path", str(write_engine(folder, score_table(scores))))
    settings.set("app.auto_sync_on_start", False)
    settings.set("app.first_run_done", True)
    settings.set("tablebase.enabled", False)
    settings.set("profiles.current", f"lichess:{USERNAME}")
    settings.set("openings.tree_min_games", 1)
    settings.save()
    repertoire.save("white", WHITE_REPERTOIRE.encode("utf-8"), settings)

    conn = db.connect()
    try:
        profile_id = profiles.add_profile("lichess", USERNAME, conn).id
        result = ImportResult()
        for spec in GAMES:
            text = (FIXTURES / spec["file"]).read_text(encoding="utf-8")
            headers = chess.pgn.read_headers(io.StringIO(text))
            white = headers.get("White") == USERNAME
            outcome = headers.get("Result", "*")
            won = outcome == ("1-0" if white else "0-1")
            row = GameRow(
                source_game_id=headers.get("Site", spec["file"]).rsplit("/", 1)[-1],
                url=headers.get("Site"),
                played_at=played_at(spec["days_ago"]),
                color="white" if white else "black",
                result="win" if won else ("draw" if outcome == "1/2-1/2" else "loss"),
                termination=spec["termination"],
                time_class="rapid",
                time_control=headers.get("TimeControl"),
                rated=True,
                player_rating=spec["player_rating"],
                opponent_name=headers.get("Black") if white else headers.get("White"),
                opponent_rating=spec["opponent_rating"],
                eco=spec["eco"],
                opening_name=spec["opening"],
                pgn=text,
            )
            store_game(conn, profile_id, row, result)
        conn.commit()
        ids = [r[0] for r in conn.execute("SELECT id FROM games ORDER BY id").fetchall()]
        with Evaluator(settings, conn) as evaluator:
            for game_id in ids:
                analysis.analyze_game(game_id, evaluator, settings, conn)
        store_explanation(conn, settings)
        record_spend(conn, settings)
        store_note(conn, settings)
        store_review(conn, settings)
    finally:
        conn.close()
    return len(ids)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: seed_ui_data.py <folder>", file=sys.stderr)
        return 2
    count = seed(Path(argv[0]))
    print(f"seeded {count} games")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
