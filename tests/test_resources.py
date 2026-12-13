"""Plan 073 M1: the package data folder in a normal install and in the frozen Windows build (AC-02)."""

import json
import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db, i18n, resources
from chess_coach.ai import models
from chess_coach.launcher import autostart, tray
from chess_coach.web import app as web_app

PACKAGE = Path(chess_coach.__file__).resolve().parent
MARKER = "Copied package folder marker"


def test_package_dir_frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert resources.frozen() is True
    assert resources.package_dir() == tmp_path / "chess_coach"


def test_package_dir_not_frozen(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert resources.frozen() is False
    assert resources.package_dir().resolve() == PACKAGE


@pytest.fixture
def copied_package(tmp_path, monkeypatch):
    """A copy of the package folder, with `package_dir()` pointing at it; the read-once caches emptied."""
    copy = tmp_path / "bundle" / "chess_coach"
    shutil.copytree(PACKAGE, copy, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(resources, "package_dir", lambda: copy)
    i18n.catalogue.cache_clear()
    models.load.cache_clear()
    yield copy
    i18n.catalogue.cache_clear()
    models.load.cache_clear()


def test_every_lookup_goes_through_package_dir(copied_package):
    assert db.migrations_dir() == copied_package / "migrations"
    assert i18n.locales_dir() == copied_package / "locales"
    assert web_app.web_dir() == copied_package / "web"
    assert tray.icon_file().parent == copied_package / "web" / "static" / "img"
    assert autostart.icon_dir() == copied_package / "web" / "static" / "img"
    assert [path.parent for _, path in db.migrations()] == [copied_package / "migrations"] * len(db.migrations())


def test_copy_locale_file_is_read(copied_package):
    english = copied_package / "locales" / "en.json"
    texts = json.loads(english.read_text(encoding="utf-8"))
    texts["settings.update.check"] = MARKER
    english.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")

    assert i18n.t("settings.update.check", "en") == MARKER


def test_copy_models_file_is_read(copied_package):
    path = copied_package / models.FILE_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    data["models"][0]["label"] = MARKER
    path.write_text(json.dumps(data), encoding="utf-8")

    assert models.load()[0].label == MARKER


def test_copy_static_files_are_served(copied_package, data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    (copied_package / "web" / "static" / "marker.txt").write_text(MARKER, encoding="utf-8")

    client = TestClient(web_app.create_app(data_dir), base_url="http://127.0.0.1:8765")
    response = client.get("/static/marker.txt")

    assert response.status_code == 200
    assert response.text == MARKER
