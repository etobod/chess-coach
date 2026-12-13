"""Running the lenses over one game and storing one category per ply of the player.

No engine: the move qualities are recomputed from the stored win% drops with the
current thresholds, the lenses read the game's facts, and the game's `mistakes`
rows are replaced in one transaction.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Callable, Iterable

from chess_coach import repertoire, winpct
from chess_coach.lenses import dictionary, motifs
from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import GameFacts, build_facts
from chess_coach.settings import Settings

Lens = Callable[[GameFacts, Settings], list[Candidate]]

logger = logging.getLogger(__name__)


def default_lenses() -> list[Lens]:
    """Every lens, in the order they run."""
    from chess_coach.lenses import endgames, opening, plans, tactics

    return [tactics.analyze, plans.analyze, endgames.analyze, opening.analyze]


def _recompute_quality(conn: sqlite3.Connection, game_id: int, settings: Settings) -> None:
    rows = conn.execute(
        "SELECT ply, win_drop, win_before, quality FROM moves WHERE game_id = ? AND win_drop IS NOT NULL"
        " AND win_before IS NOT NULL",
        (game_id,),
    ).fetchall()
    for ply, drop, before, old in rows:
        new = winpct.quality(drop, before, settings)
        if new != old:
            conn.execute("UPDATE moves SET quality = ? WHERE game_id = ? AND ply = ?", (new, game_id, ply))


def _first(candidates: list[Candidate], order: Iterable[str]) -> Candidate | None:
    for category in order:
        for candidate in candidates:
            if candidate.category == category:
                return candidate
    return None


def choose(facts: GameFacts, candidates: list[Candidate], settings: Settings) -> list[dict]:
    """One row per ply of the player: a game-level category, else the move priority, else "other"."""
    minimum = settings.get("lenses.min_quality")
    by_ply: dict[int, list[Candidate]] = {}
    for candidate in candidates:
        by_ply.setdefault(candidate.ply, []).append(candidate)
    rows = []
    for ply in facts.player_plies():
        found = by_ply.get(ply.ply, [])
        qualifies = dictionary.at_least(ply.quality, minimum)
        move = _first(found, dictionary.MOVE_PRIORITY) if qualifies else None
        move_category = move.category if move is not None else None
        if move is None and qualifies:
            move_category = dictionary.OTHER_BY_PHASE[ply.phase]
        game = _first(found, dictionary.GAME_LEVEL)
        details = {
            "win_drop": ply.win_drop,
            "phase": ply.phase,
            "player_rating": facts.player_rating,
            "opponent_rating": facts.opponent_rating,
            "best_line": ply.best_line,
            "reply_line": ply.reply_line,
        }
        if game is not None:
            details.update(game.details)
            details["move_category"] = move_category
            details["motifs"] = motifs.tags(ply)
            rows.append({"ply": ply.ply, "lens": game.lens, "category": game.category,
                         "severity": ply.quality or "game", "details": details})
        elif move is not None:
            details.update(move.details)
            details["motifs"] = motifs.tags(ply)
            rows.append({"ply": ply.ply, "lens": move.lens, "category": move.category,
                         "severity": ply.quality, "details": details})
        elif move_category is not None:
            details["motifs"] = motifs.tags(ply)
            rows.append({"ply": ply.ply, "lens": dictionary.CATEGORIES[move_category], "category": move_category,
                         "severity": ply.quality, "details": details})
    return rows


def _repertoire_exit(facts: GameFacts) -> repertoire.Exit | None:
    """The game's exit from the repertoire of the player's colour; None without a usable file."""
    try:
        index = repertoire.load(facts.color)
    except (repertoire.RepertoireError, OSError):
        logger.exception("the %s repertoire file could not be read; no exits", facts.color)
        return None
    return None if index is None else repertoire.find_exit(facts, index)


def _exit_candidate(facts: GameFacts, found: repertoire.Exit | None, settings: Settings) -> list[Candidate]:
    """`left_repertoire` for a player's exit of quality at least `lenses.min_quality`."""
    if found is None or not found.by_player:
        return []
    ply = facts.by_ply().get(found.ply)
    if ply is None or not dictionary.at_least(ply.quality, settings.get("lenses.min_quality")):
        return []
    return [Candidate(ply=found.ply, lens=dictionary.CATEGORIES["left_repertoire"], category="left_repertoire",
                      details={"repertoire_moves": found.repertoire_moves})]


def run_lenses(conn: sqlite3.Connection, game_id: int, settings: Settings, engine_key: str | None,
               lenses: list[Lens] | None = None) -> int:
    """Recompute the game's qualities, categories and repertoire exit; returns the number of `mistakes` rows.

    The exit is found whatever `lenses` is given, and stored with the categories in one transaction.
    """
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        _recompute_quality(conn, game_id, settings)
        facts = build_facts(conn, game_id, settings, engine_key)
        found = _repertoire_exit(facts)
        candidates: list[Candidate] = []
        for lens in default_lenses() if lenses is None else lenses:
            candidates.extend(lens(facts, settings))
        candidates.extend(_exit_candidate(facts, found, settings))
        rows = choose(facts, candidates, settings)
        conn.execute("DELETE FROM repertoire_exits WHERE game_id = ?", (game_id,))
        if found is not None:
            conn.execute(
                "INSERT INTO repertoire_exits (game_id, ply, by_player, san, uci, repertoire_moves_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (game_id, found.ply, int(found.by_player), found.san, found.uci,
                 json.dumps(found.repertoire_moves)),
            )
        conn.execute("DELETE FROM mistakes WHERE game_id = ?", (game_id,))
        conn.executemany(
            "INSERT INTO mistakes (game_id, ply, lens, category, severity, details_json) VALUES (?, ?, ?, ?, ?, ?)",
            [(game_id, row["ply"], row["lens"], row["category"], row["severity"], json.dumps(row["details"]))
             for row in rows],
        )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    return len(rows)
