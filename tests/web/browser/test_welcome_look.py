"""Plan 072 (AC-06): the first-run wizard's failed step in a real browser.

The page is the app's own `/welcome/progress` (template and stylesheets of the running `coach serve`); only the
wizard's jobs are given, through `jobs.get_many`, since the session that names them comes from the welcome form.
The expected colour is the `--cc-blunder` token as the browser resolves it, never a hard-coded value.
"""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from chess_coach import jobs
from chess_coach.web.app import create_app

BASE_URL = "http://127.0.0.1:8765"
# Screenshots may round a colour channel; anything closer than this is the same colour.
SAME_COLOUR = 3


def _job(kind, state, cause=None):
    return {"id": 1, "kind": kind, "state": state, "params": {}, "total": 0, "done": 0,
            "stats": None if cause is None else {"cause": cause}, "error": None,
            "started_at": None, "finished_at": None}


def _wizard_html(tmp_path, monkeypatch, steps):
    """The full `/welcome/progress` page the app renders for these jobs."""
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    monkeypatch.setattr(jobs, "get_many", lambda job_ids, conn=None: steps)
    client = TestClient(create_app(folder), base_url=BASE_URL)
    answer = client.get("/welcome/progress")
    assert answer.status_code == 200, answer.status_code
    return answer.text


def _open(page, site, html):
    """Show `html` at the running site's `/welcome/progress`, so its stylesheets come from `coach serve`."""
    url = f"{site.address.rstrip('/')}/welcome/progress"
    page.route(url, lambda route: route.fulfill(status=200, content_type="text/html", body=html))
    page.goto(url)
    page.wait_for_load_state("networkidle")


def _middle_pixel(locator):
    shot = Image.open(io.BytesIO(locator.screenshot())).convert("RGB")
    return shot.getpixel((shot.width // 2, shot.height // 2))


def _token_colour(page, token):
    """The token's colour as the page resolves it, as (r, g, b)."""
    text = page.evaluate(
        """token => {
            const probe = document.createElement('div');
            probe.style.color = `var(${token})`;
            document.body.appendChild(probe);
            const colour = getComputedStyle(probe).color;
            probe.remove();
            return colour;
        }""",
        token,
    )
    return tuple(int(part) for part in text[text.index("(") + 1:text.index(")")].split(",")[:3])


def _close(a, b):
    return all(abs(x - y) <= SAME_COLOUR for x, y in zip(a, b))


@pytest.mark.parametrize("width", [375, 1440])
def test_failed_step_bar_is_red(page, site, tmp_path, monkeypatch, width):
    html = _wizard_html(tmp_path, monkeypatch, [
        _job("setup_engine", "failed", "engine_build"),
        _job("sync", "queued"),
    ])
    page.set_viewport_size({"width": width, "height": 900})
    _open(page, site, html)

    failed = page.locator(".step--failed .step__bar")
    queued = page.locator(".step--queued .step__bar")
    assert failed.count() == 1 and queued.count() == 1
    red = _token_colour(page, "--cc-blunder")

    failed_pixel = _middle_pixel(failed)
    queued_pixel = _middle_pixel(queued)
    assert _close(failed_pixel, red), (failed_pixel, red)
    assert not _close(queued_pixel, failed_pixel), (queued_pixel, failed_pixel)
