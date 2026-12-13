"""The mistakes explorer: the player's mistakes over a window, their counts per lens and one selected mistake.

An item is one player ply with a mistakes row or a current plan review (question 033, A); its categories
are the row's category, then the plan review's, the ones `cost.category_costs` counts. The list never builds a game's facts: only the selected item does.
"""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any

import chess

from chess_coach import games, notes
from chess_coach.lenses import cost, dictionary, motifs
from chess_coach.lenses.tactics import material as material_of
from chess_coach.lenses.facts import build_facts
from chess_coach.settings import Settings

# The lenses in the order of the explorer's tabs.
LENSES = ("tactics", "opening", "plans", "endgames", "other")
# The material filter: the player up, level or down in material on the position before the mistake.
MATERIALS = ("up", "level", "down")


def move_label(ply: int, san: str | None) -> str | None:
    """"12. Nf3" for White's ply 23, "12... Nf6" for Black's ply 24."""
    if san is None:
        return None
    number = (ply + 1) // 2
    return f"{number}. {san}" if ply % 2 else f"{number}... {san}"


def san_of(fen: str | None, uci: str | None) -> str | None:
    """The SAN of `uci` in `fen`; None when either is missing or the move is not legal there."""
    if not fen or not uci:
        return None
    try:
        board = chess.Board(fen)
        move = chess.Move.from_uci(uci)
    except ValueError:
        return None
    return board.san(move) if move in board.legal_moves else None


def _category(key: str) -> dict[str, str]:
    return {"key": key, "lens": dictionary.CATEGORIES[key]}


def _details(details: str | None) -> dict[str, Any]:
    """A mistakes row's details JSON as a dict; empty when it is missing or unreadable."""
    try:
        found = json.loads(details) if details else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _phase(details: str | None) -> str | None:
    """The `phase` of a mistakes row's details JSON; None when it is missing or unreadable."""
    return _details(details).get("phase")


def _material(fen: str | None, color: str | None) -> int | None:
    """The player's material balance in pawns on `fen`; None without a readable position."""
    if not fen:
        return None
    try:
        board = chess.Board(fen)
    except ValueError:
        return None
    return material_of(board, chess.WHITE if (color or "white") == "white" else chess.BLACK)


def _items(conn: sqlite3.Connection, profile_id: int, since: str | None, time_class: str | None) -> list[dict]:
    """Every item of the window, newest game first, then by ply; no filter, no page. Each keeps its game's
    ratings and its `material` (`_material` of the position before the move)."""
    plans: dict[tuple[int, int], str] = {}
    for entry in cost.plan_reviews(conn, profile_id, since=since, time_class=time_class):
        if entry["category"] in dictionary.PLAN_CATEGORIES:
            plans[(entry["game_id"], entry["ply"])] = entry["category"]
    items: list[dict] = []
    for game_id, _ in cost.analysed_games(conn, profile_id, since=since, time_class=time_class):
        played_at, opponent, game_class, color, player_rating, opponent_rating = conn.execute(
            "SELECT played_at, opponent_name, time_class, color, player_rating, opponent_rating FROM games"
            " WHERE id = ?", (game_id,)).fetchone()
        rows = {ply: (category, details) for ply, category, details in conn.execute(
            "SELECT ply, category, details_json FROM mistakes WHERE game_id = ? AND category IS NOT NULL"
            " ORDER BY ply, id", (game_id,)).fetchall()
            if category in dictionary.CATEGORIES}
        plan_plies = {ply: category for (game, ply), category in plans.items() if game == game_id}
        moves = {row[0]: row[1:] for row in conn.execute(
            "SELECT ply, color, san, fen_before, best_move_uci, win_drop, time_spent, quality FROM moves"
            " WHERE game_id = ?", (game_id,)).fetchall()}
        for ply in sorted(set(rows) | set(plan_plies)):
            move = moves.get(ply)
            if ply not in rows and (move is None or move[0] != color):
                # A plan review counts only on a move the player made.
                continue
            categories = []
            phase = None
            tags = motifs.empty()
            if ply in rows:
                category, details = rows[ply]
                categories.append(_category(category))
                phase = _phase(details)
                tags = motifs.from_details(details)
            if ply in plan_plies:
                categories.append(_category(plan_plies[ply]))
            _, san, fen, best_uci, drop, spent, quality = move if move is not None else (None,) * 7
            items.append({
                "game_id": game_id, "ply": ply, "categories": categories, "quality": quality,
                "san": san, "move": move_label(ply, san), "best_san": san_of(fen, best_uci),
                "win_drop": drop, "time_spent": spent, "phase": phase, "motifs": tags,
                "played_at": played_at, "opponent_name": opponent, "time_class": game_class, "color": color,
                "player_rating": player_rating, "opponent_rating": opponent_rating,
                "material": _material(fen, color) if move is not None else None,
            })
    return items


def _strength_of(item: dict, band: int) -> str | None:
    """`weaker`, `similar` or `stronger` as on the games list; None without both ratings."""
    player, opponent = item.get("player_rating"), item.get("opponent_rating")
    if player is None or opponent is None:
        return None
    if opponent < player - band:
        return "weaker"
    if opponent > player + band:
        return "stronger"
    return "similar"


def _material_of(item: dict, level: int) -> str | None:
    """`up`, `level` or `down` from the item's material balance; None without a position."""
    value = item.get("material")
    if value is None:
        return None
    if value >= level:
        return "up"
    if value <= -level:
        return "down"
    return "level"


def _keep(items: list[dict], lens: str | None, category: str | None,
          motif: tuple[str, str] | None = None, strength: str | None = None, material: str | None = None,
          band: int = 0, level: int = 1) -> list[dict]:
    if lens in LENSES:
        items = [item for item in items if any(c["lens"] == lens for c in item["categories"])]
    if category in dictionary.CATEGORIES:
        items = [item for item in items if any(c["key"] == category for c in item["categories"])]
    if motif is not None:
        tag_set, key = motif
        items = [item for item in items if key in item["motifs"].get(tag_set, [])]
    if strength in games.STRENGTHS:
        items = [item for item in items if _strength_of(item, band) == strength]
    if material in MATERIALS:
        items = [item for item in items if _material_of(item, level) == material]
    return items


def list_mistakes(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str | None,
                  time_class: str | None, lens: str | None = None, category: str | None = None,
                  page: int = 1, motif: tuple[str, str] | None = None, strength: str | None = None,
                  material: str | None = None) -> dict[str, Any]:
    """One page of the window's items: `items`, `total`, the clamped `page` and `pages`. `strength` compares the
    opponent's rating with the player's within `games.opponent_band`; `material` the player's balance with
    `mistakes.material_level_pawns`."""
    found = _keep(_items(conn, profile_id, since, time_class), lens, category, motif, strength, material,
                  int(settings.get("games.opponent_band")), int(settings.get("mistakes.material_level_pawns")))
    size = int(settings.get("mistakes.page_size"))
    pages = max(1, math.ceil(len(found) / size))
    page = max(1, min(page, pages))
    return {"items": found[(page - 1) * size:page * size], "total": len(found), "page": page, "pages": pages}


def motif_summary(items: list[dict], analysed: int) -> list[dict[str, Any]]:
    """One row per (set, motif) tagged on `items`: its `mistakes`, distinct `games`, `cost_per_game` (the
    items' win% drops over the `analysed` games) and `share` of the largest cost; highest cost first.

    An item with two tags counts in both rows, so the costs do not add up to a lens total.
    """
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        for tag_set in motifs.SETS:
            for key in item.get("motifs", {}).get(tag_set, []):
                group = groups.setdefault((tag_set, key), {"mistakes": 0, "lost": 0.0, "game_ids": set()})
                group["mistakes"] += 1
                group["lost"] += item.get("win_drop") or 0.0
                group["game_ids"].add(item["game_id"])
    rows = [{"set": tag_set, "key": key, "mistakes": group["mistakes"], "games": len(group["game_ids"]),
             "cost_per_game": group["lost"] / analysed if analysed else 0.0}
            for (tag_set, key), group in groups.items()]
    top = max((row["cost_per_game"] for row in rows), default=0.0)
    for row in rows:
        row["share"] = row["cost_per_game"] / top if top > 0 else 0.0
    rows.sort(key=lambda row: (-row["cost_per_game"], row["set"], row["key"]))
    return rows


def summary(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str | None,
            time_class: str | None, lens: str | None = None, category: str | None = None) -> dict[str, Any]:
    """The window's analysed `games`, the item count of each tab, the categories panel's `rows` and the
    tactical `motifs` rows of the tab's items (`category` applied).

    With no lens a row is a lens (its categories summed, its games their union); with a lens, a category of
    it. Counts come from `cost.category_costs`, so they match the dashboard's; cost per game divides the win%
    lost by the window's analysed games.
    """
    games = len(cost.analysed_games(conn, profile_id, since=since, time_class=time_class))
    items = _items(conn, profile_id, since, time_class)
    tabs = {"all": len(items), **{key: len(_keep(items, key, None)) for key in LENSES}}
    groups: dict[str, dict[str, Any]] = {}
    for name, found in cost.category_costs(conn, profile_id, settings, since=since,
                                           time_class=time_class).items():
        category_lens = dictionary.CATEGORIES.get(name)
        if category_lens is None:
            continue
        if lens in LENSES:
            if category_lens != lens:
                continue
            key = name
        else:
            key = category_lens
        group = groups.setdefault(key, {"mistakes": 0, "lost": 0.0, "game_ids": set()})
        group["mistakes"] += found.mistakes
        group["lost"] += found.win_pct_lost
        group["game_ids"] |= found.game_ids
    rows = [{"key": key, "mistakes": group["mistakes"], "games": len(group["game_ids"]),
             "cost_per_game": group["lost"] / games if games else 0.0} for key, group in groups.items()]
    top = max((row["cost_per_game"] for row in rows), default=0.0)
    for row in rows:
        row["share"] = row["cost_per_game"] / top if top > 0 else 0.0
    rows.sort(key=lambda row: (-row["cost_per_game"], row["key"]))
    return {"games": games, "tabs": tabs, "rows": rows,
            "motifs": motif_summary(_keep(items, lens, category), games)}


def detail(conn: sqlite3.Connection, profile_id: int, settings: Settings, game_id: int,
           ply: int) -> dict[str, Any] | None:
    """The selected mistake: the board after the move with its overlays, its figures, the stored coach
    explanation and, for a plan-only ply, the review of the player's note. None when `ply` is not a player
    move of an analysed game of the profile. Only this game's facts are built, and only when needed."""
    game = conn.execute(
        "SELECT color, analysis_engine_key FROM games WHERE id = ? AND profile_id = ? AND analyzed_at IS NOT NULL",
        (game_id, profile_id)).fetchone()
    if game is None or game[1] is None:
        return None
    color, engine_key = game
    move = conn.execute(
        "SELECT color, san, uci, fen_before, best_move_uci, win_drop, time_spent, quality FROM moves"
        " WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone()
    if move is None or move[0] != color:
        return None
    _, san, uci, fen_before, best_uci, drop, spent, quality = move
    board = chess.Board(fen_before)
    played = chess.Move.from_uci(uci)
    board.push(played)
    best_san = san_of(fen_before, best_uci)
    arrow = None
    if best_san is not None and best_uci != uci:
        arrow = [best_uci[:2], best_uci[2:4]]
    row = conn.execute(
        "SELECT id, game_id, ply, lens, category, severity, details_json FROM mistakes"
        " WHERE game_id = ? AND ply = ? AND category IS NOT NULL ORDER BY id", (game_id, ply)).fetchone()
    if row is not None and row[4] not in dictionary.CATEGORIES:
        row = None
    plan = next((entry["category"] for entry in cost.current_reviews(conn, game_id)
                 if entry["ply"] == ply and entry["category"] in dictionary.PLAN_CATEGORIES), None)
    categories = []
    phase = None
    tags = motifs.empty()
    if row is not None:
        categories.append(_category(row[4]))
        phase = _phase(row[6])
        tags = motifs.from_details(row[6])
    if plan is not None:
        categories.append(_category(plan))
    explanation = None
    if row is not None and quality in dictionary.QUALITY_ORDER:
        facts = build_facts(conn, game_id, settings, engine_key)
        explanation = games.explanation(conn, settings, facts, ply, row, games.waiting(conn, settings))
    review = None
    if row is None:
        review = games.note_review(conn, game_id, ply, notes.notes_of(conn, game_id).get(ply, ""), settings)
    return {
        "game_id": game_id, "ply": ply, "fen": board.fen(), "orientation": color,
        "last_move": [uci[:2], uci[2:4]], "arrow": arrow,
        "marker": {"square": uci[2:4], "quality": quality} if quality in dictionary.QUALITY_ORDER else None,
        "san": san, "move": move_label(ply, san), "best_san": best_san, "win_drop": drop, "time_spent": spent,
        "phase": phase, "categories": categories, "quality": quality, "motifs": tags,
        "game_href": f"/games/{game_id}?ply={ply}", "explanation": explanation, "review": review,
    }
