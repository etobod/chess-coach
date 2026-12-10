import json
import os
import re
import sys

import httpx
from typer.testing import CliRunner

from chess_coach import db as db_module
from chess_coach.cli import app
from chess_coach.settings import Settings
from chess_coach.sources import http
from test_analysis import (
    BLUNDER_ID,
    BLUNDER_PLIES,
    MATE_ID,
    _analyzed_at,
    _blunder_scores,
    _blunder_setup,
    _game_id,
    _go_count,
    _lichess_game,
    _mate_scores,
    _setup,
)
from test_engine_setup import FAKE_BINARY, RELEASE_URL, _archives, _files_under, _release_json

runner = CliRunner()

# API assumptions kept in one place (the milestone does not fix them):
# - the commands are `coach setup` and `coach analyze` of the Typer `app` in
#   `chess_coach.cli`, invoked as `["setup"]` and `["analyze", ...]`;
# - `--profile` takes `<source>:<nick>` as in `coach sync`; without it every
#   profile's pending games are analysed;
# - the engine is found through `engine.path` (the fake engine wrapper, as in
#   tests/test_analysis.py) or in `<data>/engine/`;
# - all HTTP goes through `PoliteClient(settings, conn, transport=..., sleep=...)`,
#   so the tests swap in an `httpx.MockTransport` by wrapping its `__init__`;
# - the summary gives each count next to its word, either "<word>: <n>" /
#   "<word> <n>" or "<n> <word>"; the words are "game(s) analysed/analyzed",
#   "blunder(s)", "mistake(s)", "inaccuracy/inaccuracies". Only the numbers
#   next to them are checked, not the wording around them (TEST-PLAN (e)).


# ------------------------------------------------------------------ helpers


GAMES_WORD = r"(?:games?\s+analy[sz]ed|analy[sz]ed\s+games?|games?)"
BLUNDERS_WORD = r"blunders?"
MISTAKES_WORD = r"mistakes?"
INACCURACIES_WORD = r"inaccurac(?:y|ies)"


def _count_in(output, word):
    """The number printed next to `word` (a regex), case-insensitive."""
    text = output.lower()
    after = re.search(rf"\b{word}\b\s*[:=]?\s*(\d+)\b", text)
    if after:
        return int(after.group(1))
    before = re.search(rf"\b(\d+)\s+{word}\b", text)
    assert before is not None, f"no count next to {word!r} in:\n{output}"
    return int(before.group(1))


def _mock_http(monkeypatch, handler):
    original_init = http.PoliteClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["sleep"] = lambda seconds: None
        original_init(self, *args, **kwargs)

    def no_network(self, request):
        raise AssertionError(f"real network request: {request.url}")

    monkeypatch.setattr(http.PoliteClient, "__init__", init)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)


def _analyze_jobs():
    conn = db_module.connect()
    try:
        rows = conn.execute(
            "SELECT state, stats_json FROM jobs WHERE kind = 'analyze' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return [(row[0], row[1]) for row in rows]


def _game_analyzed_at(source_game_id):
    conn = db_module.connect()
    try:
        return _analyzed_at(conn, _game_id(conn, source_game_id))
    finally:
        conn.close()


def _set_contact(value):
    settings = Settings.load()
    settings.set("import.contact", value)
    settings.save()


# -------------------------------------------------------------------- tests


def test_analyze_last(data_dir, tmp_path, fixtures_dir):
    # Two games: the blunder game is the newest, the mate game the older one.
    blunder = _lichess_game(
        fixtures_dir, "blunder_game.pgn", BLUNDER_ID, 1795000000000, "resign", "white"
    )
    mate = _lichess_game(
        fixtures_dir, "mate_game.pgn", MATE_ID, 1794000000000, "mate", "white"
    )
    scores = dict(_mate_scores(fixtures_dir))
    scores.update(_blunder_scores(fixtures_dir))
    _, count_file, _ = _setup(tmp_path, fixtures_dir, scores, [blunder, mate])

    result = runner.invoke(app, ["analyze", "--last", "1", "--profile", "lichess:alice"])

    assert result.exit_code == 0, result.output

    # Only the newest game was analysed, every one of its positions once.
    assert _game_analyzed_at(BLUNDER_ID) is not None
    assert _game_analyzed_at(MATE_ID) is None
    assert _go_count(count_file) == BLUNDER_PLIES + 1

    # The summary: 1 game, its one blunder (3... Qg5), no mistakes or inaccuracies.
    assert _count_in(result.output, GAMES_WORD) == 1
    assert _count_in(result.output, BLUNDERS_WORD) == 1
    assert _count_in(result.output, MISTAKES_WORD) == 0
    assert _count_in(result.output, INACCURACIES_WORD) == 0

    # One `analyze` job, done, with the timing of the positions the engine evaluated.
    jobs = _analyze_jobs()
    assert len(jobs) == 1
    state, stats_json = jobs[0]
    assert state == "done"
    stats = json.loads(stats_json)
    assert stats["engine_positions"] == BLUNDER_PLIES + 1
    assert isinstance(stats["seconds_per_position"], float)
    assert stats["seconds_per_position"] > 0


def test_rerun_skips(data_dir, tmp_path, fixtures_dir):
    _, count_file, _ = _blunder_setup(tmp_path, fixtures_dir)

    first = runner.invoke(app, ["analyze"])
    assert first.exit_code == 0, first.output
    assert _count_in(first.output, GAMES_WORD) == 1
    go_after_first = _go_count(count_file)
    assert go_after_first == BLUNDER_PLIES + 1

    second = runner.invoke(app, ["analyze"])

    assert second.exit_code == 0, second.output
    assert _count_in(second.output, GAMES_WORD) == 0
    # Nothing reached the engine again.
    assert _go_count(count_file) == go_after_first


def test_no_engine(data_dir, tmp_path, fixtures_dir):
    # A profile with a pending game, but no engine: no `engine.path` and
    # nothing in <data>/engine/.
    settings, count_file, _ = _blunder_setup(tmp_path, fixtures_dir)
    settings.set("engine.path", "")
    settings.save()
    assert _files_under(data_dir / "engine") == []

    result = runner.invoke(app, ["analyze"])

    assert result.exit_code == 1, result.output
    assert "coach setup" in result.output
    assert _go_count(count_file) == 0
    assert _game_analyzed_at(BLUNDER_ID) is None


def test_setup(data_dir, tmp_path, monkeypatch):
    _set_contact("player@example.org")
    archives = _archives()
    release = _release_json(archives)
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url == RELEASE_URL:
            return httpx.Response(200, json=release)
        if url in archives:
            body = archives[url]
            return httpx.Response(
                200, content=body, headers={"Content-Length": str(len(body))}
            )
        return httpx.Response(404)

    _mock_http(monkeypatch, handler)

    # --- no engine yet: it is downloaded from the mocked release
    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 0, result.output
    assert RELEASE_URL in requested
    assert len([url for url in requested if url in archives]) == 1
    engines = [
        path for path in _files_under(data_dir / "engine") if path.read_bytes() == FAKE_BINARY
    ]
    assert len(engines) == 1
    assert os.access(engines[0], os.X_OK)

    # --- a configured engine: its path is printed and nothing is requested
    name = "stockfish.exe" if sys.platform == "win32" else "stockfish"
    configured = tmp_path / "custom" / name
    configured.parent.mkdir(parents=True)
    configured.write_bytes(FAKE_BINARY)
    configured.chmod(0o755)
    settings = Settings.load()
    settings.set("engine.path", str(configured))
    settings.save()
    requested.clear()

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 0, result.output
    # A long path may be wrapped by the console; compare without line breaks.
    assert str(configured) in result.output.replace("\r", "").replace("\n", "")
    assert requested == []
