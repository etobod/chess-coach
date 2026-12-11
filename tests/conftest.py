from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _no_shared_rate_limit():
    """A `429` wait one test's client recorded for a host does not reach the next test."""
    from chess_coach.sources import http

    http._HOST_NOT_BEFORE.clear()
    yield
    http._HOST_NOT_BEFORE.clear()


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A temporary data folder, named through CHESS_COACH_DATA."""
    folder = tmp_path / "data"
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    return folder


@pytest.fixture
def fixtures_dir():
    return FIXTURES
