"""Plan 087 (AC-05, AC-07, AC-08, AC-09, AC-19, AC-20): the grouped settings page in a real browser.

The page is the seeded folder's `/settings` of the running `coach serve`. Headings are `[data-heading]`
(`id="heading-<key>"`), sections `section#group-<name>`, the wide-screen list `.settings__nav` and the narrow
picker `[data-settings-picker]` with its `<select>`.
"""

from __future__ import annotations

WAIT_MS = 15000
HEADINGS = ["general", "accounts", "analysis", "ai", "pages", "data"]


def _open(page, site, width, fragment=""):
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{site.address.rstrip('/')}/settings{fragment}")
    page.wait_for_selector("[data-heading]", state="attached", timeout=WAIT_MS)
    page.wait_for_timeout(300)


def _shown_headings(page):
    return [key for key in HEADINGS if page.locator(f"#heading-{key}").is_visible()]


def _in_view(page, selector):
    box = page.locator(selector).bounding_box()
    return box is not None and box["y"] < 800 and box["y"] + box["height"] > 0


def test_nav_stays_in_view_and_marks_current(page, site):
    """AC-05: at 1440 and 768 px the section list stays in view while the page scrolls; the current section
    is marked."""
    for width in (1440, 768):
        _open(page, site, width, "#group-dashboard")
        nav = page.locator(".settings__nav")
        assert nav.is_visible(), width
        assert not page.locator("[data-settings-picker]").is_visible(), width
        for scrolled in (600, 1500):
            page.evaluate(f"window.scrollTo(0, {scrolled})")
            page.wait_for_timeout(300)
            box = nav.bounding_box()
            assert box is not None and 0 <= box["y"] < 800, (width, scrolled, box)
        marked = page.locator(".settings__nav [aria-current]")
        assert marked.count() >= 1, width


def test_nav_in_view_at_page_end(page, site):
    """AC-05: scrolled to the very end of the page, the whole list box (top and bottom) is still in view and
    its marked item is visible inside it. The list may scroll itself, so its first heading can sit above
    the list's own scroll; the box is what has to stay in view."""
    for width in (1440, 768):
        # A fresh load per width: a hash-only goto to the same URL would keep the previous width's state.
        page.goto("about:blank")
        _open(page, site, width, "#group-dashboard")
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        page.wait_for_timeout(300)
        nav = page.locator(".settings__nav").bounding_box()
        assert nav is not None, width
        assert nav["y"] >= 0 and nav["y"] + nav["height"] <= 800, (width, nav)
        marked = page.locator(".settings__nav [aria-current]").last.bounding_box()
        assert marked is not None, width
        assert marked["y"] >= nav["y"] - 1 and marked["y"] + marked["height"] <= nav["y"] + nav["height"] + 1, (
            width,
            nav,
            marked,
        )


def test_narrow_picker_sticky_and_switches_heading(page, site):
    """AC-05, AC-07: at 375 px a sticky picker replaces the list; choosing a section shows its heading."""
    _open(page, site, 375)
    picker = page.locator("[data-settings-picker]")
    assert picker.is_visible()
    assert not page.locator(".settings__nav").is_visible()
    page.mouse.wheel(0, 3000)
    page.wait_for_timeout(400)
    box = picker.bounding_box()
    assert box is not None and 0 <= box["y"] < 800, box

    page.locator("#settings-picker").select_option("group-ai")
    page.wait_for_timeout(400)

    assert page.evaluate("location.hash") == "#group-ai"
    assert _shown_headings(page) == ["ai"]
    assert _in_view(page, "#group-ai")


def test_fragment_opens_one_heading(page, site):
    """AC-07: `/settings#group-ai` shows only the AI heading with its AI section in view; a heading link
    switches to that heading alone."""
    _open(page, site, 1440, "#group-ai")

    assert _shown_headings(page) == ["ai"]
    assert _in_view(page, "#group-ai")

    page.locator('[data-nav-heading="heading-data"]').click()
    page.wait_for_timeout(400)
    assert _shown_headings(page) == ["data"]


def test_save_keeps_heading_open(page, site):
    """AC-07: saving a section keeps the same heading open."""
    _open(page, site, 1440, "#group-ai")
    section = page.locator("#group-ai")
    section.locator('[name="ai.monthly_budget_usd"]').fill("7")
    with page.expect_response(lambda response: response.request.method == "POST", timeout=WAIT_MS):
        section.locator('button[type="submit"]').first.click()
    page.wait_for_timeout(600)

    assert _shown_headings(page) == ["ai"]
    assert page.locator("#group-ai").is_visible()


_SUBMIT_WITHOUT_HTMX = """([section, key, value]) => {
    const form = document.querySelector(`#${section} form.settings-group__form`);
    form.querySelector(`[name="${key}"]`).value = value;
    // The form's own submit() fires no submit event, so htmx leaves it alone: a plain whole-page POST.
    HTMLFormElement.prototype.submit.call(form);
}"""


def test_refused_whole_page_save_opens_its_heading(page, site):
    """AC-07: a save refused without htmx comes back as the whole page with no hash; the heading of the
    refused section opens and the field's error is in view."""
    _open(page, site, 1440)
    assert _shown_headings(page) == ["general"]

    with page.expect_navigation(timeout=WAIT_MS):
        # 0 is under the queue size's minimum of 1, so the save is refused.
        page.evaluate(_SUBMIT_WITHOUT_HTMX, ["group-training", "training.queue_size", "0"])
    page.wait_for_selector("[data-nav-ready]", state="attached", timeout=WAIT_MS)
    page.wait_for_timeout(400)

    assert page.evaluate("location.hash") == ""
    assert _shown_headings(page) == ["pages"]
    error = page.locator('#group-training [data-field="training.queue_size"] .field__error')
    assert error.count() == 1
    assert error.is_visible()
    box = error.bounding_box()
    assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= 800, box


_LASTING_ERROR = '<span class="field__error" role="alert">Download failed</span>'
_VERSION_ROW = '<div class="update-row" id="group-app-version">'


def test_lasting_error_does_not_take_over_plain_visit(page, site):
    """AC-07: an error that stays on the page (a failed download in the App Version row) is not a refused
    save: a plain `/settings` visit opens the first heading at the top of the page."""
    import re

    replaced = []

    def with_lasting_error(route):
        response = route.fetch()
        body = response.text()
        replaced.append(body.count(_VERSION_ROW))
        route.fulfill(response=response, body=body.replace(_VERSION_ROW, _VERSION_ROW + _LASTING_ERROR))

    page.route(re.compile(r"/settings$"), with_lasting_error)
    _open(page, site, 1440)

    assert replaced == [1]
    assert page.locator("#group-app-version .field__error").count() == 1
    assert page.evaluate("location.hash") == ""
    assert _shown_headings(page) == ["general"]
    assert page.evaluate("window.scrollY") == 0


def test_three_segment_control_keeps_full_row(page, site):
    """AC-08: at 1440 px, where short fields pair up two per row, a three-segment control keeps a full row."""
    _open(page, site, 1440, "#group-ai")
    fields = page.locator("#group-ai .settings-group__fields").first.bounding_box()
    action = page.locator('#group-ai [data-field="ai.budget_action"]')
    assert action.locator(".segmented__option").count() == 3
    number = page.locator('#group-ai [data-field="ai.monthly_budget_usd"]').bounding_box()
    row = action.bounding_box()
    assert fields and number and row
    # The number box takes half a row, so the pairing is on at this width.
    assert number["width"] < 0.6 * fields["width"], (number, fields)
    assert abs(row["width"] - fields["width"]) <= 1, (row, fields)


def test_control_next_to_label(page, site):
    """AC-08: at 1440 px a field's control starts next to its label column, not at the right edge of the card."""
    _open(page, site, 1440, "#group-ai")
    section = page.locator("#group-ai").bounding_box()
    for key in ("ai.monthly_budget_usd", "ai.model"):
        row = page.locator(f'[data-field="{key}"]')
        label = row.locator(".field__text").bounding_box()
        control = row.locator(".field__control").bounding_box()
        assert label and control, key
        assert control["x"] >= label["x"] + label["width"] - 1, key
        # The control starts in the left part of the card, right after the label column.
        assert control["x"] - (label["x"] + label["width"]) < 0.25 * section["width"], (key, label, control)
        assert control["x"] < section["x"] + 0.6 * section["width"], (key, section, control)


_SELECT_SHORTFALL = """select => {
    const copy = select.cloneNode(true);
    copy.removeAttribute("name");
    copy.removeAttribute("id");
    copy.style.cssText = "position:absolute;left:0;top:0;visibility:hidden;width:auto;"
        + "min-width:0;max-width:none;flex:none;";
    select.parentElement.appendChild(copy);
    let widest = 0;
    for (const option of Array.from(select.options)) {
        copy.innerHTML = "";
        copy.appendChild(option.cloneNode(true));
        widest = Math.max(widest, copy.getBoundingClientRect().width);
    }
    copy.remove();
    return {shown: select.getBoundingClientRect().width, needed: widest, count: select.options.length};
}"""


def test_model_options_full_text(page, site):
    """AC-19: at 375, 768 and 1440 px the Model select is at least as wide as the widest of its options
    (each option's full text with its price), so no option text is cut."""
    for width in (375, 768, 1440):
        page.goto("about:blank")
        _open(page, site, width, "#group-ai")
        select = page.locator('#group-ai select[name="ai.model"]')
        assert select.is_visible(), width
        measured = select.evaluate(_SELECT_SHORTFALL)
        assert measured["count"] >= 2 and measured["needed"] > 0, (width, measured)
        assert measured["shown"] >= measured["needed"] - 1, (width, measured)


_SEGMENTED_SECTIONS = """() => Array.from(document.querySelectorAll('section[id^="group-"]'))
    .filter(section => section.querySelector(".segmented"))
    .map(section => section.id)"""

_SEGMENTED_LINES = """section => {
    // Open the section's folds, so the controls inside them are laid out too.
    section.querySelectorAll("details").forEach(fold => { fold.open = true; });
    const found = [];
    for (const control of section.querySelectorAll(".segmented")) {
        const field = control.closest("[data-field]");
        const box = control.getBoundingClientRect();
        for (const option of control.querySelectorAll(".segmented__option")) {
            const text = option.querySelector("span:not(.swatch)");
            if (!text || !text.textContent.trim()) continue;
            const range = document.createRange();
            range.selectNodeContents(text);
            const tops = new Set(Array.from(range.getClientRects())
                .filter(rect => rect.width > 0)
                .map(rect => Math.round(rect.top)));
            const own = text.getBoundingClientRect();
            const holder = option.getBoundingClientRect();
            found.push({
                field: field ? field.dataset.field : "?",
                label: text.textContent.trim(),
                row: Math.round(holder.top),
                lines: tops.size,
                cut: text.scrollWidth > text.clientWidth + 1
                    || own.right > holder.right + 1 || own.left < holder.left - 1
                    || holder.right > box.right + 1 || box.right > document.documentElement.clientWidth + 1,
            });
        }
    }
    return found;
}"""


def _segmented_options(page, site):
    """The text options of every segmented control on the settings page, in English and Polish, at 375, 768
    and 1440 px: a list of (language, width, section, options); the page language is restored afterwards."""
    from chess_coach.settings import Settings

    measured = []
    original = Settings.load().get("ui.language")
    try:
        for language in ("en", "pl"):
            settings = Settings.load()
            settings.set("ui.language", language)
            settings.save()
            _open(page, site, 1440)
            sections = page.evaluate(_SEGMENTED_SECTIONS)
            assert sections, language
            checked = 0
            for width in (375, 768, 1440):
                for section in sections:
                    page.goto("about:blank")
                    _open(page, site, width, f"#{section}")
                    options = page.locator(f"#{section}").evaluate(_SEGMENTED_LINES)
                    measured.append((language, width, section, options))
                    checked += len(options)
            assert checked > 0, language
    finally:
        settings = Settings.load()
        settings.set("ui.language", original)
        settings.save()
    return measured


def test_segmented_options_on_one_line(page, site):
    """AC-20: at 375, 768 and 1440 px, in English and Polish, every text option of every segmented control on
    the settings page (folds opened) shows on a single line, whole, inside its control."""
    for language, width, section, options in _segmented_options(page, site):
        for option in options:
            assert option["lines"] == 1 and not option["cut"], (language, width, section, option)


def test_segmented_control_options_in_one_row(page, site):
    """AC-20: at 375, 768 and 1440 px, in English and Polish, the options of each segmented control on the
    settings page stand in one row: the control is not broken onto a second line of options."""
    broken = []
    for language, width, section, options in _segmented_options(page, site):
        rows: dict[str, set[int]] = {}
        for option in options:
            rows.setdefault(option["field"], set()).add(option["row"])
        for field, tops in rows.items():
            if max(tops) - min(tops) > 1:
                broken.append((language, width, field, sorted(tops)))
    assert broken == []


def test_advanced_fold_opens(page, site):
    """AC-09: the fold is closed, its fields hidden; opening it shows them."""
    _open(page, site, 1440, "#group-engine")
    fold = page.locator("#group-engine details.settings-group__advanced")
    assert fold.count() == 1
    assert fold.evaluate("node => node.open") is False
    threads = fold.locator('[name="engine.threads"]')
    assert not threads.is_visible()

    fold.locator("summary").click()

    assert threads.is_visible()

