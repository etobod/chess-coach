"""Plan 054 M1: the Anki, PGN, CSV and JSON exports of one account (AC-06 to AC-11, AC-21)."""

import csv
import datetime as dt
import html
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import chess
import chess.pgn
import pytest

import chess_coach
from chess_coach import db, exports
from chess_coach.i18n import t
from chess_coach.lenses import dictionary, mistakes
from chess_coach.settings import Settings

# Assumptions kept in one place (plan 054 M1 fixes the signatures):
# - `exports.anki(conn, profile_id, settings, language)`, `exports.pgn(conn, profile_id, settings)`,
#   `exports.mistakes_csv(...)` and `exports.profile_json(...)` return text;
# - the data come from `tools/seed_ui_data.py` (profile lichess:alice, five analysed games with real PGNs, its one
#   `ok` explanation stored under the current hash, a note and drills), plus a second account added by hand;
# - texts are compared with the catalogue entries named in the plan, never with fixed wording.

SEED_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "seed_ui_data.py"
FIXTURES = Path(__file__).parent / "fixtures"
ANKI_HEADER = ["#separator:tab", "#html:true", "#notetype:Basic", "#deck:Chess Coach", "#columns:Front\tBack"]
CSV_HEADER = ["date", "opponent", "time_class", "color", "move", "played", "best", "win_drop", "time_spent",
              "quality", "categories", "phase", "fen_before", "game_url"]
NAGS = {"inaccuracy": 6, "mistake": 2, "blunder": 4}
API_KEY = "sk-ant-test-Export0123456789"


@pytest.fixture(scope="module")
def _seeded_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed") / "ui-game"
    folder.mkdir()
    run = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(folder)], capture_output=True, text=True,
                         timeout=300)
    assert run.returncode == 0, run.stderr
    return folder


@pytest.fixture
def conn(_seeded_template, tmp_path, monkeypatch):
    folder = tmp_path / "data"
    shutil.copytree(_seeded_template, folder)
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    connection = db.connect()
    _other_account(connection)
    yield connection
    connection.close()


@pytest.fixture
def no_claude(monkeypatch):
    """Any Claude SDK client made during the test fails it."""
    import anthropic

    def refuse(*args, **kwargs):
        raise AssertionError("an export made a Claude API client")

    monkeypatch.setattr(anthropic, "Anthropic", refuse)


# ------------------------------------------------------------ helpers


def _other_account(conn):
    """chesscom:bob with one analysed game holding a blunder, a mistakes row, a note and a drill."""
    profile_id = conn.execute("INSERT INTO profiles (source, username) VALUES ('chesscom', 'bob')").lastrowid
    text = (FIXTURES / "blunder_game.pgn").read_text(encoding="utf-8")
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, url, played_at, color, result, time_class, opponent_name,"
        " pgn, analyzed_at, analysis_engine_key) VALUES (?, 'bob-1', 'https://www.chess.com/game/live/bob-1',"
        " '2026-12-01T12:00:00Z', 'white', 'loss', 'blitz', 'bob-opponent', ?, '2026-12-02T00:00:00Z', 'e')",
        (profile_id, text)).lastrowid
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, best_move_uci, win_drop, quality)"
        " VALUES (?, 1, 'white', 'e4', 'e2e4', ?, 'd2d4', 30.0, 'blunder')", (game_id, chess.STARTING_FEN))
    conn.execute("INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json)"
                 " VALUES (?, 1, ?, 'hasty_move', 'blunder', '{}')",
                 (game_id, dictionary.CATEGORIES["hasty_move"]))
    conn.execute("INSERT INTO notes (game_id, ply, text) VALUES (?, 1, 'bob note')", (game_id,))
    conn.execute("INSERT INTO drills (game_id, ply, fen, best_move_uci, due_on, source)"
                 " VALUES (?, 1, ?, 'd2d4', '2026-12-01', 'auto')", (game_id, chess.STARTING_FEN))
    conn.commit()


def _alice(conn):
    return conn.execute("SELECT id FROM profiles WHERE source = 'lichess' AND username = 'alice'").fetchone()[0]


def _settings(language="en"):
    settings = Settings.load()
    settings.set("ui.language", language)
    return settings


def _explorer_items(conn, profile_id):
    """The explorer's unfiltered all-time list, page by page."""
    settings = Settings.load()
    found, page = [], 1
    while True:
        result = mistakes.list_mistakes(conn, profile_id, settings, None, None, page=page)
        found.extend(result["items"])
        if page >= result["pages"]:
            return found
        page += 1


def _move(conn, game_id, ply):
    return conn.execute(
        "SELECT color, san, uci, fen_before, best_move_uci, win_drop, quality FROM moves WHERE game_id = ? AND ply = ?",
        (game_id, ply)).fetchone()


def _cards(text):
    lines = text.rstrip("\n").split("\n")
    return lines[:5], lines[5:]


def _ok_explanation(conn, profile_id):
    row = conn.execute(
        "SELECT e.game_id, e.ply, e.text FROM explanations e JOIN games g ON g.id = e.game_id"
        " WHERE e.status = 'ok' AND g.profile_id = ? ORDER BY e.id", (profile_id,)).fetchone()
    assert row is not None, "the seed holds no ok explanation"
    return row


def _url(conn, game_id):
    return conn.execute("SELECT url FROM games WHERE id = ?", (game_id,)).fetchone()[0]


def _card_for(cards, fen, url):
    """The one card of the position `fen` from the game at `url` (a replayed game repeats positions)."""
    found = [card for card in cards if fen in card.split("\t")[0] and html.escape(url) in card.split("\t")[1]]
    assert len(found) == 1, f"{len(found)} cards for {fen}"
    return found[0].split("\t")


def _games(text):
    stream = io.StringIO(text)
    found = []
    while True:
        game = chess.pgn.read_game(stream)
        if game is None:
            return found
        found.append(game)


def _clocks(game):
    return [node.clock() for node in game.mainline()]


def _stored_games(conn, profile_id):
    return conn.execute(
        "SELECT id, color, pgn FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL ORDER BY played_at, id",
        (profile_id,)).fetchall()


# ------------------------------------------------------------ AC-06


def test_anki_header_and_one_card_per_item(conn, no_claude):
    profile_id = _alice(conn)
    game_id, ply, _ = _ok_explanation(conn, profile_id)
    awkward = "First\tsecond\nthird <b>bold</b> & more"
    conn.execute("UPDATE explanations SET text = ? WHERE game_id = ? AND ply = ? AND status = 'ok'",
                 (awkward, game_id, ply))
    conn.commit()
    expected = []
    for item in _explorer_items(conn, profile_id):
        _, _, uci, fen, best, _, _ = _move(conn, item["game_id"], item["ply"])
        if best and best != uci:
            expected.append(fen)
    assert expected, "the seed has no mistake item off the best move"

    header, cards = _cards(exports.anki(conn, profile_id, _settings(), "en"))

    assert header == ANKI_HEADER
    assert [card.split("\t")[0].split("<br>")[0] for card in cards] == [html.escape(fen) for fen in expected]
    assert all(len(card.split("\t")) == 2 for card in cards)
    front, back = _card_for(cards, _move(conn, game_id, ply)[3], _url(conn, game_id))
    assert "<b>" not in back and "&lt;b&gt;bold&lt;/b&gt;" in back
    # Another account's mistakes are not in the deck.
    assert chess.STARTING_FEN not in "\n".join(cards)


# ------------------------------------------------------------ AC-07


def test_anki_card_content(conn, no_claude):
    profile_id = _alice(conn)
    game_id, ply, explanation = _ok_explanation(conn, profile_id)
    color, san, uci, fen, best, drop, _ = _move(conn, game_id, ply)
    assert best and best != uci
    url = conn.execute("SELECT url FROM games WHERE id = ?", (game_id,)).fetchone()[0]
    category = conn.execute("SELECT category FROM mistakes WHERE game_id = ? AND ply = ?",
                            (game_id, ply)).fetchone()[0]
    spend = conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]

    _, cards = _cards(exports.anki(conn, profile_id, _settings(), "en"))

    front, back = _card_for(cards, fen, url)
    side = "white" if chess.Board(fen).turn == chess.WHITE else "black"
    assert t(f"export.anki.to_move.{side}", "en") in front
    assert "https://lichess.org/analysis/standard/" + fen.replace(" ", "_") in front
    best_san = chess.Board(fen).san(chess.Move.from_uci(best))
    assert best_san in back and san in back
    assert f"{drop:.1f}" in back or f"{drop:.0f}" in back
    assert html.escape(t(f"category.{category}", "en")) in back
    assert url and html.escape(url) in back
    assert html.escape(explanation) in back
    assert conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0] == spend


def test_anki_without_explanation_no_call(conn, no_claude):
    profile_id = _alice(conn)
    game_id, ply, explanation = _ok_explanation(conn, profile_id)
    conn.execute("DELETE FROM explanations")
    conn.commit()
    settings = _settings()
    settings.set("ai.api_key", API_KEY)
    settings.set("ai.monthly_budget_usd", 100.0)
    spend = conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]

    _, cards = _cards(exports.anki(conn, profile_id, settings, "en"))

    front, back = _card_for(cards, _move(conn, game_id, ply)[3], _url(conn, game_id))
    assert html.escape(explanation) not in back
    assert conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0] == spend
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'explain' AND state = 'queued'").fetchone()[0] == 0


# ------------------------------------------------------------ AC-08


def _clocked_game(conn, profile_id):
    """An analysed game of alice from a PGN with [%clk], its first move rated a blunder off the best move."""
    text = (FIXTURES / "clock_rapid.pgn").read_text(encoding="utf-8")
    first = next(iter(chess.pgn.read_game(io.StringIO(text)).mainline()))
    board = chess.Board()
    best = next(move for move in board.legal_moves if move != first.move)
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, pgn, analyzed_at,"
        " analysis_engine_key) VALUES (?, 'clocked', '2020-01-01T12:00:00Z', 'white', 'loss', 'rapid', ?,"
        " '2026-12-02T00:00:00Z', 'e')", (profile_id, text)).lastrowid
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, best_move_uci, win_drop, quality)"
        " VALUES (?, 1, 'white', ?, ?, ?, ?, 25.0, 'blunder')",
        (game_id, board.san(first.move), first.move.uci(), board.fen(), best.uci()))
    conn.commit()


def test_pgn_games_headers_moves_clocks(conn):
    profile_id = _alice(conn)
    _clocked_game(conn, profile_id)
    stored = _stored_games(conn, profile_id)
    assert stored, "the seed has no analysed games"

    exported = _games(exports.pgn(conn, profile_id, _settings()))

    assert len(exported) == len(stored)
    for game, (_, _, text) in zip(exported, stored):
        original = chess.pgn.read_game(io.StringIO(text))
        assert dict(game.headers) == dict(original.headers)
        assert list(game.mainline_moves()) == list(original.mainline_moves())
        assert _clocks(game) == _clocks(original)
    assert any(clock is not None for game in exported for clock in _clocks(game)), "the seed has no clocks"
    assert all(game.headers.get("Site") != "https://www.chess.com/game/live/bob-1" for game in exported)


# ------------------------------------------------------------ AC-09


def test_pgn_marks_player_mistakes(conn):
    # Plan 065 AC-11: on nodes without the player's own marks the engine's marks are unchanged. The seed's board
    # marks (game 3, ply 6) are removed here; how they are written is test_pgn_user_marks.
    conn.execute("DELETE FROM annotations")
    conn.commit()
    profile_id = _alice(conn)
    stored = _stored_games(conn, profile_id)

    exported = _games(exports.pgn(conn, profile_id, _settings()))

    rated = arrowed = 0
    for game, (game_id, color, text) in zip(exported, stored):
        original_nodes = list(chess.pgn.read_game(io.StringIO(text)).mainline())
        for ply, node in enumerate(game.mainline(), start=1):
            original = original_nodes[ply - 1]
            row = _move(conn, game_id, ply)
            mover, _, uci, _, best, drop, quality = row if row else (None,) * 7
            if mover == color and quality in NAGS:
                rated += 1
                assert node.nags - original.nags == {NAGS[quality]}, (game_id, ply)
                assert t(f"game.quality.{quality}", "en") in node.comment
                assert f"{drop:.1f}" in node.comment
                arrows = {(a.tail, a.head, a.color) for a in node.arrows()}
                if best and best != uci:
                    arrowed += 1
                    target = chess.parse_square(uci[2:4])
                    assert arrows - {(a.tail, a.head, a.color) for a in original.arrows()} == {
                        (chess.parse_square(best[:2]), chess.parse_square(best[2:4]), "green"),
                        (target, target, "red")}, (game_id, ply)
                else:
                    assert not arrows
            else:
                assert node.nags == original.nags, (game_id, ply)
                assert node.comment == original.comment, (game_id, ply)
    assert rated and arrowed, "the seed has no rated player move off the best move"


# ------------------------------------------------------------ AC-10


def test_csv_rows_match_explorer(conn):
    profile_id = _alice(conn)
    awkward = 'Smith, "The Rook"\nJr.'
    conn.execute("UPDATE games SET opponent_name = ? WHERE profile_id = ?", (awkward, profile_id))
    conn.commit()
    items = _explorer_items(conn, profile_id)
    assert items

    text = exports.mistakes_csv(conn, profile_id, _settings())

    assert text.startswith("﻿")
    assert text.encode("utf-8").startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(text[1:])))
    assert rows[0] == CSV_HEADER
    assert len(rows) == len(items) + 1
    for row, item in zip(rows[1:], items):
        record = dict(zip(CSV_HEADER, row))
        _, _, _, fen, _, _, _ = _move(conn, item["game_id"], item["ply"])
        url = conn.execute("SELECT url FROM games WHERE id = ?", (item["game_id"],)).fetchone()[0]
        assert record["date"] == item["played_at"]
        assert record["opponent"] == awkward
        assert (record["time_class"], record["color"], record["move"], record["played"], record["best"]) == (
            item["time_class"], item["color"], item["move"], item["san"] or "", item["best_san"] or "")
        assert record["quality"] == (item["quality"] or "")
        assert record["categories"] == ";".join(c["key"] for c in item["categories"])
        assert record["phase"] == (item["phase"] or "")
        assert (record["fen_before"], record["game_url"]) == (fen or "", url or "")
        for column in ("win_drop", "time_spent"):
            if item[column] is None:
                assert record[column] == ""
            else:
                assert abs(float(record[column]) - item[column]) < 0.051


# ------------------------------------------------------------ AC-11


def test_profile_json(conn):
    profile_id = _alice(conn)
    settings = _settings()
    settings.set("ai.api_key", API_KEY)
    settings.set("import.contact", "player@example.com")
    settings.save()

    data = json.loads(exports.profile_json(conn, profile_id, settings))

    assert (data["format"], data["version"], data["app_version"]) == (
        "chess-coach-profile", 1, chess_coach.__version__)
    exported_at = dt.datetime.fromisoformat(data["exported_at"].replace("Z", "+00:00"))
    assert exported_at.utcoffset() == dt.timedelta(0)
    assert data["profile"] == {"source": "lichess", "username": "alice"}
    conn.row_factory = None
    cursor = conn.execute("SELECT * FROM games WHERE profile_id = ?", (profile_id,))
    columns = [c[0] for c in cursor.description]
    stored = {row[0]: dict(zip(columns, row)) for row in cursor.fetchall()}
    assert sorted(game["id"] for game in data["games"]) == sorted(stored)
    for game in data["games"]:
        assert {key: game[key] for key in columns} == stored[game["id"]]
        moves = conn.execute("SELECT ply, eval_before_cp, eval_before_mate, win_before, win_drop, quality,"
                             " clock_after, time_spent FROM moves WHERE game_id = ? ORDER BY ply",
                             (game["id"],)).fetchall()
        assert [(m["ply"], m["eval_before_cp"], m["eval_before_mate"], m["win_before"], m["win_drop"],
                 m["quality"], m["clock_after"], m["time_spent"]) for m in game["moves"]] == [tuple(m) for m in moves]
        found = conn.execute("SELECT ply, category, details_json FROM mistakes WHERE game_id = ? ORDER BY ply, id",
                             (game["id"],)).fetchall()
        assert [(m["ply"], m["category"], m["details"]) for m in game["mistakes"]] == [
            (ply, category, json.loads(details) if details else None) for ply, category, details in found]
        notes = conn.execute("SELECT ply, text FROM notes WHERE game_id = ? ORDER BY ply", (game["id"],)).fetchall()
        assert [(n["ply"], n["text"]) for n in game["notes"]] == [tuple(n) for n in notes]
    assert any(game["notes"] for game in data["games"]), "the seed has no note"
    drills = conn.execute("SELECT d.id FROM drills d JOIN games g ON g.id = d.game_id WHERE g.profile_id = ?",
                          (profile_id,)).fetchall()
    assert drills, "the seed has no drills"
    assert sorted(d["id"] for d in data["drills"]) == sorted(row[0] for row in drills)
    text = json.dumps(data)
    assert "bob" not in text
    assert API_KEY not in text and "player@example.com" not in text
    assert not ({"settings", "ai.api_key"} & set(data))


# ------------------------------------------------------------ AC-21


def test_polish_texts(conn):
    profile_id = _alice(conn)
    for key in ("export.anki.to_move.white", "export.anki.prompt", "game.quality.blunder"):
        assert t(key, "pl") != t(key, "en"), key

    _, cards = _cards(exports.anki(conn, profile_id, _settings("pl"), "pl"))
    fronts = "\n".join(card.split("\t")[0] for card in cards)
    sides = {"white" if chess.Board(html.unescape(card.split("<br>")[0])).turn else "black" for card in cards}
    for side in sides:
        assert html.escape(t(f"export.anki.to_move.{side}", "pl")) in fronts
    assert fronts.count(html.escape(t("export.anki.prompt", "pl"))) == len(cards)

    exported = exports.pgn(conn, profile_id, _settings("pl"))
    comments = [node.comment for game in _games(exported) for node in game.mainline() if node.nags]
    assert comments
    polish = {t(f"game.quality.{quality}", "pl") for quality in NAGS}
    english = {t(f"game.quality.{quality}", "en") for quality in NAGS}
    assert all(any(name in comment for name in polish) for comment in comments)
    assert not any(name in comment for comment in comments for name in english - polish)


# ------------------------------------------------------------ plan 065 M5: the player's own board marks

# Assumptions kept in one place (AC-11, AC-12 fix the format; the marks are stored through `annotations.save_marks`):
# - the seed's third game is alice's Black game whose ply 6 (3...Qg5) is a rated player move off the best move,
#   so its node carries the engine's `[%cal G<best>] [%csl R<target>]`;
# - the colour letters are primary Y, alert R, info B, extra G.


def _third_game(conn):
    return conn.execute("SELECT id FROM games ORDER BY id LIMIT 1 OFFSET 2").fetchone()[0]


def _exported_game(conn, profile_id, game_id):
    # The export holds the analysed games in the order `_stored_games` reads them.
    ids = [row[0] for row in _stored_games(conn, profile_id)]
    assert game_id in ids, f"game {game_id} is not an analysed game of the profile"
    exported = _games(exports.pgn(conn, profile_id, _settings()))
    assert len(exported) == len(ids)
    return exported[ids.index(game_id)]


def _comments(game):
    return [game.comment] + [node.comment for node in game.mainline()]


def _mark(kind, orig, dest, colour):
    return {"kind": kind, "orig": orig, "dest": dest, "colour": colour}


def test_pgn_user_marks(conn):
    from chess_coach import annotations

    settings = _settings()
    profile_id = _alice(conn)
    game_id = _third_game(conn)
    mover, uci, best = conn.execute("SELECT color, uci, best_move_uci FROM moves WHERE game_id = ? AND ply = 6",
                                    (game_id,)).fetchone()
    assert best and best[:4] != uci, "ply 6 of the third game is not off the best move"
    target = uci[2:4]

    # Without any mark: the export as before the plan.
    for ply in annotations.marks_of(conn, game_id):
        annotations.save_marks(conn, game_id, ply, [], settings)
    before = _comments(_exported_game(conn, profile_id, game_id))
    engine = f"[%cal G{best[:4]}] [%csl R{target}]"
    assert before[6].endswith(engine), before[6]

    annotations.save_marks(conn, game_id, 0, [_mark("circle", "e4", "e4", "info")], settings)
    annotations.save_marks(conn, game_id, 1, [_mark("arrow", "d2", "d4", "extra"),
                                              _mark("arrow", "b1", "c3", "alert")], settings)
    annotations.save_marks(conn, game_id, 6, [
        _mark("arrow", "f3", "g5", "primary"),
        _mark("circle", "f7", "f7", "alert"),
        _mark("arrow", best[:2], best[2:4], "extra"),     # the engine's green arrow: not written again
        _mark("circle", target, target, "alert"),         # the engine's red square: not written again
        _mark("circle", "h7", "h7", "info"),
    ], settings)

    after = _comments(_exported_game(conn, profile_id, game_id))

    # Position 0: the game's first comment.
    assert after[0] == (f"{before[0]} [%csl Be4]" if before[0] else "[%csl Be4]")
    # Arrows in one `[%cal]`, sorted as stored (kind, orig, dest).
    assert after[1] == (f"{before[1]} [%cal Rb1c3,Gd2d4]" if before[1] else "[%cal Rb1c3,Gd2d4]")
    # After the engine's commands; marks equal to the engine's left out.
    assert after[6] == f"{before[6]} [%cal Yf3g5] [%csl Rf7,Bh7]"
    # Every node without user marks is unchanged.
    assert [c for i, c in enumerate(after) if i not in (0, 1, 6)] == [
        c for i, c in enumerate(before) if i not in (0, 1, 6)]


def test_profile_json_annotations(conn):
    from chess_coach import annotations

    settings = _settings()
    profile_id = _alice(conn)
    game_id = _third_game(conn)
    annotations.save_marks(conn, game_id, 6, [_mark("circle", "f7", "f7", "alert"),
                                              _mark("arrow", "f3", "g5", "primary")], settings)
    annotations.save_marks(conn, game_id, 2, [_mark("circle", "e5", "e5", "extra"),
                                              _mark("arrow", "d7", "d5", "info")], settings)

    data = json.loads(exports.profile_json(conn, profile_id, settings))

    by_id = {game["id"]: game for game in data["games"]}
    assert by_id[game_id]["annotations"] == [
        {"game_id": game_id, "ply": 2, "kind": "arrow", "orig": "d7", "dest": "d5", "colour": "info"},
        {"game_id": game_id, "ply": 2, "kind": "circle", "orig": "e5", "dest": "e5", "colour": "extra"},
        {"game_id": game_id, "ply": 6, "kind": "arrow", "orig": "f3", "dest": "g5", "colour": "primary"},
        {"game_id": game_id, "ply": 6, "kind": "circle", "orig": "f7", "dest": "f7", "colour": "alert"},
    ]
    assert all(game["annotations"] == [] for gid, game in by_id.items() if gid != game_id)
