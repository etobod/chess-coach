"""Plans lens: bad exchange.

A capture by the player, of quality at least `lenses.min_quality`, that the
opponent's next move recaptures on the same square.
"""

from __future__ import annotations

import chess

from chess_coach.lenses import dictionary
from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import GameFacts
from chess_coach.settings import Settings

LENS = "plans"


def analyze(facts: GameFacts, settings: Settings) -> list[Candidate]:
    minimum = settings.get("lenses.min_quality")
    by_ply = facts.by_ply()
    candidates = []
    for ply in facts.player_plies():
        if not dictionary.at_least(ply.quality, minimum):
            continue
        move = chess.Move.from_uci(ply.uci)
        if not ply.board_before().is_capture(move):
            continue
        reply = by_ply.get(ply.ply + 1)
        if reply is None or reply.is_player:
            continue
        answer = chess.Move.from_uci(reply.uci)
        if answer.to_square == move.to_square and reply.board_before().is_capture(answer):
            candidates.append(Candidate(ply=ply.ply, lens=LENS, category="bad_exchange",
                                        details={"square": chess.square_name(move.to_square),
                                                 "recapture": reply.uci}))
    return candidates
