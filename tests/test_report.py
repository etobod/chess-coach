import math

import chess
import pytest

from chess_coach.lenses import report
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

START_W = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
START_B = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"


def _ply(ply, time_spent=None, quality=None, win_drop=0.0, tension=False, clock_after=None, cp=0, mate=None,
         phase=None, win_before=50.0, best=None, uci=None, fen=None):
    white = ply % 2 == 1
    return PlyFacts(
        ply=ply, color="white" if white else "black", san="x", uci=uci or ("g1f3" if white else "g8f6"),
        fen_before=fen or (START_W if white else START_B), clock_after=clock_after, time_spent=time_spent,
        tension=tension, eval_before_cp=0, eval_before_mate=None, eval_after_cp=None if mate is not None else cp,
        eval_after_mate=mate, best_move_uci=best, win_before=win_before, win_after=win_before - (win_drop or 0.0),
        win_drop=win_drop, quality=quality, player_color="white",
        phase=phase or ("opening" if (ply + 1) // 2 <= 12 else "middlegame"),
    )


def _game(plies, game_id=1, result="loss", time_control="600+5", opening_name=None):
    return GameFacts(game_id=game_id, profile_id=1, color="white", result=result, player_rating=1500,
                     opponent_rating=1500, url=f"https://lichess.org/g{game_id}", time_control=time_control,
                     opening_name=opening_name, plies=plies)


def _stat(stat):
    return (pytest.approx(stat.value), stat.base)


def test_tactics_numbers():
    clocked = _game([
        _ply(1, time_spent=5.0),
        _ply(2, quality="blunder", win_drop=40.0),           # punished by ply 3
        _ply(3, time_spent=20.0),
        _ply(4),
        _ply(5, time_spent=4.0, quality="blunder", win_drop=35.0, tension=True),   # not punished by ply 6
        _ply(6, quality="mistake", win_drop=25.0),           # not punished by ply 7
        _ply(7, time_spent=30.0, quality="blunder", win_drop=30.0),                # punished by ply 8
        _ply(8),
        _ply(9, time_spent=10.0),
        _ply(10, quality="blunder", win_drop=40.0),          # not punished by ply 11
        _ply(11, time_spent=6.0, quality="mistake", win_drop=25.0, tension=True),
        _ply(12),
    ])
    # A daily game: no time numbers, but its blunder counts elsewhere.
    daily = _game([
        _ply(1), _ply(2), _ply(3), _ply(4),
        _ply(5, quality="blunder", win_drop=35.0, tension=True),   # punished by ply 6
        _ply(6),
    ], game_id=2, time_control="1/86400")

    numbers = report.tactics([clocked, daily], Settings())

    assert _stat(numbers["blunder_seconds"]) == (pytest.approx(17.0), 2)
    assert _stat(numbers["other_seconds"]) == (pytest.approx(10.25), 4)
    assert _stat(numbers["time_deviation"]) == (pytest.approx(math.sqrt(539.5 / 6)), 6)
    assert _stat(numbers["fast_blunder_share"]) == (pytest.approx(50.0), 2)
    assert _stat(numbers["fast_blunder_rate"]) == (pytest.approx(100 / 3), 3)
    assert _stat(numbers["slow_blunder_rate"]) == (pytest.approx(100 / 3), 3)
    assert _stat(numbers["tension_blunder_share"]) == (pytest.approx(200 / 3), 3)
    assert _stat(numbers["unpunished_opponent_mistakes"]) == (2, 3)
    assert _stat(numbers["luck"]) == (1, 3)
    assert _stat(numbers["awareness"]) == (1, 2)
    assert numbers["no_clock_games"] == 1

    # With a share of 0.7, ply 11's drop of 25 after the opponent's 40 is a punishment.
    settings = Settings()
    settings.set("lenses.own_chance_share", 0.7)
    assert _stat(report.tactics([clocked], settings)["awareness"]) == (0, 2)


def _pressure_game(game_id=1, time_control="600+5"):
    # The player's clock before each move: 600, 500, 300, 120, 100, 50.
    clocks = (500.0, 300.0, 120.0, 100.0, 50.0, 30.0)
    plies = []
    for index, clock in enumerate(clocks):
        ply = 1 + 2 * index
        quality = "blunder" if index in (1, 4) else None
        plies.append(_ply(ply, time_spent=1.0, clock_after=clock, quality=quality, win_drop=35.0 if quality else 0.0))
        plies.append(_ply(ply + 1))
    return _game(plies, game_id=game_id, time_control=time_control)


def test_time_pressure():
    games = [_pressure_game(), _pressure_game(2, time_control="1/86400")]
    settings = Settings()
    # Below 10% of 600 s plus 10 increments of 5 s: 110 s.
    numbers = report.time_pressure(games, settings)
    assert _stat(numbers["pressure_rate"]) == (pytest.approx(50.0), 2)
    assert _stat(numbers["calm_rate"]) == (pytest.approx(25.0), 4)
    assert numbers["no_clock_games"] == 1

    settings.set("lenses.time_pressure_pct", 20)  # 170 s
    numbers = report.time_pressure(games, settings)
    assert _stat(numbers["pressure_rate"]) == (pytest.approx(100 / 3), 3)
    assert _stat(numbers["calm_rate"]) == (pytest.approx(100 / 3), 3)

    settings = Settings()
    settings.set("lenses.time_pressure_increments", 0)  # 60 s
    numbers = report.time_pressure(games, settings)
    assert _stat(numbers["pressure_rate"]) == (pytest.approx(0.0), 1)
    assert _stat(numbers["calm_rate"]) == (pytest.approx(40.0), 5)


# Rook ending, White to move: a1a8 is check.
ROOK = "4k3/8/8/8/8/8/8/R3K3 w - - 0 40"


def _endgame_game(game_id, result, peak_cp, drops, opening_name="Italian Game", opening_cp=0, best="a1a8",
                  start_win=80.0):
    plies = [_ply(ply, cp=opening_cp if ply == 24 else 0) for ply in range(1, 61)]
    plies.append(_ply(61, cp=peak_cp, phase="endgame", fen=ROOK, win_before=60.0))
    plies.append(_ply(62, cp=peak_cp, phase="endgame"))
    for index, drop in enumerate(drops):
        ply = 63 + 2 * index
        plies.append(_ply(ply, win_drop=drop, phase="endgame", fen=ROOK, best=best, uci="a1a2",
                          win_before=start_win - 5 * index))
        plies.append(_ply(ply + 1, phase="endgame"))
    return _game(plies, game_id=game_id, result=result, opening_name=opening_name)


def test_endgame_opening_thrown():
    settings = Settings()
    won = _endgame_game(1, "win", 250, (0.0, 4.0), opening_cp=-100)
    # Thrown through drops below every quality threshold: the largest, 9, is the decisive move.
    drawn = _endgame_game(2, "draw", 250, (8.0, 9.0, 2.0), opening_cp=50)
    quiet = _endgame_game(3, "loss", 50, (6.0,), opening_name="Sicilian Defence", opening_cp=-30, best="a1a3",
                          start_win=50.0)
    games = [won, drawn, quiet]

    endgames = report.endgames(games, settings)
    assert _stat(endgames["conversion"]) == (pytest.approx(50.0), 2)
    # Endgame moves of the player: 3 + 4 + 2.
    assert _stat(endgames["endgame_drop"]) == (pytest.approx((4.0 + 8.0 + 9.0 + 2.0 + 6.0) / 9), 9)

    openings = report.openings(games, settings)
    assert [(row.name, row.games, row.wins, row.draws, row.losses) for row in openings] == [
        ("Italian Game", 2, 1, 1, 0), ("Sicilian Defence", 1, 0, 0, 1)]
    assert _stat(openings[0].eval_after) == (pytest.approx(-0.25), 2)
    assert _stat(openings[1].eval_after) == (pytest.approx(-0.3), 1)

    thrown = report.thrown_wins(games, settings)
    assert [(row.game_id, row.ply, row.forcing) for row in thrown] == [(2, 65, True)]
    assert thrown[0].win_drop == pytest.approx(9.0)

    # The best move a1a3 is neither a check nor a capture.
    quiet_thrown = _endgame_game(4, "loss", 250, (6.0,), best="a1a3")
    assert [(row.game_id, row.ply, row.forcing) for row in report.thrown_wins([quiet_thrown], settings)] == [
        (4, 63, False)]


# ------------------------------------------------------------ repertoire exits (plan 022 M6 K1)


def _stored_game(conn, profile_id, sans, result, played_at, exit_at=None):
    """An analysed White game with its moves; `exit_at` is (ply, by_player, repertoire moves in SAN)."""
    import json as json_module

    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, color, result, pgn, played_at, analyzed_at,"
        " analysis_engine_key) VALUES (?, ?, 'white', ?, '', ?, ?, 'test-engine')",
        (profile_id, f"g-{played_at}", result, played_at, played_at),
    ).lastrowid
    board = chess.Board()
    played = {}
    for ply, san in enumerate(sans, start=1):
        move = board.parse_san(san)
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before) VALUES (?, ?, ?, ?, ?, ?)",
            (game_id, ply, "white" if board.turn == chess.WHITE else "black", san, move.uci(), board.fen()),
        )
        played[ply] = (san, move.uci())
        board.push(move)
    if exit_at is not None:
        ply, by_player, moves = exit_at
        conn.execute(
            "INSERT INTO repertoire_exits (game_id, ply, by_player, san, uci, repertoire_moves_json)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (game_id, ply, int(by_player), *played[ply], json_module.dumps(moves)),
        )
    return game_id


def test_repertoire_exits(data_dir):
    from chess_coach import db, i18n, repertoire

    settings = Settings.load()
    settings.set("repertoire.check_move", 8)
    settings.set("openings.exits_shown", 5)
    settings.save()
    repertoire.save("white", b"1. e4 e5 2. Nf3 Nc6 *\n", settings)
    t = i18n.translator("en")
    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        # The oldest game, left by the player's 1.d4: outside the last 4 games, so never counted.
        _stored_game(conn, profile_id, ["d4"], "loss", "2026-11-01T00:00:00Z", (1, True, ["e4"]))
        _stored_game(conn, profile_id, ["e4", "e5", "Bc4"], "win", "2026-11-02T00:00:00Z", (3, True, ["Nf3"]))
        _stored_game(conn, profile_id, ["e4", "e5", "Bc4"], "loss", "2026-11-03T00:00:00Z", (3, True, ["Nf3"]))
        _stored_game(conn, profile_id, ["e4", "c5"], "draw", "2026-11-04T00:00:00Z", (2, False, ["e5"]))
        _stored_game(conn, profile_id, ["e4", "e5", "Nf3", "Nc6"], "win", "2026-11-05T00:00:00Z")
        conn.commit()

        lines = report.repertoire_lines(conn, profile_id, settings, 4, t)
        everything = report.repertoire_lines(conn, profile_id, settings, None, t)
    finally:
        conn.close()

    text = "\n".join(lines)
    # Only White has a file.
    assert t("report.repertoire.title", color=t("report.repertoire.white")) in text
    assert t("report.repertoire.title", color=t("report.repertoire.black")) not in text
    # Still in repertoire at move 8: only the last game (1 of 4).
    still = [line for line in lines if t("report.repertoire.still_in", move=8) in line]
    assert len(still) == 1, lines
    assert "25%" in still[0] and t("report.based_on", count=4) in still[0], still[0]
    # The exits, most games first, with who left them.
    rows = [line for line in lines if line.startswith("| ") and ("Bc4" in line or "c5" in line or "d4" in line)]
    assert len(rows) == 2, lines
    cells = [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]
    assert cells[0] == ["2. Bc4", "2. Nf3", t("report.repertoire.you"), "2"], cells
    assert cells[1] == ["1... c5", "1... e5", t("report.repertoire.opponent"), "1"], cells
    # With every game the oldest exit and its game count too.
    all_text = "\n".join(everything)
    assert "| 1. d4 |" in all_text, everything
    assert t("report.based_on", count=5) in all_text, everything


# ------------------------------------------------------------ plan categories footnote (plan 034 M2 K4)
# Assumptions (the criteria do not fix them):
# - `report.render` is reached through `coach report --last 3 --out FILE` (its signature is not in the
#   criteria); the data come from `tools/seed_ui_data.py`, whose one note (game 3, ply 6) has one `ok` review;
# - the catalogues are flat JSON objects key -> string with `{name}` placeholders;
# - a categories-table row is a Markdown table line (starting with `|`) carrying the category label;
# - "under the table" means after that row and before the next Markdown heading.


def _seeded_report_folder(tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"
    folder = tmp_path / "ui-game"
    folder.mkdir()
    result = subprocess.run([sys.executable, "-B", str(script), str(folder)], capture_output=True, text=True,
                            timeout=300)
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    return folder


def _set_review_category(category):
    from chess_coach import db

    conn = db.connect()
    try:
        # The seeded review counts as the note's current one: not older than the note's last edit.
        conn.execute(
            "UPDATE note_reviews SET category = ?, status = 'ok', created_at = ("
            " SELECT n.updated_at FROM notes n WHERE n.game_id = note_reviews.game_id AND n.ply = note_reviews.ply)",
            (category,),
        )
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM note_reviews WHERE category IS ?", (category,)).fetchone()[0] >= 1
    finally:
        conn.close()


def _report_text(folder, name):
    from typer.testing import CliRunner

    from chess_coach.cli import app

    out = folder.parent / name
    result = CliRunner().invoke(app, ["report", "--last", "3", "--out", str(out)])
    assert result.exit_code == 0, result.output
    return out.read_text(encoding="utf-8")


def test_plan_categories_note(tmp_path, monkeypatch):
    import json
    import re
    from pathlib import Path

    import chess_coach

    catalogue = json.loads((Path(chess_coach.__file__).parent / "locales" / "en.json").read_text(encoding="utf-8"))
    assert "report.plan_categories_note" in catalogue, "no report.plan_categories_note key in en.json"
    placeholder = re.compile(r"\{[^{}]*\}")
    note = re.compile(".+?".join(re.escape(part) for part in placeholder.split(catalogue["report.plan_categories_note"])))
    plan_labels = [catalogue["category.aimless_plan"], catalogue["category.ignoring_opponent_plan"]]
    heading = re.compile(r"^#{1,6}\s")

    folder = _seeded_report_folder(tmp_path, monkeypatch)
    settings = Settings.load()
    settings.set("ui.language", "en")
    settings.save()

    # No plan category in the table: no footnote.
    _set_review_category("none")
    without = _report_text(folder, "report-without.md")
    assert not any(line.lstrip().startswith("|") and any(label in line for label in plan_labels)
                   for line in without.splitlines()), without
    assert not note.search(without), without

    # An aimless_plan review: an "Aimless plan" row, and the footnote under the table.
    _set_review_category("aimless_plan")
    text = _report_text(folder, "report-with.md")
    lines = text.splitlines()
    rows = [index for index, line in enumerate(lines)
            if line.lstrip().startswith("|") and catalogue["category.aimless_plan"] in line]
    assert rows, text
    row = rows[0]
    end = next((index for index in range(row + 1, len(lines)) if heading.match(lines[index])), len(lines))
    below = [line for line in lines[row + 1:end] if not line.lstrip().startswith("|")]
    assert any(note.search(line) for line in below), lines[row:end]


# ------------------------------------------------------------ plans section (plan 034 M3 K2, K3)
# Assumptions (the criteria do not fix them), beyond those of the footnote test above:
# - the section heading is a Markdown heading whose whole text is the `report.plans` text;
# - the section runs from that heading to the next Markdown heading;
# - a count "carries its label" when the label and the count (as a whole number) are on the same line;
# - the reviews are placed on the newest two analysed games of the seeded profile, which `--last 3` covers.


def _catalogue(language="en"):
    import json
    from pathlib import Path

    import chess_coach

    path = Path(chess_coach.__file__).parent / "locales" / f"{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _template_pattern(template, **known):
    """A regex for a catalogue text: known placeholders filled in, the others matching any text."""
    import re

    parts = re.split(r"(\{[^{}]*\})", template)
    pattern = ""
    for part in parts:
        match = re.fullmatch(r"\{([^{}:!]*)[^{}]*\}", part)
        if match:
            name = match.group(1)
            pattern += re.escape(str(known[name])) if name in known else ".+?"
        else:
            pattern += re.escape(part)
    return re.compile(pattern)


def _set_plan_reviews(reviews):
    """Replace every note and review with `reviews`: (game index in the window, category, agrees).

    Each review gets its own note on a move of the player, and counts as the note's current review.
    """
    from chess_coach import db

    conn = db.connect()
    try:
        conn.execute("DELETE FROM note_reviews")
        conn.execute("DELETE FROM notes")
        profile_id = conn.execute(
            "SELECT profile_id FROM games WHERE analyzed_at IS NOT NULL ORDER BY played_at DESC LIMIT 1"
        ).fetchone()[0]
        window = conn.execute(
            "SELECT id, color FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL"
            " ORDER BY played_at DESC LIMIT 2",
            (profile_id,),
        ).fetchall()
        assert len(window) == 2, window
        used = {index: 0 for index in range(len(window))}
        for number, (index, category, agrees) in enumerate(reviews):
            game_id, color = window[index]
            plies = [row[0] for row in conn.execute(
                "SELECT ply FROM moves WHERE game_id = ? AND color = ? ORDER BY ply", (game_id, color))]
            assert len(plies) > used[index], plies
            ply = plies[used[index]]
            used[index] += 1
            stamp = "2026-12-01T10:00:00Z"
            conn.execute("INSERT INTO notes (game_id, ply, text, updated_at) VALUES (?, ?, 'Attack the king.', ?)",
                         (game_id, ply, stamp))
            conn.execute(
                "INSERT INTO note_reviews (input_hash, game_id, ply, category, agrees, language, model,"
                " prompt_version, status, text, created_at) VALUES (?, ?, ?, ?, ?, 'en', 'm', 1, 'ok', 't', ?)",
                (f"plans-{number}", game_id, ply, category, agrees, stamp),
            )
        conn.commit()
    finally:
        conn.close()


def _plans_section(text, catalogue):
    import re

    lines = text.splitlines()
    heading = re.compile(r"^#{1,6}\s")
    title = re.compile(r"^#{1,6}\s+" + re.escape(catalogue["report.plans"]) + r"\s*$")
    starts = [index for index, line in enumerate(lines) if title.match(line.strip())]
    assert len(starts) == 1, text
    start = starts[0]
    end = next((index for index in range(start + 1, len(lines)) if heading.match(lines[index])), len(lines))
    return lines[start + 1:end]


def _has_count(section, label, count):
    import re

    number = re.compile(rf"(?<!\d){count}(?!\d)")
    return any(label in line and number.search(line.replace(label, "")) for line in section)


def _english_report_folder(tmp_path, monkeypatch):
    folder = _seeded_report_folder(tmp_path, monkeypatch)
    settings = Settings.load()
    settings.set("ui.language", "en")
    settings.save()
    return folder


def test_plans_section(tmp_path, monkeypatch):
    catalogue = _catalogue()
    assert "report.plans" in catalogue, "no report.plans key in en.json"
    assert "report.plan_agreement" in catalogue, "no report.plan_agreement key in en.json"
    folder = _english_report_folder(tmp_path, monkeypatch)
    # An aimless plan the engine disagrees with, a sound plan it agrees with, a sound plan with no verdict.
    _set_plan_reviews([(0, "aimless_plan", 0), (0, "none", 1), (1, "none", None)])

    section = _plans_section(_report_text(folder, "report-plans.md"), catalogue)

    assert _has_count(section, catalogue["category.aimless_plan"], 1), section
    assert _has_count(section, catalogue["category.ignoring_opponent_plan"], 0), section
    assert _has_count(section, catalogue["game.review.none"], 2), section
    agreement = _template_pattern(catalogue["report.plan_agreement"], agreeing=1, judged=2)
    assert any(agreement.search(line) for line in section), section
    based_on = _template_pattern(catalogue["report.based_on"], count=2)
    assert any(based_on.search(line) for line in section), section


def test_plans_section_empty(tmp_path, monkeypatch):
    catalogue = _catalogue()
    assert "report.plans" in catalogue, "no report.plans key in en.json"
    assert "report.plan_agreement" in catalogue, "no report.plan_agreement key in en.json"
    folder = _english_report_folder(tmp_path, monkeypatch)
    no_data = _template_pattern(catalogue["report.no_data"])
    agreement = _template_pattern(catalogue["report.plan_agreement"])

    # No reviews at all: the section says there is no data, and has no agreement line.
    _set_plan_reviews([])
    empty = _plans_section(_report_text(folder, "report-no-plans.md"), catalogue)
    assert any(no_data.search(line) for line in empty), empty
    assert not any(agreement.search(line) for line in empty), empty

    # Reviews, none with an agreement verdict: the counts show, the agreement line does not (no division by zero).
    _set_plan_reviews([(0, "aimless_plan", None), (1, "none", None)])
    unjudged = _plans_section(_report_text(folder, "report-unjudged-plans.md"), catalogue)
    assert _has_count(unjudged, catalogue["category.aimless_plan"], 1), unjudged
    assert _has_count(unjudged, catalogue["category.ignoring_opponent_plan"], 0), unjudged
    assert _has_count(unjudged, catalogue["game.review.none"], 1), unjudged
    assert not any(agreement.search(line) for line in unjudged), unjudged
    assert not any(no_data.search(line) for line in unjudged), unjudged


# ------------------------------------------- plan 083 AC-05: tension blunders by the SEE rule

# White's only capture, Qxd5, loses the queen to exd5; neither side has a check or another capture.
LOSING_CAPTURE_ONLY = "7k/6pp/4p3/3p4/8/8/8/K2Q4 w - - 0 30"
# White's pawn can take the undefended d5 knight.
WINNING_CAPTURE = "4k3/8/8/3n4/4P3/8/8/4K3 w - - 0 30"


def test_tension_blunder_share_see(data_dir):
    from chess_coach import db

    conn = db.connect()
    try:
        profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('lichess', 'alice')").lastrowid
        game_id = conn.execute(
            "INSERT INTO games (profile_id, source_game_id, color, result, pgn, played_at, analyzed_at,"
            " analysis_engine_key, time_control) VALUES (?, 'g083', 'white', 'loss', '', '2026-12-01',"
            " '2026-12-01', 'test-engine', '600+5')",
            (profile_id,),
        ).lastrowid
        for ply, fen, uci in ((59, LOSING_CAPTURE_ONLY, "a1b1"), (61, WINNING_CAPTURE, "e1d1")):
            board = chess.Board(fen)
            conn.execute(
                "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, time_spent, tension, win_before,"
                " win_after, win_drop, quality) VALUES (?, ?, 'white', ?, ?, ?, 4.0, 1, 60.0, 25.0, 35.0, 'blunder')",
                (game_id, ply, board.san(chess.Move.from_uci(uci)), uci, fen),
            )
        conn.commit()

        def share(see_on):
            settings = Settings()
            settings.set("thresholds.tension_see", see_on)
            return _stat(report.tactics(report.report_games(conn, profile_id, settings, 10), settings)[
                "tension_blunder_share"])

        assert share(True) == (pytest.approx(50.0), 2)
        assert share(False) == (pytest.approx(100.0), 2)
    finally:
        conn.close()
