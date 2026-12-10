from pathlib import Path

from chess_coach import paths


def test_env_override_creates_folder(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "coach-data"
    monkeypatch.setenv("CHESS_COACH_DATA", str(target))
    assert not target.exists()

    result = paths.data_dir()

    assert Path(result).resolve() == target.resolve()
    assert target.is_dir()
