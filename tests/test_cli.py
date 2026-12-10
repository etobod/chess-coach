from typer.testing import CliRunner

import chess_coach
from chess_coach.cli import app
from chess_coach.settings import Settings

runner = CliRunner()


def _stored(key):
    """The value as the settings store reads it back from the data folder."""
    return Settings.load().as_dict()[key]


def test_set_then_get(data_dir):
    set_result = runner.invoke(app, ["settings", "set", "thresholds.blunder_pp", "25"])

    assert set_result.exit_code == 0, set_result.output

    get_result = runner.invoke(app, ["settings", "get", "thresholds.blunder_pp"])

    assert get_result.exit_code == 0, get_result.output
    assert get_result.stdout.strip() == "25"


def test_invalid_value_exit_code(data_dir):
    # A saved non-default value, so "unchanged" cannot be confused with "reset".
    settings = Settings.load()
    settings.set("thresholds.blunder_pp", 25)
    settings.save()

    result = runner.invoke(app, ["settings", "set", "thresholds.blunder_pp", "abc"])

    assert result.exit_code == 1, result.output
    assert _stored("thresholds.blunder_pp") == 25


def test_multichoice_from_text(data_dir):
    set_result = runner.invoke(
        app, ["settings", "set", "import.time_classes", "rapid,blitz"]
    )

    assert set_result.exit_code == 0, set_result.output

    get_result = runner.invoke(app, ["settings", "get", "import.time_classes"])

    assert get_result.exit_code == 0, get_result.output
    assert get_result.stdout.strip() == "rapid,blitz"


def test_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == chess_coach.__version__
    assert result.stdout.strip() == "0.1.0"
