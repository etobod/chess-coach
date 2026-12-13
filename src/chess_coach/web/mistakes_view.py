"""The mistakes explorer page: lens tabs, the categories panel, the error list and the selected mistake."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from chess_coach import drills, games
from chess_coach.engine.evaluate import find_engine
from chess_coach.lenses import dashboard, dictionary, mistakes, motifs
from chess_coach.settings import Settings
from chess_coach.web import dashboard_view

Translate = Callable[..., str]
ALL = dashboard_view.ALL
TABS = (ALL, *mistakes.LENSES)
PATH = "/mistakes"
PHASES = ("opening", "middlegame", "endgame")
MINUS = dashboard_view.MINUS
TRAIN_PATH = "/mistakes/train"
# Eligibility results that keep the Add to training button disabled whether or not an engine is found.
BLOCKED = ("already", "nothing_to_drill", "not_unique")
# The glyph of a quality badge.
GLYPHS = {"inaccuracy": "?!", "mistake": "?", "blunder": "??"}


def read_lens(query: Mapping[str, str]) -> str:
    """`?lens=`: a known tab, or All."""
    value = query.get("lens")
    return value if value in TABS else ALL


def read_category(query: Mapping[str, str]) -> str | None:
    """`?category=`: a dictionary key, or None."""
    value = query.get("category")
    return value if value in dictionary.CATEGORIES else None


def read_motif(query: Mapping[str, str]) -> tuple[str, str] | None:
    """`?motif=<set>:<key>`: a set of `motifs.SETS` and a key of `motifs.MOTIFS`, or None."""
    tag_set, _, key = (query.get("motif") or "").partition(":")
    return (tag_set, key) if tag_set in motifs.SETS and key in motifs.MOTIFS else None


def read_strength(query: Mapping[str, str]) -> str | None:
    """`?strength=`: a value of `games.STRENGTHS`, or None."""
    value = query.get("strength")
    return value if value in games.STRENGTHS else None


def read_material(query: Mapping[str, str]) -> str | None:
    """`?material=`: `up`, `level` or `down`, or None."""
    value = query.get("material")
    return value if value in mistakes.MATERIALS else None


def _filters(base: Mapping[str, Any], name: str, values: tuple[str, ...], current: str | None,
             t: Translate) -> list[dict[str, Any]]:
    """One filter group's links: All (without the group's parameter), then each value; the rest of `base` kept."""
    return [{"value": value or ALL, "label": t(f"mistakes.filter.{name}.{value or 'all'}"),
             "href": _href({**base, name: value}), "current": value == current}
            for value in (None, *values)]


def read_page(query: Mapping[str, str]) -> int:
    try:
        return max(1, int(query.get("page") or "1"))
    except ValueError:
        return 1


def read_item(query: Mapping[str, str]) -> tuple[int, int] | None:
    """`?item=<game_id>-<ply>`, or None when it is missing or malformed."""
    game, _, ply = (query.get("item") or "").partition("-")
    if not all(part.isascii() and part.isdigit() for part in (game, ply)):
        return None
    try:
        return int(game), int(ply)
    except ValueError:
        return None


def _href(params: Mapping[str, Any]) -> str:
    """The page's address with the given parameters, the empty ones left out."""
    kept = {key: value for key, value in params.items() if value not in (None, "")}
    return f"{PATH}?{urlencode(kept)}" if kept else PATH


def _lost(value: float) -> str:
    """Win% lost to one decimal, so a column lines up, with a real minus; a zero loss has none."""
    text = f"{abs(value):.1f}"
    return f"{MINUS}{text}" if text.strip("0.") else text


def _drop(value: float | None) -> str | None:
    return None if value is None else _lost(value)


def _chips(categories: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [{**category, "token": dashboard_view.LENS_TOKENS.get(category["lens"])} for category in categories]


def _row(item: dict[str, Any], params: Mapping[str, Any], selected: tuple[int, int]) -> dict[str, Any]:
    key = f"{item['game_id']}-{item['ply']}"
    return {
        **item,
        "key": key,
        "href": _href({**params, "item": key}),
        "glyph": GLYPHS.get(item["quality"]),
        "chips": _chips(item["categories"]),
        "drop": _drop(item["win_drop"]),
        "date": (item["played_at"] or "")[:10],
        "selected": (item["game_id"], item["ply"]) == selected,
    }


def _selected(found: dict[str, Any] | None) -> dict[str, Any] | None:
    """The board holder's data attributes and the panel's figures of `mistakes.detail`."""
    if found is None:
        return None
    marker = found["marker"]
    return {
        **found,
        "data_last_move": "".join(found["last_move"]) if found["last_move"] else None,
        "data_arrow": "".join(found["arrow"]) if found["arrow"] else None,
        "data_mark": f"{marker['square']}:{marker['quality']}" if marker else None,
        "glyph": GLYPHS.get(found["quality"]),
        "chips": _chips(found["categories"]),
        "motif_chips": motifs.chips(found.get("motifs") or {}),
        "phase": found["phase"] if found["phase"] in PHASES else None,
        "drop": _drop(found["win_drop"]),
        "time": None if found["time_spent"] is None else dashboard_view._number(found["time_spent"]),
        "open_href": f"{found['game_href']}&{urlencode({'back': '/games'})}",
    }


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings,
         t: Translate, today: date | None = None) -> dict[str, Any]:
    """The page's context over the dashboard's window; `today` is the UTC date by default."""
    today = today or datetime.now(timezone.utc).date()
    chosen = dashboard_view.read_class(query, settings)
    time_class = None if chosen == ALL else chosen
    days = int(settings.get("dashboard.window_days"))
    since, _ = dashboard.window(today, days)
    lens = read_lens(query)
    category = read_category(query)
    if category is not None and lens == ALL:
        lens = dictionary.CATEGORIES[category]
    mismatch = category is not None and dictionary.CATEGORIES[category] != lens
    lens_filter = None if lens == ALL else lens
    motif = read_motif(query)
    motif_value = None if motif is None else ":".join(motif)
    found = mistakes.summary(conn, profile_id, settings, since, time_class, lens_filter, category)
    strength = read_strength(query)
    material = read_material(query)
    narrow = {"strength": strength, "material": material}
    plain = {"time_class": chosen, "lens": lens_filter, "category": category, **narrow}
    base = {**plain, "motif": motif_value}
    context: dict[str, Any] = {
        "classes": [{"value": value, "label": dashboard_view.class_label(value, t),
                     "href": _href({"time_class": value, "lens": lens_filter}), "current": value == chosen}
                    for value in dashboard_view.toggle_classes(settings)],
        "games": found["games"],
        "lens": lens,
        "category": category,
        "tabs": [{"key": key, "count": found["tabs"].get(key, 0), "token": dashboard_view.LENS_TOKENS.get(key),
                  "href": _href({"time_class": chosen, "lens": None if key == ALL else key}),
                  "current": key == lens}
                 for key in TABS if key != "other" or found["tabs"].get(key, 0) > 0 or lens == key],
        "empty": None, "empty_lens": False, "rows": [], "list": None, "selected": None,
        "all_href": _href({"time_class": chosen}),
        "clear_href": _href({"time_class": chosen, "lens": lens_filter, **narrow}) if category else None,
        "filters": [{"name": name, "label": t(f"mistakes.filter.{name}.label"),
                     "links": _filters(base, name, values, current, t)}
                    for name, values, current in (("strength", games.STRENGTHS, strength),
                                                  ("material", mistakes.MATERIALS, material))],
        "motif": motif_value,
        "motifs": [{
            **row,
            "value": f"{row['set']}:{row['key']}",
            "set_key": f"motif.set.{row['set']}",
            "name_key": f"motif.{row['key']}",
            "cost": _lost(row["cost_per_game"]),
            "width": round(row["share"] * 100, 1),
            "href": _href({**plain, "motif": f"{row['set']}:{row['key']}"}),
            "current": f"{row['set']}:{row['key']}" == motif_value,
        } for row in found["motifs"]],
        "clear_motif_href": _href(plain) if motif is not None else None,
    }
    if not found["tabs"].get(ALL):
        context["empty"] = t("mistakes.empty", time_class=dashboard_view.class_label(chosen, t), days=days)
        return context
    context["rows"] = [{
        **row,
        "lens": row["key"] if lens == ALL else lens,
        "token": dashboard_view.LENS_TOKENS.get(row["key"] if lens == ALL else lens),
        "cost": _lost(row["cost_per_game"]),
        "width": round(row["share"] * 100, 1),
        "href": _href({"time_class": chosen, "lens": row["key"], **narrow}) if lens == ALL
        else _href({"time_class": chosen, "lens": lens, "category": row["key"], **narrow}),
        "current": lens != ALL and row["key"] == category,
    } for row in found["rows"]]
    listing = None if mismatch else mistakes.list_mistakes(conn, profile_id, settings, since, time_class,
                                                         lens_filter, category, read_page(query), motif,
                                                         strength, material)
    if listing is None or not listing["items"]:
        context["empty_lens"] = True
        return context
    asked = read_item(query)
    keys = [(item["game_id"], item["ply"]) for item in listing["items"]]
    selected = asked if asked in keys else keys[0]
    params = {**base, "page": listing["page"] if listing["page"] > 1 else None}
    context["list"] = {
        "items": [_row(item, params, selected) for item in listing["items"]],
        "total": listing["total"], "page": listing["page"], "pages": listing["pages"],
        "prev": _href({**base, "page": listing["page"] - 1}) if listing["page"] > 1 else None,
        "next": _href({**base, "page": listing["page"] + 1}) if listing["page"] < listing["pages"] else None,
    }
    context["selected"] = panel(conn, profile_id, settings, *selected)
    return context


def training(conn: sqlite3.Connection, settings: Settings, game_id: int, ply: int) -> dict[str, Any]:
    """The Add to training button of a move: its eligibility result and whether it is disabled.
    `unknown` stays enabled only when an engine is found to decide it; the engine is never started."""
    result = drills.eligibility(conn, game_id, ply, settings)
    disabled = result in BLOCKED or (result == "unknown" and find_engine(settings) is None)
    return {"result": result, "disabled": disabled, "action": TRAIN_PATH, "game_id": game_id, "ply": ply}


def panel(conn: sqlite3.Connection, profile_id: int, settings: Settings, game_id: int,
          ply: int) -> dict[str, Any] | None:
    """The selected panel of one player move, with its Add to training button; None when it is not one."""
    found = _selected(mistakes.detail(conn, profile_id, settings, game_id, ply))
    if found is not None:
        found["training"] = training(conn, settings, game_id, ply)
    return found
