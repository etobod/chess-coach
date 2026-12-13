"""Plan 077 (AC-22): the restore page's backup file picker in a real browser.
Plan 081 (AC-12): the second step's repository names at a phone width.

The page is the app's own `/settings/restore`, rendered for the language under test and shown at the running
`coach serve`'s address, so its stylesheets and `restore_file.js` come from the server. The expected texts are the
catalogue's, never the browser's own words.
"""

from __future__ import annotations

import re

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


# ------------------------------------------------------------ plan 081 AC-12

LOCAL_REPO = "local-owner/local-repo"
ZIP_REPO = "someone/their-fork"
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')


def _choice_html(tmp_path, monkeypatch, language):
    """The restore page's second step (the update source choice) the app answers in `language`."""
    from chess_coach import backup

    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    monkeypatch.setattr(backup, "_waiting", None)
    settings = Settings.load()
    settings.set("app.update_repo", ZIP_REPO)
    settings.save()
    archive = tmp_path / "chess-coach-backup.zip"
    backup.write_backup(archive)
    settings = Settings.load()
    settings.set("app.update_repo", LOCAL_REPO)
    settings.set("ui.language", language)
    settings.save()
    client = TestClient(create_app(folder), base_url=BASE_URL)
    token = TOKEN.search(client.get("/settings/restore").text).group(1)
    answer = client.post("/settings/restore", data={"csrf_token": token, "confirm": "true"},
                         files={"file": (archive.name, archive.read_bytes(), "application/zip")},
                         headers={"X-CSRF-Token": token}, follow_redirects=False)
    assert answer.status_code == 200, answer.status_code
    return answer.text


# The number of line boxes the text of one element takes on the page.
LINES = """element => {
    const range = document.createRange();
    range.selectNodeContents(element);
    return new Set([...range.getClientRects()].filter(rect => rect.width > 0)
        .map(rect => Math.round(rect.top))).size;
}"""


@pytest.mark.parametrize("language", ["en", "pl"])
def test_restore_choice_repositories_unbroken_at_375(page, site, tmp_path, monkeypatch, language):
    page.set_viewport_size({"width": 375, "height": 900})
    _open(page, site, _choice_html(tmp_path, monkeypatch, language))

    names = page.locator('form[action="/settings/restore"] input[name="update_source"]').locator(
        "xpath=ancestor::label[1]").locator("code")
    assert names.count() == 2
    assert [_words(names.nth(i).inner_text()) for i in range(2)] == [LOCAL_REPO, ZIP_REPO]
    for i in range(2):
        name = names.nth(i)
        assert name.is_visible()
        assert name.evaluate(LINES) == 1, _words(name.inner_text())
        # Shown whole: nothing of the name is cut off or scrolled out of its box.
        assert name.evaluate("element => element.scrollWidth <= element.clientWidth + 1")


# ------------------------------------------------------------ plan 081 AC-13

# The computed properties that make up the look of a repository name's <code>.
CODE_LOOK = """element => {
    const style = getComputedStyle(element);
    const keys = ["background-color", "color", "font-family", "font-size", "font-weight", "font-style",
        "padding-top", "padding-right", "padding-bottom", "padding-left", "border-radius"];
    for (const side of ["top", "right", "bottom", "left"]) {
        keys.push(`border-${side}-width`, `border-${side}-style`, `border-${side}-color`);
    }
    return Object.fromEntries(keys.map(key => [key, style.getPropertyValue(key)]));
}"""

# The background a name sits on: its option row's.
ROW_BACKGROUND = "element => getComputedStyle(element.closest('label')).backgroundColor"


def _visible_code(look, row_background):
    """True when the <code> box stands out from its row: its own background or a drawn border."""
    border = any(look[f"border-{side}-style"] not in ("none", "hidden") and look[f"border-{side}-width"] != "0px"
                 and look[f"border-{side}-color"] != row_background for side in ("top", "right", "bottom", "left"))
    return look["background-color"] != row_background or border


@pytest.mark.parametrize("width", [375, 768, 1440])
def test_restore_choice_repositories_same_code_look_selected_or_not(page, site, tmp_path, monkeypatch, width):
    page.set_viewport_size({"width": width, "height": 900})
    _open(page, site, _choice_html(tmp_path, monkeypatch, "en"))

    radios = page.locator('form[action="/settings/restore"] input[name="update_source"]')
    names = radios.locator("xpath=ancestor::label[1]").locator("code")
    assert names.count() == 2
    assert radios.nth(0).is_checked() and not radios.nth(1).is_checked()

    def looks():
        page.mouse.move(0, 0)
        return [names.nth(i).evaluate(CODE_LOOK) for i in range(2)]

    before = looks()
    radios.nth(1).check()
    assert radios.nth(1).is_checked() and not radios.nth(0).is_checked()
    after = looks()

    # One look for both names, selected or not, in either state of the choice.
    assert before[0] == before[1], (before[0], before[1])
    assert after[0] == after[1], (after[0], after[1])
    assert before[0] == after[0], (before[0], after[0])
    # The code styling shows on the selected row and on the other one.
    for i in range(2):
        name = names.nth(i)
        assert name.is_visible()
        assert _visible_code(after[i], name.evaluate(ROW_BACKGROUND)), (i, after[i])
    radios.nth(0).check()
    for i in range(2):
        assert _visible_code(before[i], names.nth(i).evaluate(ROW_BACKGROUND)), (i, before[i])
