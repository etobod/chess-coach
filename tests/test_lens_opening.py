from chess_coach.lenses import opening
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

START_W = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
START_B = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"


def _ply(ply, cp=0, mate=None, win_drop=0.0):
    white = ply % 2 == 1
    return PlyFacts(
        ply=ply, color="white" if white else "black", san="x", uci="g1f3" if white else "g8f6",
        fen_before=START_W if white else START_B, clock_after=None, time_spent=None, tension=False,
        eval_before_cp=0, eval_before_mate=None, eval_after_cp=None if mate is not None else cp,
        eval_after_mate=mate, best_move_uci=None, win_before=50.0, win_after=50.0 - win_drop,
        win_drop=win_drop, quality=None, player_color="white",
        phase="opening" if (ply + 1) // 2 <= 12 else "middlegame",
    )


def _game(evals, drops, plies=30):
    """White's game of `plies` plies; `evals` maps a ply to its White-view cp (or ("mate", n))."""
    out = []
    for ply in range(1, plies + 1):
        value = evals.get(ply, 0)
        kwargs = {"mate": value[1]} if isinstance(value, tuple) else {"cp": value}
        out.append(_ply(ply, win_drop=drops.get(ply, 0.0), **kwargs))
    return GameFacts(game_id=1, profile_id=1, color="white", result="loss", player_rating=1500,
                     opponent_rating=1500, plies=out)


def _found(facts, settings):
    return [(c.ply, c.category) for c in opening.analyze(facts, settings)]


def test_bad_opening():
    settings = Settings()
    drops = {5: 4.0, 9: 12.0, 15: 6.0, 21: 20.0, 27: 30.0}

    # Ply 24 ends move 12: -1.2 for White. The largest drop of White's opening moves is ply 21's
    # (ply 27, in the middlegame, is larger but not in the opening).
    assert _found(_game({24: -120}, drops), settings) == [(21, "bad_opening")]
    assert _found(_game({24: -50}, drops), settings) == []
    assert _found(_game({24: ("mate", -3)}, drops), settings) == [(21, "bad_opening")]
    # Shorter than the opening: nothing to judge.
    assert _found(_game({}, drops, plies=20), settings) == []

    # The opening ends at move 10 (ply 20): the check moves there, and so do the opening moves.
    settings.set("thresholds.opening_move_number", 10)
    assert _found(_game({20: -120}, drops), settings) == [(9, "bad_opening")]
    assert _found(_game({24: -120}, drops), settings) == []
