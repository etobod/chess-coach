"""The games list page: filters read from the query string, the rows and the pages (B-17)."""

from __future__ import annotations

import datetime as dt
import math
import sqlite3
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode

from chess_coach import games
from chess_coach.settings import TIME_CLASSES, Settings

# The date select of the filter bar: value -> days back (None: the start of this year; "all": no limit).
DATE_CHOICES = ("30d", "90d", "year", "all")
DATE_DAYS = {"30d": 30, "90d": 90}
SQLITE_MAX_INT = 2**63 - 1
FILTER_KEYS = ("time_class", "result", "opening", "date", "strength")
# The win-chance graph's SVG viewBox; the SVG stretches to its box.
GRAPH_WIDTH = 840
GRAPH_HEIGHT = 110
# The game page's step sounds (Kenney Impact Sounds, CC0; see THIRD_PARTY_LICENSES.md).
SOUNDS = {
    "move": "/static/sounds/impactWood_light_000.ogg",
    "capture": "/static/sounds/impactWood_heavy_000.ogg",
}


def read_filters(query: Mapping[str, str]) -> dict[str, str]:
    """The filters of the query string, each kept only when it is a known value."""
    chosen: dict[str, str] = {}
    if query.get("time_class") in TIME_CLASSES:
        chosen["time_class"] = query["time_class"]
    if query.get("result") in games.RESULTS:
        chosen["result"] = query["result"]
    opening = (query.get("opening") or "").strip()
    if opening:
        chosen["opening"] = opening
    if query.get("date") in DATE_CHOICES and query.get("date") != "all":
        chosen["date"] = query["date"]
    if query.get("strength") in games.STRENGTHS:
        chosen["strength"] = query["strength"]
    return chosen


def read_page(query: Mapping[str, str]) -> int:
    try:
        return max(1, int(query.get("page", "1")))
    except ValueError:
        return 1


def since(date: str | None, today: dt.date | None = None) -> str | None:
    """The first day the date choice keeps, as an ISO date: "30d" and "90d" keep the N days ending today, as
    `lenses.dashboard.window`; "year" the days since January 1st."""
    today = today or dt.date.today()
    if date in DATE_DAYS:
        return (today - dt.timedelta(days=DATE_DAYS[date] - 1)).isoformat()
    if date == "year":
        return dt.date(today.year, 1, 1).isoformat()
    return None


def query_string(filters: Mapping[str, str], page: int = 1) -> str:
    params = [(key, filters[key]) for key in FILTER_KEYS if filters.get(key)]
    if page > 1:
        params.append(("page", str(page)))
    return urlencode(params)


def _href(filters: Mapping[str, str], page: int = 1) -> str:
    text = query_string(filters, page)
    return f"/games?{text}" if text else "/games"


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings) -> dict[str, Any]:
    filters = read_filters(query)
    page = read_page(query)
    page_size = int(settings.get("games.page_size"))
    criteria = {key: value for key, value in filters.items() if key != "date"}
    if filters.get("date"):
        criteria["since"] = since(filters["date"])
    band = int(settings.get("games.opponent_band"))
    # The OFFSET must fit SQLite's 64-bit integer; any page that far is past the end anyway.
    page = min(page, SQLITE_MAX_INT // page_size)
    rows, total = games.list_games(conn, profile_id, criteria, page, page_size, band=band)
    pages = max(1, math.ceil(total / page_size))
    if page > pages:
        # A page past the end (an old link, fewer games now) shows the last page.
        page = pages
        rows, total = games.list_games(conn, profile_id, criteria, page, page_size, band=band)
    everything, analysed = conn.execute(
        "SELECT COUNT(*), COUNT(analyzed_at) FROM games WHERE profile_id = ?", (profile_id,)).fetchone()
    back = query_string(filters, page)
    for row in rows:
        row["href"] = f"/games/{row['id']}" + (f"?{urlencode({'back': back})}" if back else "")
        row["state"] = row_state(row)
    return {
        "filters": filters,
        "page": page,
        "pages": pages,
        "prev_href": _href(filters, page - 1) if page > 1 else None,
        "next_href": _href(filters, page + 1) if page < pages else None,
        "rows": rows,
        "total": total,
        "everything": everything,
        "analysed": analysed,
        # What the page's poll sends back, so the server answers only what changed (`poll_changes`).
        "seen": ",".join(row["state"] for row in rows),
        "seen_count": f"{total}.{everything}.{analysed}",
        "openings": games.opening_names(conn, profile_id),
        "time_classes": TIME_CLASSES,
        "results": games.RESULTS,
        "dates": DATE_CHOICES,
        "strengths": games.STRENGTHS,
        "band": band,
        "clear_href": "/games",
        "url": _href(filters, page),
    }


def row_state(row: Mapping[str, Any]) -> str:
    """What the games list shows of a row that an analysis can change: `<id>.<1|0 analysed>.<inaccuracies>.
    <mistakes>.<blunders>`."""
    analysed = 1 if row.get("analysed") else 0
    counts = (int(row.get(key) or 0) for key in ("inaccuracies", "mistakes", "blunders"))
    return ".".join([str(row["id"]), str(analysed), *map(str, counts)])


def _seen_rows(seen: str) -> list[tuple[int, str]] | None:
    """The `(id, state)` pairs of a poll's `seen` value, in list order; None when it cannot be read."""
    if not seen:
        return []
    pairs = []
    for state in seen.split(","):
        fields = state.split(".")
        if len(fields) != 5 or not all(field.isascii() and field.isdigit() and len(field) < 20 for field in fields):
            return None
        pairs.append((int(fields[0]), state))
    if len({game_id for game_id, _ in pairs}) != len(pairs):
        return None
    return pairs


def poll_changes(listing: Mapping[str, Any], seen: str, seen_count: str, seen_pages: str) -> dict[str, Any] | None:
    """What a Games poll must change on a page that showed `seen` (its rows' states), `seen_count` and
    `seen_pages`, now that the list is `listing`: the `new` rows at the top, the ids of the rows `dropped` off the
    page, the kept rows whose state `changed`, and whether the `count` line changed. None when only the whole
    results can follow: `seen` unreadable or empty, another number of pages, or rows that are not "new ones at
    the top, then the leading rows of `seen` in the same order"."""
    old = _seen_rows(seen)
    if not old or seen_pages != str(listing["pages"]):
        return None
    rows = listing["rows"]
    if not rows:
        # An emptied page needs the whole results: the "no games match" note and its Clear button.
        return None
    old_ids = [game_id for game_id, _ in old]
    old_state = dict(old)
    new = 0
    while new < len(rows) and rows[new]["id"] not in old_state:
        new += 1
    kept = rows[new:]
    if [row["id"] for row in kept] != old_ids[:len(kept)]:
        return None
    return {
        "new": rows[:new],
        "dropped": old_ids[len(kept):],
        "changed": [row for row in kept if row["state"] != old_state[row["id"]]],
        "count": seen_count != listing["seen_count"],
    }


def read_ply(query: Mapping[str, str], count: int) -> int:
    """The position a `?ply=N` link opens on: 0 is the start, `count` the end (also without `ply`).

    A number outside the game gives the nearest end; anything else the end.
    """
    try:
        ply = int(query.get("ply", str(count)))
    except ValueError:
        return count
    return max(0, min(count, ply))


def back_href(back: str | None) -> str:
    """The "All games" link of a game page: the list with the filters `back` carries.

    `back` is the list's query string; only the known filters and the page are kept, so a full
    address or `//host` in it gives plain `/games`.
    """
    query = dict(parse_qsl(back or "", keep_blank_values=False))
    return _href(read_filters(query), read_page(query))


def _num(value: float) -> str:
    return f"{value:.1f}"


def graph(points: list[dict[str, Any]], width: int, height: int) -> dict[str, Any] | None:
    """The win-chance graph's drawing: White's area above the centre line, Black's below.

    The x axis runs from the start (x 0, an even game) to the last ply (x `width`); a ply
    without analysis keeps the previous height. Dots and hit areas are in percent of the box,
    so the HTML around the stretched SVG can place them. None when no ply has a win%.
    """
    if not points or all(point["win"] is None for point in points):
        return None
    count = len(points)
    middle = height / 2
    coords = [(0.0, middle)]
    win = 50.0
    for index, point in enumerate(points, start=1):
        if point["win"] is not None:
            win = point["win"]
        coords.append((index / count * width, height - win / 100 * height))
    def polygon(pick):
        edge = [(0.0, middle)] + [(x, pick(y, middle)) for x, y in coords] + [(float(width), middle)]
        return " ".join(f"{_num(x)},{_num(y)}" for x, y in edge)
    dots = []
    for index, point in enumerate(points, start=1):
        if point["quality"] and point["win"] is not None:
            dots.append({"ply": point["ply"], "quality": point["quality"],
                         "left": round(index / count * 100, 2), "top": round(100 - point["win"], 2)})
    return {
        "width": width,
        "height": height,
        "middle": middle,
        "white": polygon(min),
        "black": polygon(max),
        "dots": dots,
        "step": round(100 / count, 4),
    }
