"""Plan 025 M1: the model list with prices, shipped as package data."""

import json
import tomllib
from importlib import resources
from pathlib import Path

import pytest

from chess_coach.ai import models

PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"


def test_cost_from_prices():
    # Plan 025 M1: opus-5-5 costs $4 in and $20 out per million tokens, haiku-5-5 $0.10 and $0.50.
    assert models.cost_usd("claude-opus-5-5", 1_000_000, 1_000_000) == pytest.approx(24.0)
    assert models.cost_usd("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.60)
    assert models.cost_usd("claude-sonnet-5-5", 500_000, 100_000) == pytest.approx(2.0)
    # Cache read and write tokens are billed at the input price.
    assert models.cost_usd("claude-opus-5-5", 0, 0, cache_read_tokens=500_000,
                           cache_write_tokens=500_000) == pytest.approx(4.0)


def test_model_list_is_package_data():
    # Plan 073 AC-02: the lookup goes through `resources.package_dir()`, proved in
    # tests/test_resources.py::test_copy_models_file_is_read; here the shipped list itself.
    models.load.cache_clear()
    try:
        loaded = models.load()
    finally:
        models.load.cache_clear()

    shipped = json.loads(resources.files("chess_coach").joinpath("ai_models.json").read_text(encoding="utf-8"))
    assert [m.id for m in loaded] == [m["id"] for m in shipped["models"]]
    assert [m.id for m in loaded] == ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]

    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert "ai_models.json" in config["tool"]["setuptools"]["package-data"]["chess_coach"]
