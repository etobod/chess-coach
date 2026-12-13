"""Plan 077 (AC-22): the restore page's backup file picker in a real browser.

The page is the app's own `/settings/restore`, rendered for the language under test and shown at the running
`coach serve`'s address, so its stylesheets and `restore_file.js` come from the server. The expected texts are the
catalogue's, never the browser's own words.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from chess_coach.i18n import t
from chess_coach.settings import Settings
from chess_coach.web.app import create_app

BASE_URL = "http://127.0.0.1:8765"
# A visually hidden input keeps at most a border-sized box on the page.
HIDDEN_AREA = 4


def _restore_html(tmp_path, monkeypatch, language):
    """The full `/settings/restore` page the app renders in `language`."""
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    settings = Settings.load()
    settings.set("ui.language", language)
    settings.save()
    client = TestClient(create_app(folder), base_url=BASE_URL)
    answer = client.get("/settings/restore")
    assert answer.status_code == 200, answer.status_code
    return answer.text


def _open(page, site, html):
    url = f"{site.address.rstrip('/')}/settings/restore"
    page.route(url, lambda route: route.fulfill(status=200, content_type="text/html", body=html))
    page.goto(url)
    page.wait_for_load_state("networkidle")


def _words(text):
    return " ".join(text.split())


@pytest.mark.parametrize("language", ["en", "pl"])
@pytest.mark.parametrize("width", [375, 1440])
def test_restore_picker_shows_catalogue_texts_only(page, site, tmp_path, monkeypatch, language, width):
    choose = t("settings.restore.file.choose", language)
    none = t("settings.restore.file.none", language)
    page.set_viewport_size({"width": width, "height": 900})
    _open(page, site, _restore_html(tmp_path, monkeypatch, language))

    file_input = page.locator('input[type="file"][name="file"]')
    assert file_input.count() == 1
    box = file_input.bounding_box()
    assert box is not None and box["width"] * box["height"] <= HIDDEN_AREA, box
    picker = page.locator(".restore__picker")
    button = picker.locator("label.button")
    name = picker.locator("[data-restore-name]")
    assert button.is_visible() and name.is_visible()
    assert _words(button.inner_text()) == _words(choose)
    assert _words(name.inner_text()) == _words(none)
    # Nothing but the catalogue's two texts is drawn in the picker.
    assert _words(picker.inner_text()) == _words(f"{choose} {none}")

    # The button opens the file picker of the hidden input.
    with page.expect_file_chooser() as chooser:
        button.click()
    chooser.value.set_files({"name": "my-backup.zip", "mimeType": "application/zip", "buffer": b"PK\x05\x06" + b"\0" * 18})

    assert _words(name.inner_text()) == "my-backup.zip"
    assert _words(picker.inner_text()) == _words(f"{choose} my-backup.zip")
    assert file_input.evaluate("input => input.files.length") == 1


@pytest.mark.parametrize("missing", ["file", "confirm"])
def test_restore_submit_without_file_or_tick_shows_the_server_error(page, site, missing):
    # The running server's own page, so its CSRF token is valid; the expected error is in the server's language.
    language = Settings.load().get("ui.language")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{site.address.rstrip('/')}/settings/restore")
    page.wait_for_load_state("networkidle")
    form = page.locator('form[action="/settings/restore"]')
    if missing == "confirm":
        form.locator('input[type="file"][name="file"]').set_input_files(
            {"name": "my-backup.zip", "mimeType": "application/zip", "buffer": b"PK\x05\x06" + b"\0" * 18})
    else:
        form.locator('input[type="checkbox"][name="confirm"]').check()

    # The browser's own validation would stop the submit: the request must reach the server.
    with page.expect_response(lambda response: response.request.method == "POST"
                              and response.url.endswith("/settings/restore"), timeout=10000) as answer:
        form.locator('button[type="submit"]').click()

    assert answer.value.status == 400
    page.wait_for_load_state("networkidle")
    alerts = page.locator('form[action="/settings/restore"] [role="alert"]')
    assert alerts.count() == 1
    assert _words(alerts.first.inner_text()) == _words(t(f"settings.restore.{missing}.error", language))
