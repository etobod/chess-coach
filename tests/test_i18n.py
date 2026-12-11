"""The interface catalogues: same keys in both languages, every used key present."""

from __future__ import annotations

import json
import re
from pathlib import Path

import chess_coach
from chess_coach.settings import FIELDS

PACKAGE = Path(chess_coach.__file__).parent
LOCALES = PACKAGE / "locales"
TEMPLATES = PACKAGE / "web" / "templates"
KEY_IN_TEMPLATE = re.compile(r"""\bt\(\s*['"]([^'"]+)['"]""")


def _catalogue(language: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def test_catalogues_match():
    english, polish = _catalogue("en"), _catalogue("pl")
    assert english, "en.json is empty"
    assert set(english) - set(polish) == set()
    assert set(polish) - set(english) == set()


def test_template_keys_exist():
    english = _catalogue("en")
    used = {key for path in TEMPLATES.rglob("*.html")
            for key in KEY_IN_TEMPLATE.findall(path.read_text(encoding="utf-8"))}
    assert used, "no t('…') call in the templates"
    assert sorted(used - set(english)) == []


def test_settings_labels_translated():
    english, polish = _catalogue("en"), _catalogue("pl")
    labels = {field.label for field in FIELDS}
    assert sorted(labels - set(english)) == []
    assert sorted(labels - set(polish)) == []
