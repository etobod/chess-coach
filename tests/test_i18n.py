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


def test_dictionary_texts():
    from chess_coach.lenses import dictionary
    from chess_coach.web.settings_view import NAMED_CHOICES

    english, polish = _catalogue("en"), _catalogue("pl")
    assert dictionary.CATEGORIES, "the mistake dictionary is empty"
    needed = {f"category.{key}" for key in dictionary.CATEGORIES}
    needed |= {f"lens.{lens}" for lens in set(dictionary.CATEGORIES.values())}
    needed |= {f"settings.group.{field.group}" for field in FIELDS}
    needed |= {f"choice.{field.key}.{value}" for field in FIELDS
               if field.type in ("choice", "multichoice") and field.key not in NAMED_CHOICES
               for value in field.choices}
    assert "settings.group.lenses" in needed
    assert "choice.lenses.min_quality.mistake" in needed
    assert sorted(needed - set(english)) == []
    assert sorted(needed - set(polish)) == []


def test_endgame_type_names():
    """Plan 046 M3 K9: every endgame type `endgame_stats` can return has a name in both catalogues."""
    from chess_coach.lenses import endgame_stats

    english, polish = _catalogue("en"), _catalogue("pl")
    assert endgame_stats.TYPES, "endgame_stats has no types"
    needed = {f"endgames.type.{kind}" for kind in endgame_stats.TYPES}
    assert sorted(needed - set(english)) == []
    assert sorted(needed - set(polish)) == []
