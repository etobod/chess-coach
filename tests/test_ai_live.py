"""Live check of the Claude client against the real Claude API; every run costs money.

Marked `live` and skipped unless CHESS_COACH_LIVE=1 is set and the settings in the
data folder hold a Claude API key (the key never comes from the repository).
"""

import os

import pytest

from chess_coach.ai import models
from chess_coach.ai.client import ClaudeClient
from chess_coach.settings import Settings

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("CHESS_COACH_LIVE") != "1",
        reason="live check against the real Claude API (costs money): set CHESS_COACH_LIVE=1",
    ),
]

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def test_live_ask():
    settings = Settings.load()
    if not settings.get("ai.api_key"):
        pytest.skip("no Claude API key in the data folder's settings")
    cheapest = min(models.load(), key=lambda m: m.input_usd_per_mtok + m.output_usd_per_mtok)
    settings.set("ai.model", cheapest.id)

    answer = ClaudeClient(settings).ask("Answer in one word.", "What colour moves first in chess?", SCHEMA)

    assert answer.status == "ok"
    assert isinstance(answer.data["answer"], str) and answer.data["answer"]
    assert answer.usage.input_tokens > 0 and answer.usage.output_tokens > 0
    assert answer.cost_usd > 0
