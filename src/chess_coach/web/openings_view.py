"""The openings page: the colour's tiles, opening tree, selected node and repertoire exits (D-09)."""

from __future__ import annotations

import sqlite3
from typing import Any, Callable, Mapping

from chess_coach import openings, repertoire
from chess_coach.settings import Settings

Translate = Callable[..., str]
MINUS = "−"


def read_color(query: Mapping[str, str]) -> str:
    """`?color=`, White unless it names a known colour."""
    color = query.get("color")
    return color if color in repertoire.COLORS else "white"


def analysed_ids(conn: sqlite3.Connection, profile_id: int) -> list[int]:
    """The profile's analysed games, newest first."""
    return [row[0] for row in conn.execute(
        "SELECT id FROM games WHERE profile_id = ? AND analyzed_at IS NOT NULL ORDER BY played_at DESC, id DESC",
        (profile_id,),
    )]


def signed(value: float | None) -> str:
    """A player eval in pawns with its sign and a real minus; a dash without a value."""
    if value is None:
        return "–"
    text = f"{abs(value):.1f}"
    if text == "0.0":
        return "0.0"
    return f"{MINUS if value < 0 else '+'}{text}"


def percent(value: float | None) -> str:
    return "–" if value is None else f"{value:.0f}%"


def move_text(move_number: int, color: str, san: str) -> str:
    """"7. Re1" for White, "3... e6" for Black."""
    return f"{move_number}{'.' if color == 'white' else '...'} {san}"


def _tone(value: float | None) -> str:
    return "loss" if value is not None and value < 0 else "neutral"


def _tiles(found: openings.Tiles, color: str, settings: Settings, index: repertoire.Repertoire | None,
           t: Translate) -> list[dict[str, Any]]:
    depth = int(settings.get("thresholds.opening_move_number"))
    check = int(settings.get("repertoire.check_move"))
    tiles = [
        {"label": t(f"openings.tile.score.{color}"), "value": percent(found.score.value),
         "note": t("openings.based_on", count=found.score.base), "tone": "neutral"},
        {"label": t("openings.tile.eval", move=depth), "value": signed(found.eval_after.value),
         "note": t("openings.based_on", count=found.eval_after.base), "tone": _tone(found.eval_after.value)},
    ]
    if index is None:
        still = {"value": "–", "note": t("openings.tile.no_file")}
    elif found.still_in == openings.PENDING:
        still = {"value": "…", "note": t("openings.tile.pending")}
    else:
        stat = found.still_in
        still = {"value": percent(stat.value), "note": t("openings.tile.still_in_note", lines=index.lines,
                                                         count=stat.base)}
    tiles.append({"label": t("openings.tile.still_in", move=check), "tone": "neutral", **still})
    costliest = found.costliest
    if index is None:
        tiles.append({"label": t("openings.tile.costliest"), "value": "–", "note": t("openings.tile.no_file"),
                      "tone": "neutral"})
    elif costliest is None or costliest.win_drop <= 0:
        # A deviation that lost nothing is not billed as the costliest.
        note = t("openings.tile.no_exits") if costliest is None else t("openings.tile.no_cost")
        tiles.append({"label": t("openings.tile.costliest"), "value": "–", "note": note, "tone": "neutral"})
    else:
        instead = ", ".join(move_text(costliest.move_number, color, san) for san in costliest.repertoire_moves)
        tiles.append({
            "label": t("openings.tile.costliest"),
            "value": move_text(costliest.move_number, color, costliest.san),
            "note": t("openings.tile.costliest_note", change=signed(costliest.eval_change.value), instead=instead),
            "tone": "mistake",
        })
    return tiles


def _rows(found: openings.Tree, color: str, selected: str | None, t: Translate) -> list[dict[str, Any]]:
    rows = []
    for row in found.rows:
        share = (lambda part: 100 * part / row.games) if row.games else (lambda part: 0.0)
        rows.append({
            "key": row.key,
            "label": row.label,
            "depth": row.depth,
            "games": row.games,
            "wins": row.wins,
            "draws": row.draws,
            "losses": row.losses,
            "win_share": round(share(row.wins), 1),
            "draw_share": round(share(row.draws), 1),
            "loss_share": round(share(row.losses), 1),
            "results": t("openings.results", wins=row.wins, draws=row.draws, losses=row.losses),
            "eval": signed(row.eval_after.value),
            "eval_tone": _tone(row.eval_after.value),
            "in_repertoire": row.in_repertoire,
            "href": f"?color={color}&node={row.key}",
            "selected": row.key == selected,
        })
    return rows


def _path(found: openings.Tree, key: str) -> str:
    """The whole move path of a row, from the first move."""
    by_key = {row.key: row for row in found.rows}
    sans: list[str] = []
    row = by_key.get(key)
    while row is not None:
        sans = row.sans + sans
        row = by_key.get(row.parent) if row.parent else None
    return openings.label(1, sans)


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings,
         t: Translate) -> dict[str, Any] | None:
    """The page's values, or None when the profile has no analysed game (the empty state)."""
    ids = analysed_ids(conn, profile_id)
    if not ids:
        return None
    color = read_color(query)
    games = openings.load_games(conn, ids)
    try:
        index = repertoire.load(color)
    except (repertoire.RepertoireError, OSError):
        index = None
    file_info = repertoire.info(color)
    found_tree = openings.tree(games, color, settings, index)
    found_tiles = openings.tiles(games, color, settings, index, pending=openings.lenses_pending(conn))
    keys = [row.key for row in found_tree.rows]
    asked = query.get("node")
    selected_key = asked if asked in keys else (keys[0] if keys else None)
    selected = None
    if selected_key is not None:
        row = found_tree.rows[keys.index(selected_key)]
        selected = {
            "key": row.key,
            "fen": row.fen,
            "path": _path(found_tree, row.key),
            "games": row.games,
            "stats": t("openings.selected.stats", won=percent(100 * row.wins / row.games if row.games else None),
                       move=int(settings.get("thresholds.opening_move_number")), eval=signed(row.eval_after.value)),
            "orientation": color,
        }
    if found_tree.rows:
        tree_message = None
    elif found_tree.games == 0:
        tree_message = t(f"openings.tree.no_games.{color}")
    else:
        tree_message = t("openings.tree.empty", count=found_tree.min_games)
    if file_info is None:
        card = {"state": "none", "title": t(f"openings.repertoire.none.{color}"),
                "meta": t("openings.repertoire.none_help"), "action": t("openings.repertoire.add")}
    elif file_info["error"]:
        card = {"state": "error", "title": t(f"openings.repertoire.file.{color}"),
                "meta": t("openings.repertoire.unreadable"), "action": t("openings.repertoire.replace")}
    else:
        card = {"state": "stored", "title": t(f"openings.repertoire.file.{color}"), "lines": file_info["lines"],
                "meta": t("openings.repertoire.uploaded", date=file_info["updated"].strftime("%Y-%m-%d")),
                "action": t("openings.repertoire.replace")}
    leaves = [{
        "played": move_text(group.move_number, color, group.san),
        "instead": ", ".join(move_text(group.move_number, color, san) for san in group.repertoire_moves),
        "note": t("openings.exit.note", games=group.games, score=percent(group.score.value)),
    } for group in openings.exits(games, color, settings)] if index is not None else []
    return {
        "color": color,
        "total": len(games),
        "colors": [{"value": value, "label": t(f"openings.as.{value}"), "pressed": value == color,
                    "href": f"?color={value}"} for value in repertoire.COLORS],
        "tiles": _tiles(found_tiles, color, settings, index, t),
        "rows": _rows(found_tree, color, selected_key, t),
        "tree_message": tree_message,
        "depth": int(settings.get("thresholds.opening_move_number")),
        "selected": selected,
        "card": card,
        "settings_href": "/settings#group-repertoire",
        "leaves": leaves,
        "has_file": index is not None,
    }
