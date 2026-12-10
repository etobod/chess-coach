from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A temporary data folder, named through CHESS_COACH_DATA."""
    folder = tmp_path / "data"
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    return folder


@pytest.fixture
def fixtures_dir():
    return FIXTURES
