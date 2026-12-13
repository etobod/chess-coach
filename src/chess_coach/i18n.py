"""Interface texts in English and Polish (D-07).

The catalogues `locales/<language>.json` map a dotted key to a text with
optional `{name}` fields. English is the source; a key missing from another
catalogue falls back to English and is logged once.
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from chess_coach import resources

logger = logging.getLogger(__name__)

LANGUAGES = ("en", "pl")
SOURCE = "en"

_reported: set[tuple[str, str]] = set()


def locales_dir() -> Path:
    """The shipped catalogues folder."""
    return resources.package_dir() / "locales"


@lru_cache(maxsize=None)
def catalogue(language: str) -> dict[str, str]:
    """The texts of one language, read once."""
    path = locales_dir() / f"{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def t(key: str, language: str = SOURCE, **params: Any) -> str:
    """The text of `key` in `language`, its `{fields}` filled from `params`."""
    texts = catalogue(language if language in LANGUAGES else SOURCE)
    text = texts.get(key)
    if text is None:
        if (language, key) not in _reported:
            _reported.add((language, key))
            logger.warning("missing text %r in %s.json; English used", key, language)
        text = catalogue(SOURCE).get(key, key)
    return text.format(**params) if params else text


def translator(language: str) -> Callable[..., str]:
    """`t` bound to one language, for templates."""

    def translate(key: str, **params: Any) -> str:
        return t(key, language, **params)

    return translate
