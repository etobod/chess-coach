"""Plan 019 M6 K4, K5, K7: `coach report` writes the Markdown report."""

import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import chess
import pytest
from typer.testing import CliRunner

import chess_coach
from chess_coach import db
from chess_coach.cli import app
from chess_coach.settings import Settings

runner = CliRunner()

# Assumptions kept in one place (the criteria do not fix them):
# - the command is `coach report` of the Typer `app` in `chess_coach.cli`, with the
#   options `--last N` and `--out FILE`; the data folder comes from CHESS_COACH_DATA;
# - `tools/seed_ui_data.py <folder>` seeds a current profile with three analysed games,
#   one of them `black_blunder_game.pgn` (Site .../blund002, so its `source_game_id`
#   contains "blund002"), where 3...Qg5 is ply 6 and is the player's blunder;
# - the catalogues are flat JSON objects key -> string, with `{name}` placeholders;
# - section headings are Markdown ATX headings (`#` ... `######`); each heading's
#   text is a `report.*` catalogue text, its placeholders filled in;
# - the "based on N games" text of a category row is a `report.*` text with a
#   placeholder whose English wording contains "based on" (the plan's wording);
# - an entry of the blunder list is one Markdown table row (a line starting with
#   `|`) or one paragraph (text between blank lines);
# - the game link of a blunder is the game's own URL (".../blund002") or the
#   app's game page (`/games/<id>`);
# - the move played is shown in SAN (`Qg5`) or UCI (`d8g5`).
# Text is matched against the catalogues, never against hard-coded wording.

ROOT = Path(__file__).resolve().parents[1]
SEED_SCRIPT = ROOT / "tools" / "seed_ui_data.py"
LOCALES = Path(chess_coach.__file__).parent / "locales"
SECTIONS = 7  # Summary, Tactics, Endgames, Opening, Thrown wins, Categories, Blunders
BLUNDER_PLY = 6  # 3...Qg5
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
PLACEHOLDER = re.compile(r"\{[^{}]*\}")


def _catalogue(language):
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def _report_texts(catalogue):
    return {key: value for key, value in catalogue.items() if key.startswith("report.")}


def _template(value, group=r".+?"):
    """A regex for a catalogue text with its placeholders filled in."""
    parts = PLACEHOLDER.split(value)
    return group.join(re.escape(part) for part in parts)


def _headings(text):
    return [match.group(1) for line in text.splitlines() if (match := HEADING.match(line))]


def _heading_keys(heading, texts):
    return [key for key, value in texts.items() if re.fullmatch(_template(value), heading)]


def _blunder_fen_board():
    board = chess.Board()
    for san in ["e4", "e5", "Nf3", "Nc6", "Bc4"]:
        board.push_san(san)
    return board.board_fen()


def _entries_with(text, needle):
    """The table rows or paragraphs of the report that contain `needle`."""
    entries = []
    for paragraph in re.split(r"\n\s*\n", text):
        if needle not in paragraph:
            continue
        rows = [line for line in paragraph.splitlines() if line.lstrip().startswith("|")]
        if rows:
            entries.extend(row for row in rows if needle in row)
        else:
            entries.append(paragraph)
    return entries


@pytest.fixture(scope="module")
def seeded_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("seed") / "ui-game"
    folder.mkdir()
    result = subprocess.run([sys.executable, "-B", str(SEED_SCRIPT), str(folder)],
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stderr
    return folder


@pytest.fixture
def seeded(seeded_template, tmp_path, monkeypatch):
    """A copy of the seeded data folder, named through CHESS_COACH_DATA."""
    folder = tmp_path / "data"
    shutil.copytree(seeded_template, folder)
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    return folder


def _set_language(language):
    settings = Settings.load()
    settings.set("ui.language", language)
    settings.save()


def _blunder_game(folder):
    """(game id, category key) of the player's 3...Qg5 in black_blunder_game.pgn."""
    conn = sqlite3.connect(folder / "coach.sqlite3")
    try:
        row = conn.execute(
            "SELECT g.id, m.category FROM games g JOIN mistakes m ON m.game_id = g.id"
            " WHERE g.source_game_id LIKE '%blund002%' AND m.ply = ?",
            (BLUNDER_PLY,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "the seeded black_blunder_game.pgn has no mistakes row for 3...Qg5"
    return row


def _write_report(folder, name):
    out = folder.parent / name
    result = runner.invoke(app, ["report", "--last", "3", "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert out.exists(), result.output
    return out.read_text(encoding="utf-8")


def test_report_file(seeded):
    english = _catalogue("en")
    texts = _report_texts(english)
    _set_language("en")
    game_id, category = _blunder_game(seeded)
    category_name = english[f"category.{category}"]

    report = _write_report(seeded, "report.md")

    # Every section has its heading, each a report.* text.
    headings = _headings(report)
    for heading in headings:
        assert _heading_keys(heading, texts), (heading, "heading not from report.* texts")
    assert len(set(headings)) >= SECTIONS, headings

    # The player's 3...Qg5 is in the blunder list, with its game link, move and category.
    entries = _entries_with(report, _blunder_fen_board())
    assert entries, "no blunder entry with the FEN before 3...Qg5"
    links = ("blund002", f"/games/{game_id}")
    listed = [entry for entry in entries
              if any(link in entry for link in links)
              and ("Qg5" in entry or "d8g5" in entry)
              and category_name in entry]
    assert listed, entries

    # The category table: that category's row carries a "based on N games" count.
    based_on = [value for value in texts.values()
                if PLACEHOLDER.search(value) and "based on" in value.lower()]
    assert based_on, "no report.* 'based on' text in en.json"
    rows = [line for line in report.splitlines()
            if line.lstrip().startswith("|") and category_name in line
            and _blunder_fen_board() not in line]
    counts = [int(found.group(1))
              for row in rows for value in based_on
              for found in re.finditer(_template(value, r"(\d+)"), row)]
    assert counts and all(count >= 1 for count in counts), rows


def test_report_polish(seeded):
    english, polish = _catalogue("en"), _catalogue("pl")
    en_texts, pl_texts = _report_texts(english), _report_texts(polish)

    # Every report.* key exists in both catalogues.
    assert en_texts, "en.json has no report.* texts"
    assert set(en_texts) == set(pl_texts)

    _, category = _blunder_game(seeded)
    _set_language("en")
    english_report = _write_report(seeded, "report-en.md")
    _set_language("pl")
    polish_report = _write_report(seeded, "report-pl.md")

    # Same headings in the same order, each the Polish text of the English heading's key.
    en_headings, pl_headings = _headings(english_report), _headings(polish_report)
    assert len(en_headings) >= SECTIONS, en_headings
    assert len(pl_headings) == len(en_headings), (en_headings, pl_headings)
    changed = 0
    for en_heading, pl_heading in zip(en_headings, pl_headings):
        keys = _heading_keys(en_heading, en_texts)
        assert keys, (en_heading, "English heading not from report.* texts")
        assert any(re.fullmatch(_template(pl_texts[key]), pl_heading) for key in keys), (
            pl_heading, {key: pl_texts[key] for key in keys})
        changed += en_heading != pl_heading
    assert changed, "no heading changed language"

    # Category names are the Polish texts.
    key = f"category.{category}"
    assert polish[key] in polish_report
    if english[key] != polish[key]:
        assert english[key] not in polish_report


def _add_profile(source, username):
    """Insert one profile row without games."""
    conn = db.connect()
    try:
        columns = {"source": source, "username": username}
        for _cid, name, col_type, notnull, default, pk in conn.execute(
            "PRAGMA table_info(profiles)"
        ).fetchall():
            if name in columns or pk or not notnull or default is not None:
                continue
            kind = (col_type or "").upper()
            if "INT" in kind:
                columns[name] = 0
            elif "REAL" in kind or "FLOA" in kind or "DOUB" in kind:
                columns[name] = 0.0
            else:
                columns[name] = "x"
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        conn.execute(f"INSERT INTO profiles ({names}) VALUES ({marks})", list(columns.values()))
        conn.commit()
    finally:
        conn.close()


def test_report_empty(data_dir):
    texts = _report_texts(_catalogue("en"))
    _add_profile("lichess", "alice")
    settings = Settings.load()
    settings.set("profiles.current", "lichess:alice")
    settings.set("ui.language", "en")
    settings.save()

    result = runner.invoke(app, ["report"])

    assert result.exit_code == 0, result.output
    assert result.exception is None, result.exception
    output = result.output.strip()
    assert output, "the report says nothing about having no analysed games"
    # The message is a report.* text, not a report of empty numbers.
    assert any(re.search(_template(value), output) for value in texts.values()
               if PLACEHOLDER.sub("", value).strip()), output
    assert _blunder_fen_board() not in output


def test_report_runs_queued_recompute(seeded):
    # Plan 019 final review: `coach settings set` only queues the recompute; in a CLI-only
    # setup `coach report` runs it first, so it never shows the old qualities.
    _set_language("en")
    result = runner.invoke(app, ["settings", "set", "thresholds.blunder_pp", "50"])
    assert result.exit_code == 0, result.output
    conn = sqlite3.connect(seeded / "coach.sqlite3")
    try:
        assert conn.execute("SELECT state FROM jobs WHERE kind = 'lenses'").fetchall() == [("queued",)]
    finally:
        conn.close()

    _write_report(seeded, "report.md")

    conn = sqlite3.connect(seeded / "coach.sqlite3")
    try:
        assert conn.execute("SELECT state FROM jobs WHERE kind = 'lenses'").fetchall() == [("done",)]
        quality = conn.execute(
            "SELECT m.quality FROM moves m JOIN games g ON g.id = m.game_id"
            " WHERE g.source_game_id LIKE '%blund002%' AND m.ply = ?", (BLUNDER_PLY,)).fetchone()[0]
    finally:
        conn.close()
    assert quality == "mistake"


def test_report_warns_when_recompute_fails(seeded, monkeypatch):
    # Plan 019 final review round 2: a recompute the report runs and that fails is not silent.
    from chess_coach import jobs

    _set_language("en")
    result = runner.invoke(app, ["settings", "set", "thresholds.blunder_pp", "50"])
    assert result.exit_code == 0, result.output

    def broken(params, conn, settings, progress):
        raise RuntimeError("boom")

    monkeypatch.setitem(jobs.RUNNERS, "lenses", broken)
    out = seeded.parent / "report.md"
    result = runner.invoke(app, ["report", "--last", "3", "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert out.exists()
    assert "could not be recomputed" in result.stderr
