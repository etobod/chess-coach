"""Helpers of the browser tests of the game page's board marks (`from marks_page import ...`)."""

from __future__ import annotations

import importlib.util
import json
import re
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LOCALES = ROOT / "src" / "chess_coach" / "locales"
SEED = ROOT / "tools" / "seed_ui_data.py"
COLOUR = re.compile(r"annotation--(\w+)")


@cache
def seed_module():
    """`tools/seed_ui_data.py` as a module, for its seeded marks (`MARKS`, `MARKS_PLY`)."""
    spec = importlib.util.spec_from_file_location("seed_ui_data", SEED)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seeded_marks() -> tuple[int, list[tuple[str, str, str, str]]]:
    """The seed's marked ply and its marks as sorted `(kind, orig, dest, colour)` tuples."""
    seed = seed_module()
    return seed.MARKS_PLY, sorted((m["kind"], m["orig"], m["dest"], m["colour"]) for m in seed.MARKS)


def open_game(page, site, ply: int) -> None:
    """Open the site's third game at position `ply` and wait for the board."""
    page.goto(f"{site.address}games/{site.game_id}?ply={ply}")
    page.wait_for_selector(".board__surface svg")


def square_point(page, square: str) -> tuple[float, float]:
    """The centre of `square` on the board, in page coordinates."""
    box = page.locator(f'.board__surface rect[data-square="{square}"]').bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _point(page, where) -> tuple[float, float]:
    return square_point(page, where) if isinstance(where, str) else (float(where[0]), float(where[1]))


def right_drag(page, start, end, modifiers=()) -> None:
    """A right press on `start` and a release on `end` (a square name or a point), with `modifiers` held."""
    begin, finish = _point(page, start), _point(page, end)
    for key in modifiers:
        page.keyboard.down(key)
    try:
        page.mouse.move(*begin)
        page.mouse.down(button="right")
        page.mouse.move(*finish)
        page.mouse.up(button="right")
    finally:
        for key in reversed(modifiers):
            page.keyboard.up(key)


def drawn(page) -> list[tuple[str, str, str, str]]:
    """The user marks on the board as sorted `(kind, orig, dest, colour)` tuples."""
    found = page.evaluate(
        """() => {
            const surface = document.querySelector(".board__surface")
            const marks = []
            for (const arrow of surface.querySelectorAll("g.arrow.annotation-arrow[data-arrow]")) {
                const squares = arrow.getAttribute("data-arrow")
                marks.push(["arrow", squares.slice(0, 2), squares.slice(2, 4), arrow.getAttribute("class")])
            }
            const rects = [...surface.querySelectorAll("rect[data-square]")]
            for (const circle of surface.querySelectorAll("circle.annotation-circle")) {
                const box = circle.getBoundingClientRect()
                const x = box.left + box.width / 2, y = box.top + box.height / 2
                const rect = rects.find((r) => {
                    const b = r.getBoundingClientRect()
                    return x >= b.left && x < b.right && y >= b.top && y < b.bottom
                })
                const square = rect ? rect.getAttribute("data-square") : null
                marks.push(["circle", square, square, circle.getAttribute("class")])
            }
            return marks
        }"""
    )
    marks = []
    for kind, orig, dest, classes in found:
        match = COLOUR.search(classes or "")
        marks.append((kind, orig, dest, match.group(1) if match else None))
    return sorted(marks, key=lambda mark: tuple(part or "" for part in mark))


def catalogue(language: str) -> dict:
    """The UI text catalogue of `language`."""
    return json.loads((LOCALES / f"{language}.json").read_text(encoding="utf-8"))
