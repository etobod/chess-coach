"""Plan 007 M3 K3: the interface language comes from `ui.language`."""

import json
from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient

import chess_coach
from chess_coach import db
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

# Assumptions kept in one place:
# - the app answers the host `127.0.0.1:<ui.port>`, default port 8765 (as in test_layout.py);
# - the catalogues are flat JSON objects key -> string (as in tests/test_i18n.py);
# - the main navigation is the <nav> with the most distinct link targets, and each
#   entry's visible text is the text of its <a>, whitespace-normalised.
# Text is matched against the catalogues, never against hard-coded wording.

BASE_URL = "http://127.0.0.1:8765"
NAV_ENTRIES = 9  # Dashboard, Games, Mistakes, Openings, Endgames, Train, Report, Jobs, Settings
LOCALES = Path(chess_coach.__file__).parent / "locales"


def _catalogue(language):
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def _client(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(data_dir), base_url=BASE_URL)


def _add_profile(source, username):
    """Insert one profile row, so `/` is not the first-run welcome screen."""
    conn = db.connect()
    try:
        columns = {"source": source, "username": username}
        for _cid, name, col_type, notnull, default, pk in conn.execute(
            "PRAGMA table_info(profiles)"
        ).fetchall():
            if name in columns or pk or not notnull or default is not None:
                continue
            kind = (col_type or "").upper()
            if "INT" in kind:
                columns[name] = 0
            elif "REAL" in kind or "FLOA" in kind or "DOUB" in kind:
                columns[name] = 0.0
            else:
                columns[name] = "x"
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        conn.execute(f"INSERT INTO profiles ({names}) VALUES ({marks})", list(columns.values()))
        conn.commit()
    finally:
        conn.close()


class _NavLinks(HTMLParser):
    """Collects, per <nav>, the (href, visible text) of each link inside it."""

    def __init__(self):
        super().__init__()
        self.navs = []
        self._nav = None
        self._depth = 0
        self._link = None

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "nav":
            self._depth += 1
            if self._nav is None:
                self._nav = []
        elif tag == "a" and self._nav is not None and attrs.get("href"):
            self._link = [attrs["href"], []]

    def handle_data(self, data):
        if self._link is not None:
            self._link[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._link is not None:
            href, parts = self._link
            self._nav.append((href, " ".join("".join(parts).split())))
            self._link = None
        elif tag == "nav" and self._depth:
            self._depth -= 1
            if self._depth == 0:
                self.navs.append(self._nav)
                self._nav = None


def _navigation(html):
    parser = _NavLinks()
    parser.feed(html)
    parser.close()
    nav = max(parser.navs, key=lambda links: len({href for href, _ in links}), default=[])
    assert len({href for href, _ in nav}) >= NAV_ENTRIES, parser.navs
    return nav


def test_polish_navigation(data_dir):
    english, polish = _catalogue("en"), _catalogue("pl")
    _add_profile("chesscom", "alice")

    response = _client(data_dir).get("/")
    assert response.status_code == 200
    english_nav = _navigation(response.text)

    settings = Settings.load()
    settings.set("ui.language", "pl")
    settings.save()

    response = _client(data_dir).get("/")
    assert response.status_code == 200
    polish_nav = _navigation(response.text)

    # Same entries, same order; only the language of their text changes.
    assert [href for href, _ in polish_nav] == [href for href, _ in english_nav]
    for (href, en_text), (_, pl_text) in zip(english_nav, polish_nav):
        assert en_text, href
        assert pl_text, href
        keys = [key for key, value in english.items() if value == en_text]
        assert keys, (href, en_text, "English nav text not from en.json")
        assert any(polish.get(key) == pl_text for key in keys), (
            href,
            pl_text,
            {key: polish.get(key) for key in keys},
        )
    # The language really switched: the Polish navigation is not the English one.
    assert [text for _, text in polish_nav] != [text for _, text in english_nav]
