import chess

from chess_coach import winpct
from chess_coach.drills import unique_solution


def test_unique_solution():
    """Plan 043 M1 K5: one clear solution, by the win% gap of the mover's two best lines."""
    margin = 10
    assert unique_solution([[300, None], [0, None]], chess.WHITE, 20, margin) is True
    assert unique_solution([[50, None], [40, None]], chess.WHITE, 20, margin) is False
    assert unique_solution([[50, None]], chess.WHITE, 20, margin) is True
    assert unique_solution([[50, None], [40, None]], chess.WHITE, 1, margin) is True
    # Scores are from White's view: -300 is good for Black, the mover.
    assert unique_solution([[-300, None], [0, None]], chess.BLACK, 20, margin) is True
    assert unique_solution([[-50, None], [-40, None]], chess.BLACK, 20, margin) is False
    # The same lines are bad for Black when Black is not the side they favour.
    assert unique_solution([[300, None], [0, None]], chess.BLACK, 20, margin) is False

    gap = winpct.win_pct(mate=3) - winpct.win_pct(cp=200)
    assert gap > margin
    assert unique_solution([[None, 3], [200, None]], chess.WHITE, 20, margin) is True
    # The same mate line is not unique under a margin larger than the gap.
    assert unique_solution([[None, 3], [200, None]], chess.WHITE, 20, gap + 1) is False


# API assumptions (plan 043 M2 fixes the signatures, not the return shapes):
# - `today` is a `datetime.date`; `due_on` is stored as its ISO text ("2026-12-12");
# - `counts` returns the three numbers due, new, learned: either a mapping with the keys
#   `due`, `new`, `learned`, an object with those attributes, or a 3-tuple in that order.

START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


def _counts(value):
    if isinstance(value, dict):
        return (value["due"], value["new"], value["learned"])
    if all(hasattr(value, name) for name in ("due", "new", "learned")):
        return (value.due, value.new, value.learned)
    due, new, learned = value
    return (due, new, learned)


def _drill_rows(conn):
    return conn.execute(
        "SELECT id, game_id, ply, best_move_uci, box, due_on, reviews FROM drills ORDER BY id"
    ).fetchall()


def test_drill_store(data_dir):
    """Plan 043 M2 K5: add_drill, record_answer and counts with `today` fixed."""
    from datetime import date

    from chess_coach import db
    from chess_coach.drills import add_drill, counts, record_answer
    from chess_coach.settings import Settings

    today = date(2026, 12, 12)
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings.load()
    assert settings.get("training.boxes") == [1, 3, 7, 21]

    conn = db.connect()
    try:
        conn.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        conn.execute(
            "INSERT INTO games (id, profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (1, 1, 'g1', '2026-11-01T00:00:00Z', 'white', 'loss', '', '2026-12-01T00:00:00Z')")
        for ply in (1, 3):
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
                " quality) VALUES (1, ?, 'white', 'a3', 'a2a3', ?, 50.0, 20.0, 30.0, 'blunder')",
                (ply, START),
            )
        conn.commit()

        # Added twice for the same move: one row, the first best move kept, due today in box 1.
        first = add_drill(conn, 1, 1, "auto", "g1f3", today)
        again = add_drill(conn, 1, 1, "manual", "e2e4", today)
        assert again == first
        rows = _drill_rows(conn)
        assert [tuple(row) for row in rows] == [(first, 1, 1, "g1f3", 1, "2026-12-12", 0)]

        # A right answer with no hints: box 2, due after boxes[1] = 3 days, one review.
        record_answer(conn, first, True, 0, settings, today)
        assert [tuple(row) for row in _drill_rows(conn)] == [(first, 1, 1, "g1f3", 2, "2026-12-15", 1)]

        # A second answer the same day (the drill is no longer due) changes nothing,
        # even a wrong one that would otherwise send it back to box 1.
        record_answer(conn, first, False, 0, settings, today)
        assert [tuple(row) for row in _drill_rows(conn)] == [(first, 1, 1, "g1f3", 2, "2026-12-15", 1)]

        assert _counts(counts(conn, 1, today, 4)) == (0, 0, 0)

        # A drill in box 5 counts as learned with 4 boxes (not due, already reviewed).
        other = add_drill(conn, 1, 3, "auto", "d2d4", today)
        conn.execute("UPDATE drills SET box = 5, reviews = 4, due_on = '2027-02-01' WHERE id = ?", (other,))
        conn.commit()
        assert _counts(counts(conn, 1, today, 4)) == (0, 0, 1)

    finally:
        conn.close()

    # Deleting the game (through the profile's removal with its games) deletes its drills.
    from chess_coach import profiles

    profiles.remove_profile(1, delete_games=True)
    after = db.connect()
    try:
        assert after.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
        assert after.execute("SELECT COUNT(*) FROM drills").fetchone()[0] == 0
    finally:
        after.close()


def test_leitner():
    """Plan 043 M2 K4: the Leitner box after an answer, and each box's interval."""
    from chess_coach.drills import interval_days, next_box

    cases = [
        ((2, True, 0), 3),
        ((4, True, 0), 4),
        ((3, False, 0), 1),
        ((3, True, 1), 2),
        ((1, True, 2), 2),
        ((3, True, 3), 1),
        ((1, False, 3), 1),
        ((2, True, 1), 2),
    ]
    for (box, correct, hints), expected in cases:
        assert next_box(box, correct, hints, 4, 2, 1) == expected, (box, correct, hints)
    boxes = [1, 3, 7, 21]
    assert interval_days(3, boxes) == 7
    assert interval_days(9, boxes) == 21
    assert interval_days(1, boxes) == 1
    assert interval_days(0, boxes) == 1


# API assumptions for plan 043 M4 (the plan fixes the signatures, not every shape):
# - `check_answer(conn, drill, move, settings, evaluator)` takes `drill` as the drills row's
#   columns in a dict (`id`, `game_id`, `ply`, `fen`, `best_move_uci`, ...);
# - it returns a mapping or an object with the fields `correct`, `checked_with_engine`,
#   `reply_uci` and `reply_san` (the answer JSON's names);
# - the fake engine is the one of tests/test_evaluate.py, found through `engine.path`;
#   its scores are from the side to move's view; `engine.multipv` defaults to 2.

M4_TODAY_ISO = "2026-12-12"
M4_BEST = "e2e4"
M4_CLOSE = "d2d4"
M4_BAD = "g2g4"
M4_BAD_REPLY = "d7d5"


def _m4_fen_key(board):
    return " ".join(board.fen().split()[:4])


def _m4_after(uci):
    board = chess.Board(START)
    board.push_uci(uci)
    return board


# The drill position is the start position, White (the player) to move. After the best
# move the engine scores White at -200, far below the drill position's +100; after the
# close move at -230 (near the best move's after-position); after the bad move at -600.
M4_SCORES = {
    _m4_fen_key(chess.Board(START)): [
        {"cp": 100, "pv": [M4_BEST, "e7e5"]},
        {"cp": 90, "pv": [M4_CLOSE, "d7d5"]},
    ],
    _m4_fen_key(_m4_after(M4_BEST)): [{"cp": 200, "pv": ["e7e5", "g1f3"]}],
    _m4_fen_key(_m4_after(M4_CLOSE)): [{"cp": 230, "pv": ["d7d5", "c2c4"]}],
    _m4_fen_key(_m4_after(M4_BAD)): [{"cp": 600, "pv": [M4_BAD_REPLY, "f1g2"]}],
}


def _m4_field(result, name):
    if isinstance(result, dict):
        return result[name]
    return getattr(result, name)


def _m4_drill(conn):
    """A drill on the start position for a White blunder (a2a3), best move e2e4; its row as a dict."""
    from datetime import date

    from chess_coach.drills import add_drill

    profile_id = conn.execute(
        "INSERT INTO profiles (source, username, created_at) VALUES ('lichess', 'alice', '2026-01-01')"
    ).lastrowid
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
        " VALUES (?, 'm4', '2026-11-01T00:00:00Z', 'white', 'loss', '', '2026-12-01T00:00:00Z')",
        (profile_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
        " quality) VALUES (?, 1, 'white', 'a3', 'a2a3', ?, 60.0, 30.0, 30.0, 'blunder')",
        (game_id, START),
    )
    conn.commit()
    drill_id = add_drill(conn, game_id, 1, "auto", M4_BEST, date.fromisoformat(M4_TODAY_ISO))
    conn.commit()
    cursor = conn.execute("SELECT * FROM drills WHERE id = ?", (drill_id,))
    names = [column[0] for column in cursor.description]
    return dict(zip(names, cursor.fetchone()))


def test_check_answer_with_engine(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M4 K1: the best move is right at once; others compare after-position to after-position."""
    import pytest

    from chess_coach import db
    from chess_coach.drills import check_answer
    from chess_coach.engine.evaluate import Evaluator
    from chess_coach.settings import Settings
    from test_evaluate import _install_fake_engine

    # The score table makes the cases what their names say, with the default tolerance of 10.
    assert winpct.win_pct(cp=100) - winpct.win_pct(cp=-200) > 10
    assert winpct.win_pct(cp=-200) - winpct.win_pct(cp=-230) <= 10
    assert winpct.win_pct(cp=-200) - winpct.win_pct(cp=-600) > 10

    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, _ = _install_fake_engine(tmp_path, fixtures_dir, M4_SCORES)
    settings = Settings.load()
    settings.set("engine.path", str(wrapper))
    assert settings.get("training.answer_tolerance") == 10

    conn = db.connect()
    evaluator = Evaluator(settings, conn)
    try:
        drill = _m4_drill(conn)

        best = check_answer(conn, drill, M4_BEST, settings, evaluator)
        close = check_answer(conn, drill, M4_CLOSE, settings, evaluator)
        bad = check_answer(conn, drill, M4_BAD, settings, evaluator)
        with pytest.raises(ValueError):
            check_answer(conn, drill, "e9e4", settings, evaluator)
    finally:
        close_evaluator = getattr(evaluator, "close", None)
        if callable(close_evaluator):
            close_evaluator()
        conn.close()

    assert _m4_field(best, "correct") is True
    assert _m4_field(best, "checked_with_engine") is True

    assert _m4_field(close, "correct") is True
    assert _m4_field(close, "checked_with_engine") is True

    assert _m4_field(bad, "correct") is False
    assert _m4_field(bad, "checked_with_engine") is True
    assert _m4_field(bad, "reply_uci") == M4_BAD_REPLY
    assert _m4_field(bad, "reply_san") == _m4_after(M4_BAD).san(chess.Move.from_uci(M4_BAD_REPLY))


def test_check_answer_without_engine(data_dir, tmp_path, fixtures_dir):
    """Plan 043 M4 K2: with no evaluator only the stored best move and stored lines within the tolerance count;
    `stored_lines` reads only rows with `line_multipv` of at least 2."""
    from chess_coach import db
    from chess_coach.drills import check_answer, stored_lines
    from chess_coach.engine.evaluate import Evaluator
    from chess_coach.settings import Settings
    from test_evaluate import _go_count, _install_fake_engine

    # The stored second line (cp 90) is within the tolerance of the first (cp 100).
    assert winpct.win_pct(cp=100) - winpct.win_pct(cp=90) <= 10

    data_dir.mkdir(parents=True, exist_ok=True)
    wrapper, count_file = _install_fake_engine(tmp_path, fixtures_dir, M4_SCORES)
    settings = Settings.load()
    settings.set("engine.path", str(wrapper))

    after_best = _m4_after(M4_BEST)
    conn = db.connect()
    try:
        drill = _m4_drill(conn)

        # The stored data: the drill position with two lines (MultiPV 2), and the position
        # after 1.e4 stored only with MultiPV 1.
        two_lines = Evaluator(settings, conn)
        one_line = Evaluator(settings, conn, multipv=1)
        try:
            two_lines.evaluate_lines(chess.Board(START))
            one_line.evaluate_lines(after_best)
        finally:
            for evaluator in (two_lines, one_line):
                close_evaluator = getattr(evaluator, "close", None)
                if callable(close_evaluator):
                    close_evaluator()
        multipv_by_key = {
            row[0]: row[1] for row in conn.execute("SELECT fen_key, line_multipv FROM positions").fetchall()
        }
        assert multipv_by_key.get(_m4_fen_key(after_best)) == 1
        assert multipv_by_key.get(_m4_fen_key(chess.Board(START))) == 2
        engine_calls = _go_count(count_file)

        best = check_answer(conn, drill, M4_BEST, settings, None)
        close = check_answer(conn, drill, M4_CLOSE, settings, None)
        other = check_answer(conn, drill, M4_BAD, settings, None)

        one_line_rows = stored_lines(conn, after_best.fen())
        two_line_rows = stored_lines(conn, START)
    finally:
        conn.close()

    assert _m4_field(best, "correct") is True
    assert _m4_field(close, "correct") is True
    assert _m4_field(other, "correct") is False
    for result in (best, close, other):
        assert _m4_field(result, "checked_with_engine") is False
    # Without an evaluator the engine is never started.
    assert _go_count(count_file) == engine_calls

    assert one_line_rows is None
    assert two_line_rows is not None


def test_hints(data_dir):
    """Plan 043 M4 K4: the three hint levels. The `mistakes` table holds one row per ply (0006), so the
    game's `left_repertoire` row sits on another ply and must not be the drill's hint."""
    import json
    from datetime import date
    from pathlib import Path

    import chess_coach
    from chess_coach import db, i18n
    from chess_coach.drills import add_drill, get_drill, hints

    catalogue = json.loads((Path(chess_coach.__file__).parent / "locales" / "en.json").read_text(encoding="utf-8"))
    t = i18n.translator("en")
    capture_fen = "rnbqkbnr/ppp1pppp/8/3p4/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    try:
        conn.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        conn.execute(
            "INSERT INTO games (id, profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (1, 1, 'g1', '2026-11-01T00:00:00Z', 'white', 'loss', '', '2026-12-01T00:00:00Z')")
        for ply, fen in ((1, START), (3, capture_fen), (5, START)):
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
                " quality) VALUES (1, ?, 'white', 'a3', 'a2a3', ?, 50.0, 20.0, 30.0, 'blunder')", (ply, fen))
        conn.execute("INSERT INTO mistakes (game_id, ply, lens, category) VALUES (1, 1, 'tactics', 'missed_opponent_threat')")
        conn.execute("INSERT INTO mistakes (game_id, ply, lens, category) VALUES (1, 5, 'opening', 'left_repertoire')")
        conn.commit()
        today = date(2026, 12, 12)
        with_row = get_drill(conn, add_drill(conn, 1, 1, "auto", "g1f3", today), 1)
        capture = get_drill(conn, add_drill(conn, 1, 3, "auto", "e4d5", today), 1)

        levels = hints(conn, with_row, t)
        assert len(levels) == 3
        assert catalogue["category.missed_opponent_threat"] in levels[0]
        assert catalogue["train.hint.lens.tactics"] in levels[0]
        assert catalogue["category.left_repertoire"] not in levels[0]
        assert levels[1] == "g1"
        assert levels[2] == "g1f3"

        levels = hints(conn, capture, t)
        assert levels[0] == catalogue["train.hint.forcing"]
        assert levels[1:] == ["e4", "e4d5"]
    finally:
        conn.close()


def test_eligibility(data_dir):
    """Plan 043 M6 K1: what Add to training says of a move, from the stored data only."""
    import json
    from datetime import date

    from chess_coach import db
    from chess_coach.drills import add_drill, eligibility
    from chess_coach.settings import Settings

    settings = Settings.load()
    tolerance = settings.get("training.answer_tolerance")
    margin = settings.get("training.unique_margin")
    # The stored scores make the cases what their names say.
    assert winpct.win_pct(cp=100) - winpct.win_pct(cp=90) <= margin
    assert winpct.win_pct(cp=300) - winpct.win_pct(cp=-100) > margin
    assert 4 <= tolerance < 30

    def fen_after(*moves):
        board = chess.Board(START)
        for move in moves:
            board.push_uci(move)
        return board.fen()

    # ply: (fen_before, win_drop, stored row as (line_multipv, line scores) or None)
    cases = {
        1: (fen_after(), 30.0, None),
        3: (fen_after("e2e4", "e7e5"), 4.0, (2, [[300, None], [-100, None]])),
        5: (fen_after("d2d4", "d7d5"), 30.0, (2, [[100, None], [90, None]])),
        7: (fen_after("c2c4", "c7c5"), 30.0, None),
        9: (fen_after("g1f3", "g8f6"), 30.0, (1, [[300, None]])),
        11: (fen_after("b1c3", "b8c6"), 30.0, (2, [[300, None], [-100, None]])),
    }
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    try:
        conn.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        conn.execute(
            "INSERT INTO games (id, profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
            " VALUES (1, 1, 'g1', '2026-11-01T00:00:00Z', 'white', 'loss', '', '2026-12-01T00:00:00Z')")
        for ply, (fen, drop, stored) in cases.items():
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
                " quality) VALUES (1, ?, 'white', 'a3', 'a2a3', ?, 60.0, ?, ?, 'mistake')",
                (ply, fen, 60.0 - drop, drop))
            if stored is not None:
                multipv, scores = stored
                lines = [["a2a3", "a7a6"], ["h2h3", "h7h6"]][:len(scores)]
                conn.execute(
                    "INSERT INTO positions (fen_key, engine_key, depth, score_cp, score_mate, best_move_uci, pv_uci,"
                    " line_scores_json, line_multipv) VALUES (?, 'test', 12, ?, NULL, 'a2a3', ?, ?, ?)",
                    (" ".join(fen.split()[:4]), scores[0][0], json.dumps(lines), json.dumps(scores), multipv))
        conn.commit()
        add_drill(conn, 1, 1, "auto", "e2e4", date(2026, 12, 12))

        found = {ply: eligibility(conn, 1, ply, settings) for ply in cases}
    finally:
        conn.close()

    assert found == {1: "already", 3: "nothing_to_drill", 5: "not_unique", 7: "unknown", 9: "unknown", 11: "ok"}


def test_answer_history(data_dir):
    """Plan 049 AC-06: every answer, a Try again on a drill not due included, adds a drill_answers row with
    the date, correctness and hints; deleting a game deletes its drills' answers."""
    from datetime import date

    from chess_coach import db
    from chess_coach.drills import add_drill, record_answer
    from chess_coach.settings import Settings

    today = date(2026, 12, 12)
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings.load()
    conn = db.connect()
    try:
        conn.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        for game_id in (1, 2):
            conn.execute(
                "INSERT INTO games (id, profile_id, source_game_id, played_at, color, result, pgn, analyzed_at)"
                " VALUES (?, 1, ?, '2026-11-01T00:00:00Z', 'white', 'loss', '', '2026-12-01T00:00:00Z')",
                (game_id, f"g{game_id}"))
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop,"
                " quality) VALUES (?, 1, 'white', 'a3', 'a2a3', ?, 50.0, 20.0, 30.0, 'blunder')",
                (game_id, START))
        conn.commit()
        first = add_drill(conn, 1, 1, "auto", "g1f3", today)
        second = add_drill(conn, 2, 1, "auto", "g1f3", today)

        # A right answer (rescheduled), then a wrong Try again with 2 hints the same day (not due).
        assert record_answer(conn, first, True, 0, settings, today)["scheduled"] is True
        assert record_answer(conn, first, False, 2, settings, today)["scheduled"] is False
        record_answer(conn, second, True, 1, settings, date(2026, 12, 13))
        rows = [tuple(row) for row in conn.execute(
            "SELECT drill_id, answered_on, correct, hints FROM drill_answers ORDER BY id").fetchall()]
        assert rows == [(first, "2026-12-12", 1, 0), (first, "2026-12-12", 0, 2), (second, "2026-12-13", 1, 1)]

        conn.execute("DELETE FROM games WHERE id = 1")
        conn.commit()
        left = [tuple(row) for row in conn.execute("SELECT drill_id FROM drill_answers").fetchall()]
        assert left == [(second,)]
    finally:
        conn.close()
