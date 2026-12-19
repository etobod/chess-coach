"""Fill a data folder with six analysed fixture games, for the UI checks.

Usage: python -B tools/seed_ui_data.py <folder>

The folder is emptied first. It gets one Lichess profile with the fixture games
`blunder_game.pgn` and `mate_game.pgn`, analysed with the fake engine of
`tests/fixtures/fake_engine.py` and the score tables of
`tests/fixtures/seed_scores.json`, so no network and no Stockfish are needed.
The settings turn off the sync on start, the update check and the welcome screen. A White
repertoire (`WHITE_REPERTOIRE`) is stored before the analysis, so the games have
repertoire exits, and the opening tree keeps nodes of a single game. The player's
first flagged move with a mistakes row gets one stored `ok` explanation under its
real cache key, and one Claude call of the current month is recorded in
`ai_usage`. The third game's largest-swing key moment gets a plan note with one
stored `ok` coach review under its real cache key, and its position after 3...Qg5 a brass arrow and a red circle
of the player's own board marks (`store_marks`); no network is used. For the
mistakes explorer, the first player middlegame inaccuracy gets an
`other_middlegame` row and the first player phase-transition key moment without a
row gets a plan note with an `ok` `aimless_plan` review (both in the fourth game).
The hand-written row carries empty motif tags. When no row the lenses wrote has both a missed and an allowed
motif, the first one (lowest game id, then ply) gets `missed` ["fork"] and `allowed` ["mate"] with one
`UPDATE` of its `details_json` (`store_motifs`).
The fifth game, played 30 days ago, is a rook ending thrown from a winning eval (`endgame_game.pgn`).
The sixth replays `black_blunder_game.pgn` as a loss on time 20 minutes before the 8-day game, so that game follows
a loss. The player's moves of the `blunder_game.pgn` and `black_blunder_game.pgn` games get fixed clock times
(`CLOCKS`, `store_clocks`) for the dashboard's clock figures.
Alice gets four drills on her flagged moves, then other moves off the best move (`DRILLS`), and every other drill
candidate a check row under the current check key, so no drills job is queued.
Her drill answers (`store_answers`) give the weekly report a training start 12 days ago and three days trained
in the last completed week.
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
     "player_rating": 1500, "opponent_rating": 1460, "termination": "resigned"},
    {"file": "mate_game.pgn", "days_ago": 8, "eco": "C23", "opening": "Bishop's Opening",
     "player_rating": 1508, "opponent_rating": 1622, "termination": "checkmated"},
    {"file": "black_blunder_game.pgn", "days_ago": 1, "eco": "C50", "opening": "Italian Game",
     "player_rating": 1504, "opponent_rating": 1480, "termination": "resigned"},
    # Long enough to reach the middlegame: its first middlegame move is a key moment, its second an inaccuracy.
    # Played earlier on the same day as the third game, so the third stays the newest.
    {"file": "middlegame_game.pgn", "days_ago": 1, "hour": 12, "eco": "D55", "opening": "Queen's Gambit Declined",
     "player_rating": 1510, "opponent_rating": 1530, "termination": "agreed"},
    # A rook ending won at +2.6 and drawn after 29.b4, where the check 29.Rf6+ was best: a thrown win.
    # Added last so the ids and choices of the four games above stay as they were.
    {"file": "endgame_game.pgn", "days_ago": 30, "eco": "C45", "opening": "Scotch Game",
     "player_rating": 1490, "opponent_rating": 1470, "termination": "agreed"},
    # The third game's moves again, lost on time just before the 8-day game, so that game follows a loss.
    {"file": "black_blunder_game.pgn", "source_game_id": "blund003", "days_ago": 8, "hour": 17, "minute": 40,
     "eco": "C50", "opening": "Italian Game", "player_rating": 1505, "opponent_rating": 1620,
     "termination": "timeout"},
)
# `mate_game.pgn` leaves it by the player's 2.Bc4, `blunder_game.pgn` by the opponent's 3...Qg5.
PLAYED_HOUR = 18
WHITE_REPERTOIRE = "1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5 *\n"
# The player's clock times per fixture, in ply order, as (clock_after, time_spent) in seconds of the 600+5 games.
# The last moves start below the 110 s time-pressure line; the blunder 3...Qg5 takes 3 s (a fast move).
CLOCKS = {
    "blunder_game.pgn": ((590, 15), (500, 95), (105, 400), (95, 15)),
    "black_blunder_game.pgn": ((590, 15), (100, 495), (102, 3)),
}


def played_at(days_ago: int, hour: int = PLAYED_HOUR, minute: int = 0) -> str:
    """The ISO time `days_ago` days before today (UTC), at `hour`:`minute`."""
    day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
    return f"{day.isoformat()}T{hour:02d}:{minute:02d}:00Z"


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
            key = fen_key(board)
            if table.get(key, lines) != lines:
                raise ValueError(f"{name}: position {key} already has other score lines")
            table[key] = lines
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


# The player's own board marks on the third game after 3...Qg5 (ply 6): the knight's attack on the queen as a brass
# arrow, the weak f7 square as a red circle.
MARKS = (
    {"kind": "arrow", "orig": "f3", "dest": "g5", "colour": "primary"},
    {"kind": "circle", "orig": "f7", "dest": "f7", "colour": "alert"},
)
MARKS_PLY = 6


def store_marks(conn, settings) -> None:
    """The board marks `MARKS` on position `MARKS_PLY` of the third game."""
    from chess_coach import annotations

    game_id = conn.execute("SELECT id FROM games ORDER BY id LIMIT 1 OFFSET 2").fetchone()[0]
    annotations.save_marks(conn, game_id, MARKS_PLY, list(MARKS), settings)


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



def store_other_row(conn, settings) -> None:
    """One `other_middlegame` mistakes row on the first player middlegame inaccuracy (below `lenses.min_quality`,
    so the lenses left it without a row); existing rows are not touched."""
    from chess_coach import notes
    from chess_coach.lenses.facts import build_facts

    for game_id, in conn.execute("SELECT id FROM games ORDER BY id").fetchall():
        facts = build_facts(conn, game_id, settings, notes.engine_key(conn, game_id))
        found = next((ply for ply in facts.player_plies()
                      if ply.phase == "middlegame" and ply.quality == "inaccuracy"), None)
        if found is None:
            continue
        # The details `lenses.run.choose` writes for an "other" row.
        details = {"win_drop": found.win_drop, "phase": found.phase, "player_rating": facts.player_rating,
                   "opponent_rating": facts.opponent_rating, "best_line": found.best_line,
                   "reply_line": found.reply_line, "motifs": {"missed": [], "allowed": []}}
        conn.execute(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
            " VALUES (?, ?, 'other', 'other_middlegame', 'inaccuracy', ?)",
            (game_id, found.ply, json.dumps(details)),
        )
        conn.commit()
        return
    raise SystemExit("the seed has no player middlegame inaccuracy")


def store_motifs(conn) -> None:
    """When no mistakes row the lenses wrote has both a missed and an allowed motif tag, give the first one
    (lowest game id, then ply) `missed` ["fork"] and `allowed` ["mate"], so the explorer shows both chips.
    Runs right after the analysis, before the hand-written `other_middlegame` row exists."""
    rows = conn.execute("SELECT id, details_json FROM mistakes ORDER BY game_id, ply, id").fetchall()
    for _, details in rows:
        tags = json.loads(details or "{}").get("motifs") or {}
        if tags.get("missed") and tags.get("allowed"):
            return
    if not rows:
        raise SystemExit("the seed has no mistakes row for the motif tags")
    row_id, details = rows[0]
    data = json.loads(details or "{}")
    data["motifs"] = {"missed": ["fork"], "allowed": ["mate"]}
    conn.execute("UPDATE mistakes SET details_json = ? WHERE id = ?", (json.dumps(data), row_id))
    conn.commit()


PLAN_NOTE = "I wanted to keep the queens on and attack on the kingside before Black untangles."
# The coach review of the plan-only note, per explanation language; it names only the dossier's moves.
PLAN_REVIEW = {
    "en": "Your plan has no target: dxc5 opens the c-file for Black's rook and no kingside piece is ready to attack.",
    "pl": "Twój plan nie ma celu: dxc5 otwiera linię c dla czarnej wieży, a żadna figura nie jest gotowa do ataku.",
}


def store_plan_review(conn, settings) -> None:
    """A note on the first player phase-transition key moment without a mistakes row, with a current `ok`
    `aimless_plan` review under its real cache key, written after the note."""
    from chess_coach import notes
    from chess_coach.ai import explain, review
    from chess_coach.lenses.facts import build_facts

    for game_id, in conn.execute("SELECT id FROM games ORDER BY id").fetchall():
        rows = {ply for ply, in conn.execute("SELECT ply FROM mistakes WHERE game_id = ?", (game_id,))}
        moment = next((found for found in notes.game_key_moments(conn, game_id, settings)
                       if found["kind"] in ("middlegame", "endgame") and found["ply"] not in rows), None)
        if moment is None:
            continue
        ply = moment["ply"]
        notes.save_note(conn, game_id, ply, PLAN_NOTE, settings)
        facts = build_facts(conn, game_id, settings, notes.engine_key(conn, game_id))
        facts_of_note = review.dossier(facts, ply, PLAN_NOTE, settings)
        language, model = explain.language(settings), settings.get("ai.model")
        words = PLAN_REVIEW[language]
        problems = review.check(words, facts_of_note, language)
        if problems:
            raise SystemExit(f"the seeded plan review fails the fact check: {problems}")
        conn.execute(
            "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model, prompt_version,"
            " status, text) VALUES (?, ?, ?, 'aimless_plan', 0, ?, ?, ?, 'ok', ?)",
            (explain.input_hash(facts_of_note, review.PROMPT_VERSION, model, language), game_id, ply, language,
             model, review.PROMPT_VERSION, words),
        )
        conn.commit()
        return
    raise SystemExit("the seed has no player phase-transition key moment without a mistakes row")


# The seeded drills (plan 043), on the player's flagged moves first, then other moves off the best move: (box, reviews, days until due).
# Two are due today (one never reviewed, one sent back to box 1), one later, one in the last box.
DRILLS = ((1, 0, 0), (1, 1, 0), (2, 2, 3), (4, 4, 21))


def store_clocks(conn, files: dict[int, str]) -> None:
    """The player's `clock_after` and `time_spent` of the games of `CLOCKS` (`files`: game id to fixture)."""
    for game_id, name in files.items():
        times = CLOCKS.get(name)
        if times is None:
            continue
        plies = [row[0] for row in conn.execute(
            "SELECT m.ply FROM moves m JOIN games g ON g.id = m.game_id WHERE m.game_id = ? AND m.color = g.color"
            " ORDER BY m.ply", (game_id,)).fetchall()]
        if len(plies) != len(times):
            raise SystemExit(f"{name}: {len(plies)} player moves but {len(times)} clock times")
        for ply, (clock_after, spent) in zip(plies, times):
            conn.execute("UPDATE moves SET clock_after = ?, time_spent = ? WHERE game_id = ? AND ply = ?",
                         (clock_after, spent, game_id, ply))
    conn.commit()


def store_drills(conn, settings, engine_path: Path) -> None:
    """Alice's drills without the engine, and a check row for every other candidate move under the
    current check key, so serving the folder queues no drills job and the counts stay fixed."""
    from datetime import date

    from chess_coach import drills, jobs

    today = date.today()
    rows = conn.execute(
        "SELECT m.game_id, m.ply, m.best_move_uci FROM moves m JOIN games g ON g.id = m.game_id"
        " WHERE m.color = g.color AND m.best_move_uci IS NOT NULL AND m.best_move_uci != m.uci"
        " ORDER BY m.quality IS NULL, g.id, m.ply LIMIT ?",
        (len(DRILLS),),
    ).fetchall()
    if len(rows) < len(DRILLS):
        raise SystemExit(f"the seed has {len(rows)} player moves off the best move, {len(DRILLS)} needed for the drills")
    for (game_id, ply, best), (box, reviews, days) in zip(rows, DRILLS):
        drill_id = drills.add_drill(conn, game_id, ply, "auto", best, today)
        conn.execute(
            "UPDATE drills SET box = ?, reviews = ?, due_on = ?, last_reviewed_on = ? WHERE id = ?",
            (box, reviews, (today + timedelta(days=days)).isoformat(),
             None if reviews == 0 else (today - timedelta(days=1)).isoformat(), drill_id),
        )
    key = drills.check_key(settings, engine_path)
    for game_id, ply, _ in jobs._drill_candidates(conn, settings, key):
        conn.execute("INSERT INTO drill_checks (game_id, ply, check_key) VALUES (?, ?, ?)", (game_id, ply, key))
    conn.commit()


# The seeded drill answers (plan 049): one ANSWER_START_DAYS days ago, the training start, so the 15- and 30-day
# games fall before it and the 8-day game after; and one on each of these days (0 Monday) of the last completed
# week, days the start can never fall on (on a Sunday the start is that week's Tuesday).
ANSWER_START_DAYS = 12
ANSWER_WEEKDAYS = (2, 4, 6)


def store_answers(conn) -> None:
    """Alice's drill answers, stored as the train page stores them (the local date)."""
    from datetime import date

    today = date.today()
    last_monday = today - timedelta(days=today.weekday() + 7)
    drill_ids = [row[0] for row in conn.execute("SELECT id FROM drills ORDER BY id").fetchall()]
    days = [today - timedelta(days=ANSWER_START_DAYS)] + [last_monday + timedelta(days=d) for d in ANSWER_WEEKDAYS]
    for index, day in enumerate(days):
        conn.execute(
            "INSERT INTO drill_answers (drill_id, answered_on, correct, hints) VALUES (?, ?, ?, ?)",
            (drill_ids[index % len(drill_ids)], day.isoformat(), index % 2, index % 3),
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
    engine_path = write_engine(folder, score_table(scores))
    settings.set("engine.path", str(engine_path))
    settings.set("app.auto_sync_on_start", False)
    settings.set("app.check_updates", False)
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
        files: dict[int, str] = {}
        for spec in GAMES:
            text = (FIXTURES / spec["file"]).read_text(encoding="utf-8")
            headers = chess.pgn.read_headers(io.StringIO(text))
            white = headers.get("White") == USERNAME
            outcome = headers.get("Result", "*")
            won = outcome == ("1-0" if white else "0-1")
            site = headers.get("Site")
            if spec.get("source_game_id") and site:
                # A replayed fixture gets its own address, so its moves are told apart from the first copy's.
                site = f"{site.rsplit('/', 1)[0]}/{spec['source_game_id']}"
            row = GameRow(
                source_game_id=spec.get("source_game_id") or headers.get("Site", spec["file"]).rsplit("/", 1)[-1],
                url=site,
                played_at=played_at(spec["days_ago"], spec.get("hour", PLAYED_HOUR), spec.get("minute", 0)),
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
            files[conn.execute("SELECT id FROM games WHERE profile_id = ? AND source_game_id = ?",
                               (profile_id, row.source_game_id)).fetchone()[0]] = spec["file"]
        conn.commit()
        ids = [r[0] for r in conn.execute("SELECT id FROM games ORDER BY id").fetchall()]
        with Evaluator(settings, conn) as evaluator:
            for game_id in ids:
                analysis.analyze_game(game_id, evaluator, settings, conn)
        store_motifs(conn)
        store_clocks(conn, files)
        store_explanation(conn, settings)
        record_spend(conn, settings)
        store_note(conn, settings)
        store_review(conn, settings)
        store_marks(conn, settings)
        store_other_row(conn, settings)
        store_plan_review(conn, settings)
        store_drills(conn, settings, engine_path)
        store_answers(conn)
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
