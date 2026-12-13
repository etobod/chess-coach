"""Plan 049 M6: the /report page (AC-01, AC-09, AC-10 and the page parts of AC-02 to AC-05)."""

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db, i18n
from chess_coach.settings import Settings
from chess_coach.web import report_view
from chess_coach.web.app import create_app

BASE_URL = "http://127.0.0.1:8765"
START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
TEMPLATE = Path(chess_coach.__file__).parent / "web" / "templates" / "report.html"
LOCALES = Path(chess_coach.__file__).parent / "locales"


def _today():
    return datetime.now(timezone.utc).date()


def _last_monday(today):
    return today - timedelta(days=today.weekday() + 7)


@pytest.fixture
def conn(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    connection = db.connect()
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
    connection.commit()
    yield connection
    connection.close()


def _client(data_dir):
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _game(conn, source_id, day, result="win", rating=1500, mistakes=()):
    """An analysed rapid White game on `day`; `mistakes` as (ply, lens, category, win_drop)."""
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, player_rating, pgn,"
        " analyzed_at) VALUES (1, ?, ?, 'white', ?, 'rapid', ?, '', '2026-01-01T00:00:00Z')",
        (source_id, f"{day.isoformat()}T12:00:00Z", result, rating),
    ).lastrowid
    for ply, lens, category, drop in mistakes:
        conn.execute(
            "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop, quality)"
            " VALUES (?, ?, 'white', 'e4', 'e2e4', ?, 80, ?, ?, 'blunder')",
            (game_id, ply, START, 80 - drop, drop),
        )
        conn.execute(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, ?, ?, 'x', ?)",
            (game_id, ply, lens, category, json.dumps({})),
        )
    conn.commit()
    return game_id


def _answer(conn, game_id, day):
    drill_id = conn.execute(
        "INSERT INTO drills (game_id, ply, fen, source, best_move_uci, box, due_on) VALUES (?, 1, ?, 'auto', 'e2e4',"
        " 1, ?)", (game_id, START, day.isoformat()),
    ).lastrowid
    conn.execute("INSERT INTO drill_answers (drill_id, answered_on, correct, hints) VALUES (?, ?, 1, 0)",
                 (drill_id, day.isoformat()))
    conn.commit()


def _attr(html, name):
    return re.search(rf'<[^>]*\b{name}\b[^>]*>', html)


def _href(html, name):
    tag = _attr(html, name)
    return re.search(r'href="([^"]*)"', tag.group(0)).group(1) if tag else None


def test_week_navigation_view(conn):
    """AC-01: with today Wednesday 2026-12-16 the page opens on 7-13 December; ?week= picks its week, kept
    between the earliest analysed week and the last completed week; Next is absent on the last week and
    Previous on the earliest."""
    _game(conn, "a", date(2026, 11, 4))
    _game(conn, "b", date(2026, 12, 9))
    settings, t = Settings(), i18n.translator("en")
    today = date(2026, 12, 16)

    def shown(query):
        return report_view.view(conn, 1, query, settings, t, today=today)

    last = shown({})
    assert last["range"] == "7 December – 13 December 2026"
    assert last["week_number"] == 50
    assert last["next"] is None and last["previous"] == "?week=2026-11-30"
    for bad in ({"week": "junk"}, {"week": "2026-12-15"}, {"week": "2031-01-01"}, {"week": "２０２６-12-01"}):
        assert shown(bad)["range"] == last["range"], bad
    middle = shown({"week": "2026-11-19"})
    assert middle["range"] == "16 November – 22 November 2026"
    assert (middle["previous"], middle["next"]) == ("?week=2026-11-09", "?week=2026-11-23")
    first = shown({"week": "2020-01-01"})
    assert first["range"] == "2 November – 8 November 2026"
    assert first["previous"] is None and first["next"] == "?week=2026-11-09"


def test_page_week(conn, data_dir):
    """AC-02 to AC-05 on the page: the tiles, the win% bar, a priority with its exercise link, and the
    before/after rows; Next is absent on the last completed week."""
    today = _today()
    monday = _last_monday(today)
    before = monday - timedelta(days=14)
    old = _game(conn, "old", before, result="loss", rating=1480,
                mistakes=((11, "tactics", "missed_opponent_threat", 40),))
    _answer(conn, old, monday - timedelta(days=1))
    _game(conn, "w1", monday, result="win", rating=1500,
          mistakes=((11, "tactics", "missed_opponent_threat", 30), (13, "plans", "aimless_plan", 10)))
    _game(conn, "w2", monday + timedelta(days=2), result="loss", rating=1490)

    page = _client(data_dir).get("/report")
    assert page.status_code == 200
    html = page.text
    assert "data-weekly" in html
    assert _href(html, "data-week-next") is None
    assert _href(html, "data-week-previous") == f"?week={(monday - timedelta(days=7)).isoformat()}"
    games = re.search(r'data-tile="games">\s*<div class="wr__number">(\d+)', html)
    assert games and games.group(1) == "2"
    assert "1–0–1" in html
    assert "1500 → 1490" in html
    assert 'data-lens="tactics"' in html and 'data-lens="plans"' in html
    assert 'data-priority="missed_opponent_threat"' in html
    links = dict(re.findall(r'data-priority="([^"]+)".*?href="([^"]*)" data-exercise-link', html, re.S))
    assert links["missed_opponent_threat"] == "/train"
    assert "/mistakes?lens=plans" in links.values()
    for key in ("tactics_errors", "thrown_per_10", "eval_after_opening", "seconds_per_move"):
        assert f'data-ba-row="{key}"' in html
    assert html.count("data-no-data") == 2
    assert 'data-verdict="better"' in html


def test_empty_states(conn, data_dir):
    """AC-09: no analysed game gives data-empty="no_games"; a week without games keeps its navigation."""
    page = _client(data_dir).get("/report")
    assert 'data-empty="no_games"' in page.text
    today = _today()
    _game(conn, "early", _last_monday(today) - timedelta(days=14))
    page = _client(data_dir).get("/report")
    assert 'data-empty="no_week_games"' in page.text
    assert _href(page.text, "data-week-previous") is not None
    assert _href(page.text, "data-week-next") is None


def test_no_account(data_dir):
    """AC-09: with no account /report renders the empty page."""
    data_dir.mkdir(parents=True, exist_ok=True)
    page = _client(data_dir).get("/report")
    assert page.status_code == 200
    assert "data-weekly" not in page.text
    assert "data-empty-state" in page.text


def test_polish(conn, data_dir):
    """AC-10: Polish section titles and nav item; the English nav item reads Weekly report."""
    today = _today()
    _game(conn, "w1", _last_monday(today) + timedelta(days=1), mistakes=((11, "tactics", "missed_opponent_threat", 30),))
    page = _client(data_dir).get("/report")
    assert "Weekly report" in page.text
    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()
    page = _client(data_dir).get("/report")
    for text in ("Raport tygodniowy", "Twój tydzień", "Priorytety na następny tydzień", "Przed treningiem i po"):
        assert text in page.text, text


def test_template_keys():
    """AC-10: every weekly.* key the template names exists in both catalogues, with all plural forms."""
    source = TEMPLATE.read_text(encoding="utf-8")
    catalogues = {name: json.loads((LOCALES / f"{name}.json").read_text(encoding="utf-8")) for name in ("en", "pl")}
    plain = set(re.findall(r"t\('(weekly\.[a-z_.]+)'", source))
    plurals = set(re.findall(r"plural\('(weekly\.[a-z_.]+)'", source))
    built = set(re.findall(r"'(weekly\.[a-z_.]+\.)' ~", source))
    assert plain and plurals and built
    for name, texts in catalogues.items():
        for key in plain:
            assert key in texts, (name, key)
        for key in plurals:
            for form in ("one", "few", "many"):
                assert f"{key}.{form}" in texts, (name, key, form)
        for prefix in built:
            assert any(found.startswith(prefix) for found in texts), (name, prefix)
    for prefix, values in (("weekly.exercise.", ("tactics", "opening", "endgames", "plans", "other")),
                           ("weekly.cta.", ("tactics", "opening", "endgames", "plans", "other")),
                           ("weekly.verdict.", ("better", "worse", "same")),
                           ("weekly.ba.row.", ("tactics_errors", "thrown_per_10", "eval_after_opening",
                                               "seconds_per_move"))):
        for name, texts in catalogues.items():
            for value in values:
                assert prefix + value in texts, (name, prefix + value)
    assert catalogues["en"]["nav.report"] == "Weekly report"
    assert catalogues["pl"]["nav.report"] == "Raport tygodniowy"


def test_before_after_note(conn, data_dir):
    """AC-05: with no training start the page shows the note in place of the before/after rows."""
    _game(conn, "w1", _last_monday(_today()) + timedelta(days=1))
    html = _client(data_dir).get("/report").text
    assert "data-ba-none" in html
    assert "data-ba-row" not in html
