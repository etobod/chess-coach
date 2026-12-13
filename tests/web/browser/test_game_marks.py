"""Plan 068 (AC-01 to AC-14):the game page's board marks in a real browser.

The page behaviours of plan 065 (AC-06 to AC-09, AC-19), driven through headless Chromium against `coach serve`
on the seeded data folder. Expected marks come from the criteria; text the user reads is matched against the
catalogue of the page's language, never against hard-coded wording.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from marks_page import catalogue, drawn, open_game, right_drag, seeded_marks

ROOT = Path(__file__).resolve().parents[3]
MARKS_ROUTE = re.compile(r"/games/[^/]+/annotations/[^/?]+")
INSTALL = "python -m playwright install chromium"
# AC-12: the seeded marks and their ply come from `tools/seed_ui_data.py` itself.
SEEDED_PLY, SEEDED = seeded_marks()
# A position without seeded marks, whose next position has none either (the seeded third game is short).
EMPTY_PLY = SEEDED_PLY - 2
WAIT_SECONDS = 10
QUIET_MS = 500


# ------------------------------------------------------------------ helpers


def _tuples(marks) -> list[tuple[str, str, str, str]]:
    return sorted((m["kind"], m["orig"], m["dest"], m["colour"]) for m in marks)


def _dicts(marks) -> list[dict[str, str]]:
    return [{"kind": k, "orig": o, "dest": d, "colour": c} for k, o, d, c in marks]


def _is_marks_post(response) -> bool:
    return bool(MARKS_ROUTE.search(response.url)) and response.request.method == "POST"


def _eventually(page, read, wanted, seconds: float = WAIT_SECONDS):
    """Poll `read()` until it equals `wanted` or the time is up; return the last value read."""
    deadline = time.monotonic() + seconds
    value = read()
    while value != wanted and time.monotonic() < deadline:
        page.wait_for_timeout(50)
        value = read()
    return value


def _announced(page) -> str:
    return page.locator("[data-announce]").text_content() or ""


def _words(page) -> dict:
    language = page.evaluate("() => document.documentElement.lang") or "en"
    return catalogue(language.split("-")[0])


def _clear_disabled(page):
    return page.locator("[data-clear-marks]").get_attribute("aria-disabled")


def _best_arrows(page) -> list[str]:
    return page.eval_on_selector_all(
        ".board__surface g.arrow.arrow-best", "nodes => nodes.map(n => n.getAttribute('data-arrow'))")


class Saves:
    """Counts the page's requests to the marks route, to tell when no save is in flight."""

    def __init__(self, page):
        self.page = page
        self.sent = 0
        self.pending: set = set()
        page.on("request", self._started)
        page.on("requestfinished", self._ended)
        page.on("requestfailed", self._ended)

    def _started(self, request) -> None:
        if MARKS_ROUTE.search(request.url):
            self.sent += 1
            self.pending.add(request)

    def _ended(self, request) -> None:
        self.pending.discard(request)

    def settle(self) -> None:
        """Wait until no marks request is pending and none starts for a short while."""
        deadline = time.monotonic() + WAIT_SECONDS
        quiet_since = None
        while time.monotonic() < deadline:
            self.page.wait_for_timeout(50)
            if self.pending:
                quiet_since = None
                continue
            quiet_since = quiet_since or time.monotonic()
            if time.monotonic() - quiet_since >= QUIET_MS / 1000:
                return
        raise AssertionError(f"marks saves still in flight after {WAIT_SECONDS} s: {len(self.pending)}")


def _analysed_ply(page) -> int:
    """A position after a flagged ply with a best move, whose engine lines are listed."""
    found = page.evaluate(
        """() => {
            const plies = JSON.parse(document.getElementById("game-data").textContent).plies
            for (let i = 1; i < plies.length; i++) {
                const ply = plies[i - 1]
                if (ply.quality && ply.best_uci && (plies[i].lines || []).length) return i
            }
            return null
        }"""
    )
    assert found is not None, "the seeded third game has no flagged position with a best move and engine lines"
    return found


# ------------------------------------------------------------------ AC-01: the layer itself


def _collected(*extra: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "CHESS_COACH_DATA"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *extra],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return result.stdout + result.stderr


def test_fast_command_leaves_the_layer_out_and_full_run_collects_it():
    fast = _collected("--ignore=tests/web")
    full = _collected()
    assert "tests/web/browser/" not in fast
    assert re.search(r"\d+ tests? collected", fast)
    assert "tests/web/browser/test_game_marks.py::test_arrow_and_circle_colours" in full


@pytest.fixture(scope="module")
def missing_browser_run(tmp_path_factory):
    """One page test run in a pytest subprocess whose Playwright browser folder is empty."""
    empty = tmp_path_factory.mktemp("no-browsers")
    basetemp = tmp_path_factory.mktemp("missing-browser") / "run"
    env = {k: v for k, v in os.environ.items() if k != "CHESS_COACH_DATA"}
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(empty)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={basetemp}",
         "tests/web/browser/test_game_marks.py::test_arrow_and_circle_colours"],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    return result, basetemp


def test_missing_chromium_fails_with_the_install_command(missing_browser_run):
    result, _ = missing_browser_run
    output = result.stdout + result.stderr
    summary = output.strip().splitlines()[-1]
    assert result.returncode != 0, output
    assert "skipped" not in summary, output
    assert re.search(r"\d+ (failed|error)", summary), output
    assert INSTALL in output, output


def test_server_has_ended_after_a_session_with_a_failed_test(missing_browser_run):
    # AC-11: the address the session's site fixture wrote next to its data folder, not `instance.json`, which a
    # clean shutdown removes.
    _, basetemp = missing_browser_run
    records = list(basetemp.glob("browser*/address.txt"))
    assert len(records) == 1, f"no address.txt of the session's server under {basetemp}"
    address = records[0].read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/", address), address
    with pytest.raises(httpx.ConnectError):
        httpx.get(address, timeout=5)


# ------------------------------------------------------------------ AC-02: drawing and saving


def test_arrow_and_circle_colours(page, site, marks_db):
    open_game(page, site, EMPTY_PLY)
    steps = [
        (("e2", "e4", ()), ("arrow", "e2", "e4", "primary")),
        (("d4", "d4", ("Shift",)), ("circle", "d4", "d4", "alert")),
        (("c3", "c3", ("Alt",)), ("circle", "c3", "c3", "info")),
        (("b3", "b3", ("Shift", "Alt")), ("circle", "b3", "b3", "extra")),
    ]
    expected = []
    for (start, end, modifiers), mark in steps:
        with page.expect_response(_is_marks_post) as answer:
            right_drag(page, start, end, modifiers)
        assert answer.value.status == 200
        expected = sorted(expected + [mark])
        assert drawn(page) == expected
        assert _tuples(marks_db.stored(EMPTY_PLY)) == expected

    arrow = page.locator('.board__surface g[data-arrow="e2e4"]')
    assert set(arrow.get_attribute("class").split()) >= {"annotation-arrow", "annotation--primary"}
    classes = page.eval_on_selector_all(
        ".board__surface circle.annotation-circle", "nodes => nodes.map(n => n.getAttribute('class'))")
    assert sorted(classes) == sorted(
        ["annotation-circle annotation--alert", "annotation-circle annotation--info",
         "annotation-circle annotation--extra"])


# ------------------------------------------------------------------ AC-03: presses and releases off the board


def test_drag_off_the_board_draws_nothing(page, site, marks_db):
    saves = Saves(page)
    open_game(page, site, SEEDED_PLY)
    box = page.locator(".board__surface").bounding_box()
    outside = (box["x"] + box["width"] + 40, box["y"] + box["height"] / 2)
    assert page.evaluate(
        "([x, y]) => !document.querySelector('.board__surface').contains(document.elementFromPoint(x, y))",
        list(outside))

    right_drag(page, "e2", outside)
    right_drag(page, outside, "e4")
    page.wait_for_timeout(QUIET_MS)

    assert saves.sent == 0
    assert drawn(page) == SEEDED
    assert _tuples(marks_db.stored(SEEDED_PLY)) == SEEDED


# ------------------------------------------------------------------ AC-04: marks per position, after a reload


def test_marks_follow_the_position_and_survive_a_reload(page, site, marks_db):
    other = [("circle", "h5", "h5", "info")]
    marks_db.save(EMPTY_PLY + 1, _dicts(other))
    open_game(page, site, EMPTY_PLY)
    with page.expect_response(_is_marks_post):
        right_drag(page, "a2", "a4")
    mine = [("arrow", "a2", "a4", "primary")]
    assert drawn(page) == mine

    page.keyboard.press("ArrowRight")
    assert _eventually(page, lambda: drawn(page), other) == other
    page.keyboard.press("ArrowLeft")
    assert _eventually(page, lambda: drawn(page), mine) == mine

    fresh = page.context.new_page()
    try:
        open_game(fresh, site, EMPTY_PLY)
        assert drawn(fresh) == mine
        fresh.reload()
        fresh.wait_for_selector(".board__surface svg")
        assert drawn(fresh) == mine
        open_game(fresh, site, SEEDED_PLY)
        assert drawn(fresh) == SEEDED
    finally:
        fresh.close()


# ------------------------------------------------------------------ AC-05: quick toggles and a reload


def test_two_quick_toggles_end_stored(page, site, marks_db):
    saves = Saves(page)
    open_game(page, site, EMPTY_PLY)
    right_drag(page, "a2", "a4")
    right_drag(page, "b2", "b2")
    saves.settle()

    expected = [("arrow", "a2", "a4", "primary"), ("circle", "b2", "b2", "primary")]
    assert drawn(page) == expected
    assert _tuples(marks_db.stored(EMPTY_PLY)) == expected


def test_toggle_then_reload_keeps_the_toggle(page, site, marks_db):
    saves = Saves(page)
    open_game(page, site, SEEDED_PLY)
    # The toggle's save has been sent when the reload starts, so a reload that misses it is the page's doing,
    # not a test that reloaded before the pointer events were handled.
    with page.expect_request(lambda request: bool(MARKS_ROUTE.search(request.url)) and request.method == "POST"):
        right_drag(page, "h2", "h2")
    page.reload()
    page.wait_for_selector(".board__surface svg")

    expected = sorted(SEEDED + [("circle", "h2", "h2", "primary")])
    assert drawn(page) == expected
    saves.settle()
    assert _tuples(marks_db.stored(SEEDED_PLY)) == expected


# ------------------------------------------------------------------ AC-13: unsaved toggles survive a reload


class HoldOldPage:
    """Holds every marks save of the page before the reload; lets the reloaded page's saves through."""

    def __init__(self, page):
        self.reloaded = False
        self.old_pages: set[str] = set()
        self.held: list = []
        page.route(MARKS_ROUTE, self._handle)

    def _handle(self, route) -> None:
        sender = (json.loads(route.request.post_data or "{}") or {}).get("page")
        if not self.reloaded:
            self.old_pages.add(sender)
        if not self.reloaded or sender in self.old_pages:
            self.held.append(route)
        else:
            route.continue_()

    def drop(self) -> None:
        """Abort the held saves: they never reach the server."""
        for route in self.held:
            route.abort()
        self.held.clear()


def _reload_with_unsaved(page) -> None:
    page.reload()
    page.wait_for_selector(".board__surface svg")


def test_reload_takes_over_a_save_in_flight(page, site, marks_db):
    holder = HoldOldPage(page)
    open_game(page, site, SEEDED_PLY)
    right_drag(page, "h2", "h2")
    assert _eventually(page, lambda: len(holder.held), 1) == 1
    # The save is held, so it has not committed when the page reloads.
    assert _tuples(marks_db.stored(SEEDED_PLY)) == SEEDED

    holder.reloaded = True
    with page.expect_response(_is_marks_post):
        _reload_with_unsaved(page)
    holder.drop()

    expected = sorted(SEEDED + [("circle", "h2", "h2", "primary")])
    assert drawn(page) == expected
    Saves(page).settle()
    assert _tuples(marks_db.stored(SEEDED_PLY)) == expected


def test_reload_takes_over_a_waiting_save(page, site, marks_db):
    holder = HoldOldPage(page)
    open_game(page, site, SEEDED_PLY)
    right_drag(page, "h2", "h2")
    assert _eventually(page, lambda: len(holder.held), 1) == 1
    # The first save is held in flight, so the second toggle of the same position waits behind it.
    right_drag(page, "g2", "g2")
    page.wait_for_timeout(QUIET_MS)
    assert len(holder.held) == 1
    assert _tuples(marks_db.stored(SEEDED_PLY)) == SEEDED

    holder.reloaded = True
    with page.expect_response(_is_marks_post):
        _reload_with_unsaved(page)
    holder.drop()

    expected = sorted(SEEDED + [("circle", "g2", "g2", "primary"), ("circle", "h2", "h2", "primary")])
    assert drawn(page) == expected
    Saves(page).settle()
    assert _tuples(marks_db.stored(SEEDED_PLY)) == expected


# ------------------------------------------------------------------ AC-06: engine overlays and user marks


def _hidden_user_marks(page) -> list[str]:
    """The user marks on the board that the eye cannot see: hidden by display, visibility or opacity."""
    return page.evaluate(
        """() => {
            const surface = document.querySelector(".board__surface")
            const marks = surface.querySelectorAll("g.arrow.annotation-arrow, circle.annotation-circle")
            const hidden = []
            for (const mark of marks) {
                const box = mark.getBoundingClientRect()
                let seen = box.width > 0 && box.height > 0
                for (let node = mark; seen && node && node !== document; node = node.parentNode) {
                    const style = getComputedStyle(node)
                    if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse"
                        || Number(style.opacity) === 0) seen = false
                }
                if (!seen) hidden.push(mark.getAttribute("data-arrow") || mark.getAttribute("class"))
            }
            return hidden
        }"""
    )


def _assert_user_marks_visible(page, mine, when: str) -> None:
    assert drawn(page) == mine, when
    user = page.locator(".board__surface g.arrow.annotation-arrow, .board__surface circle.annotation-circle")
    assert user.count() == len(mine), when
    for number in range(user.count()):
        assert user.nth(number).is_visible(), f"{when}: user mark {number} is not visible"
    assert _hidden_user_marks(page) == [], when


def test_engine_overlays_leave_the_user_marks(page, site, marks_db):
    open_game(page, site, EMPTY_PLY)
    ply = _analysed_ply(page)
    # A diagonal arrow: a straight one has a zero-width box, which Playwright counts as not visible.
    mine = sorted([("arrow", "a1", "c2", "alert"), ("circle", "h1", "h1", "info")])
    marks_db.save(ply, _dicts(mine))
    open_game(page, site, ply)
    best = _best_arrows(page)
    assert best, "the analysed position shows no best-move arrow"
    assert "a1c2" not in best
    _assert_user_marks_visible(page, mine, "on opening")
    engine = page.locator(".engine")
    assert engine.is_visible()

    # AC-14: the engine overlays go while arrows-off or blind mode is on; the user marks stay at the same moment.
    page.keyboard.press("a")
    assert page.locator('[data-toggle="arrows"]').get_attribute("aria-pressed") == "false"
    assert _eventually(page, lambda: _best_arrows(page), []) == []
    _assert_user_marks_visible(page, mine, "after a (arrows off)")
    page.keyboard.press("a")
    assert _eventually(page, lambda: _best_arrows(page), best) == best
    _assert_user_marks_visible(page, mine, "after the second a")
    page.keyboard.press("z")
    assert page.locator('[data-toggle="analysis"]').get_attribute("aria-pressed") == "false"
    assert page.locator("[data-game]").evaluate("node => node.classList.contains('game--blind')")
    assert _eventually(page, lambda: _best_arrows(page), []) == []
    assert not engine.is_visible()
    _assert_user_marks_visible(page, mine, "after z (blind mode)")
    page.keyboard.press("z")
    assert _eventually(page, lambda: _best_arrows(page), best) == best
    assert engine.is_visible()
    _assert_user_marks_visible(page, mine, "after the second z")

    best = _best_arrows(page)
    assert best
    with page.expect_response(_is_marks_post):
        right_drag(page, "a8", "a8")
    mine = sorted(mine + [("circle", "a8", "a8", "primary")])
    _assert_user_marks_visible(page, mine, "after a toggle")
    assert _best_arrows(page) == best

    page.locator(".engine__line").first.hover()
    assert _eventually(page, lambda: drawn(page), []) == []
    page.mouse.move(1, 1)
    assert _eventually(page, lambda: drawn(page), mine) == mine


# ------------------------------------------------------------------ AC-07: clearing


def test_x_key_clears_the_position(page, site, marks_db):
    open_game(page, site, SEEDED_PLY)
    assert _clear_disabled(page) is None
    with page.expect_response(_is_marks_post):
        page.keyboard.press("x")
    assert drawn(page) == []
    assert marks_db.stored(SEEDED_PLY) == []
    assert _announced(page) == _words(page)["game.say.marks_cleared"]
    assert _clear_disabled(page) == "true"


def test_clear_button_and_its_disabled_state(page, site, marks_db):
    open_game(page, site, EMPTY_PLY)
    assert _clear_disabled(page) == "true"
    with page.expect_response(_is_marks_post):
        right_drag(page, "g1", "f3")
    assert _clear_disabled(page) is None

    open_game(page, site, SEEDED_PLY)
    assert _clear_disabled(page) is None
    page.keyboard.press("ArrowRight")
    assert _eventually(page, lambda: _clear_disabled(page), "true") == "true"
    page.keyboard.press("ArrowLeft")
    assert _eventually(page, lambda: _clear_disabled(page), None) is None

    with page.expect_response(_is_marks_post):
        page.locator("[data-clear-marks]").click()
    assert drawn(page) == []
    assert marks_db.stored(SEEDED_PLY) == []
    assert _announced(page) == _words(page)["game.say.marks_cleared"]
    assert _clear_disabled(page) == "true"


# ------------------------------------------------------------------ AC-08: a failed save


def test_failed_save_keeps_the_mark_and_says_so(page, site, marks_db):
    page.route(MARKS_ROUTE, lambda route: route.fulfill(status=500, body="error"))
    open_game(page, site, EMPTY_PLY)
    with page.expect_response(_is_marks_post):
        right_drag(page, "e2", "e4")
    failed = _words(page)["game.say.marks_failed"]

    assert _eventually(page, lambda: _announced(page), failed) == failed
    assert drawn(page) == [("arrow", "e2", "e4", "primary")]


# ------------------------------------------------------------------ AC-09: a stored list that differs


def test_answer_with_another_list_is_shown_or_reported(page, site, marks_db):
    returned = [("circle", "h8", "h8", "extra")]
    page.route(MARKS_ROUTE, lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({"marks": _dicts(returned)})))
    open_game(page, site, EMPTY_PLY)
    with page.expect_response(_is_marks_post):
        right_drag(page, "e2", "e4")
    failed = _words(page)["game.say.marks_failed"]

    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline and drawn(page) != returned and _announced(page) != failed:
        page.wait_for_timeout(50)
    assert drawn(page) == returned or _announced(page) == failed


def test_stale_answer_waits_for_the_newer_save(page, site, marks_db):
    held = []
    page.route(MARKS_ROUTE, lambda route: held.append(route))
    open_game(page, site, EMPTY_PLY)
    right_drag(page, "e2", "e4")
    assert _eventually(page, lambda: len(held), 1) == 1
    right_drag(page, "d2", "d4")
    expected = [("arrow", "d2", "d4", "primary"), ("arrow", "e2", "e4", "primary")]
    assert drawn(page) == expected

    held[0].fulfill(status=200, content_type="application/json",
                    body=json.dumps({"marks": _dicts([("circle", "h8", "h8", "extra")])}))
    assert _eventually(page, lambda: len(held), 2) == 2
    page.wait_for_timeout(QUIET_MS)
    assert drawn(page) == expected

    with page.expect_response(_is_marks_post):
        held[1].continue_()
    page.wait_for_timeout(QUIET_MS)
    assert drawn(page) == expected
    assert _tuples(marks_db.stored(EMPTY_PLY)) == expected
