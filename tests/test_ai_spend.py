"""Plan 025 M2: the spend of Claude calls and the monthly budget."""

from datetime import datetime, timedelta

import pytest

from chess_coach import db, profiles
from chess_coach.ai import spend
from chess_coach.ai.client import Usage
from chess_coach.settings import Settings


def _local(*args):
    """A moment in the local time zone of the machine running the tests."""
    return datetime(*args).astimezone()


def _usage(tokens=100):
    return Usage(input_tokens=tokens, output_tokens=tokens, cache_read_tokens=0, cache_write_tokens=0)


def test_month_spend_and_budget(data_dir):
    conn = db.connect()
    try:
        now = _local(2026, 12, 11, 12, 0)
        first_moment = _local(2026, 12, 1, 0, 0, 30)
        last_moment = _local(2026, 12, 31, 23, 59, 30)
        before = first_moment - timedelta(minutes=1)  # 30 November, local time
        after = last_moment + timedelta(minutes=1)  # 1 January, local time
        for cost, moment in ((1.25, first_moment), (0.5, now), (0.25, last_moment), (7.0, before), (11.0, after)):
            spend.record(conn, _usage(), cost, "claude-haiku-5-5", 1, 3, at=moment)
        assert spend.month_spend(conn, now) == pytest.approx(2.0)
        assert spend.month_spend(conn, before) == pytest.approx(7.0)
        assert spend.month_spend(conn, after) == pytest.approx(11.0)

        row = conn.execute(
            "SELECT model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, game_id, ply"
            " FROM ai_usage ORDER BY id").fetchone()
        assert tuple(row) == ("claude-haiku-5-5", 100, 100, 0, 0, 1.25, 1, 3)

        settings = Settings.load()
        settings.set("ai.monthly_budget_usd", 5.0)
        assert spend.budget_left(conn, settings, now) == pytest.approx(3.0)
        settings.set("ai.monthly_budget_usd", 1.5)
        assert spend.budget_left(conn, settings, now) == 0.0
        settings.set("ai.monthly_budget_usd", 2.0)
        assert spend.budget_left(conn, settings, now) == 0.0
    finally:
        conn.close()


def test_explanations_cascade(data_dir):
    conn = db.connect()
    try:
        conn.execute("INSERT INTO profiles (id, source, username, created_at) VALUES (1, 'lichess', 'alice', '2026-01-01')")
        conn.execute("INSERT INTO games (id, profile_id, source_game_id, pgn) VALUES (1, 1, 'g1', '')")
        conn.execute(
            "INSERT INTO explanations (input_hash, game_id, ply, category, language, model, prompt_version, status, text)"
            " VALUES ('h1', 1, 3, 'hasty_move', 'en', 'claude-haiku-5-5', 1, 'ok', 'An explanation.')")
        now = datetime.now().astimezone()
        spend.record(conn, _usage(), 0.75, "claude-haiku-5-5", 1, 3, at=now)
        conn.commit()
        assert spend.month_spend(conn, now) == pytest.approx(0.75)
    finally:
        conn.close()

    profiles.remove_profile(1, delete_games=True)

    after = db.connect()
    try:
        assert after.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
        assert after.execute("SELECT COUNT(*) FROM explanations").fetchone()[0] == 0
        assert after.execute("SELECT COUNT(*) FROM ai_usage WHERE game_id = 1 AND ply = 3").fetchone()[0] == 1
        assert spend.month_spend(after, now) == pytest.approx(0.75)
    finally:
        after.close()
