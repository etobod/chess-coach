"""Tactical motif tags of a move, with Lichess puzzle theme names.

The only module that imports `chess_detect` (pinned in pyproject.toml): its tactic
detectors judge one move on one board. A detector that fails is logged and skipped,
so a fault in the package never stops the analysis or the `lenses` job.
`hangingPiece` is kept only when the capture wins material after the whole exchange (SEE > 0).
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Mapping

import chess
from chess_detect.context import MoveContext
from chess_detect.detectors import (
    DiscoveredCheckDetector,
    DoubleCheckDetector,
    ExploitingPinDetector,
    ForkDetector,
    HangingCaptureDetector,
    PinDetector,
    RemovingDefenderMaterialDetector,
    RemovingDefenderMateDetector,
    SkewerDetector,
    TrappedPieceDetector,
)

from chess_coach import see

if TYPE_CHECKING:
    from chess_coach.lenses.facts import PlyFacts

log = logging.getLogger(__name__)

# The theme keys, in the order every tag list follows.
MOTIFS = (
    "mate", "doubleCheck", "discoveredAttack", "fork", "pin", "skewer", "trappedPiece", "hangingPiece",
    "capturingDefender",
)
# `missed`: what the engine's best move would have done; `allowed`: what the opponent's best reply does.
SETS = ("missed", "allowed")

_THEMES = {
    "double_check": "doubleCheck",
    "discovered_check": "discoveredAttack",
    "fork": "fork",
    "pin": "pin",
    "exploiting_pin": "pin",
    "skewer": "skewer",
    "trapped_piece": "trappedPiece",
    "hanging_capture": "hangingPiece",
    "removing_defender_material": "capturingDefender",
    "removing_defender_mate": "capturingDefender",
}

_DETECTORS = (
    DoubleCheckDetector(), DiscoveredCheckDetector(), ForkDetector(), PinDetector(), ExploitingPinDetector(),
    SkewerDetector(), TrappedPieceDetector(), HangingCaptureDetector(), RemovingDefenderMaterialDetector(),
    RemovingDefenderMateDetector(),
)


def detect(board: chess.Board, move: chess.Move) -> list[str]:
    """The motif keys of `move` on `board`, in `MOTIFS` order; `board` is left unchanged."""
    copy = board.copy()
    after = copy.copy(stack=False)
    after.push(move)
    if after.is_checkmate():
        return ["mate"]
    found: set[str] = set()
    for detector in _DETECTORS:
        try:
            hit = detector.detect(MoveContext(copy.copy(), move))
        except Exception:  # noqa: BLE001 - a fault in the package must not stop the analysis
            log.warning("motif detector %s failed on %s %s", type(detector).__name__, board.fen(), move.uci(),
                        exc_info=True)
            continue
        if hit:
            theme = _THEMES.get(detector.key)
            if theme:
                found.add(theme)
    if "hangingPiece" in found and see.see(board, move) <= 0:
        found.discard("hangingPiece")
    return [key for key in MOTIFS if key in found]


def _first(board: chess.Board, line: list[str]) -> chess.Move | None:
    """The first move of `line` when it parses and is legal on `board`."""
    if not line:
        return None
    try:
        move = chess.Move.from_uci(str(line[0]))
    except ValueError:
        return None
    return move if board.is_legal(move) else None


def tags(ply: PlyFacts) -> dict[str, list[str]]:
    """`missed` from the first move of `best_line`, `allowed` from the first move of `reply_line`."""
    result = empty()
    try:
        before = ply.board_before()
        best = _first(before, ply.best_line)
        if best is not None and best.uci() != ply.uci:
            result["missed"] = detect(before, best)
        after = ply.board_after()
        reply = _first(after, ply.reply_line)
        if reply is not None:
            result["allowed"] = detect(after, reply)
    except ValueError:
        log.warning("no motifs for ply %s: bad position or move", ply.ply, exc_info=True)
    return result


def empty() -> dict[str, list[str]]:
    """Empty tag lists of every set."""
    return {name: [] for name in SETS}


def from_details(details: str | None) -> dict[str, list[str]]:
    """The tags stored in a mistakes row's details JSON, each set in `MOTIFS` order.

    Both lists are empty when the JSON or its `motifs` key is missing or not `{"missed": [...], "allowed": [...]}`.
    """
    try:
        data: Any = json.loads(details) if details else {}
    except ValueError:
        return empty()
    found = data.get("motifs") if isinstance(data, dict) else None
    if not isinstance(found, dict) or not all(isinstance(found.get(name), list) for name in SETS):
        return empty()
    return {name: [key for key in MOTIFS if key in found[name]] for name in SETS}


def chips(found: Mapping[str, list[str]]) -> list[dict[str, str]]:
    """One chip per tag, missed first, each set in `MOTIFS` order: its `value` ("missed:fork") and the
    translation keys of its set and its name."""
    return [{"value": f"{name}:{key}", "set_key": f"motif.set.{name}", "name_key": f"motif.{key}"}
            for name in SETS for key in MOTIFS if key in found.get(name, [])]
