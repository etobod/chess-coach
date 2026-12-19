"""Plan 099 (AC-14): the Openings tree's column heads in a real browser.

The page is the seeded folder's `/openings` of the running `coach serve`; the heads are the `.tree__head`
cells of the tree table. A head's lines are counted from the boxes of its text, so a head that wraps
shows more than one line top.
"""

from __future__ import annotations

WAIT_MS = 15000
WIDTHS = (768, 1440)

_HEAD_LINES = """() => [...document.querySelectorAll('.tree thead .tree__head')].map((head) => {
    const range = document.createRange();
    range.selectNodeContents(head);
    const tops = new Set([...range.getClientRects()].filter((r) => r.width > 0).map((r) => Math.round(r.top)));
    const style = getComputedStyle(head);
    return {text: head.textContent.trim(), lines: tops.size, shown: style.display !== 'none'
            && getComputedStyle(head.closest('thead')).display !== 'none' && head.getBoundingClientRect().width > 0};
})"""


def _heads(page, site, language, width):
    from chess_coach.settings import Settings

    settings = Settings.load()
    settings.set("ui.language", language)
    settings.save()
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{site.address.rstrip('/')}/openings")
    page.wait_for_selector(".tree", state="attached", timeout=WAIT_MS)
    page.wait_for_timeout(300)
    return page.evaluate(_HEAD_LINES)


def test_tree_heads_on_one_line(page, site):
    """Plan 099 AC-14: at 768 and 1440 px, in English and Polish, the Openings tree shows its five column heads
    and each stands on one line, as in the approved mockup (`loc/design/mockup/Openings.dc.html:34`)."""
    from chess_coach.settings import Settings

    original = Settings.load().get("ui.language")
    failures = []
    try:
        for language in ("en", "pl"):
            for width in WIDTHS:
                heads = _heads(page, site, language, width)
                if len(heads) != 5 or not all(head["shown"] for head in heads):
                    failures.append(("shown", language, width, heads))
                    continue
                failures.extend(("lines", language, width, head) for head in heads if head["lines"] != 1)
    finally:
        settings = Settings.load()
        settings.set("ui.language", original)
        settings.save()
    assert failures == []
