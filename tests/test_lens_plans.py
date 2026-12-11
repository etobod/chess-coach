from chess_coach.lenses import dictionary, plans, run
from chess_coach.lenses.base import Candidate
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

# White's knight takes the d5 knight; the e6 pawn can take back.
TRADE = "4k3/8/4p3/3n4/8/2N5/8/4K3 w - - 0 30"
AFTER_TRADE = "4k3/8/4p3/3N4/8/8/8/4K3 b - - 0 30"


def _ply(ply, color, fen, uci, quality=None, win_drop=None):
    return PlyFacts(
        ply=ply, color=color, san=uci, uci=uci, fen_before=fen, clock_after=None, time_spent=None,
        tension=True, eval_before_cp=0, eval_before_mate=None, eval_after_cp=0, eval_after_mate=None,
        best_move_uci=None, win_before=60.0, win_after=None if win_drop is None else 60.0 - win_drop,
        win_drop=win_drop, quality=quality, player_color="white", phase="middlegame",
    )


def _game(*plies):
    return GameFacts(game_id=1, profile_id=1, color="white", result="loss", player_rating=1500,
                     opponent_rating=1500, plies=list(plies))


def test_bad_exchange():
    settings = Settings()
    capture = _ply(59, "white", TRADE, "c3d5", quality="mistake", win_drop=25.0)

    recaptured = _game(capture, _ply(60, "black", AFTER_TRADE, "e6d5"))
    assert [(c.ply, c.lens, c.category) for c in plans.analyze(recaptured, settings)] == [
        (59, "plans", "bad_exchange")]

    not_recaptured = _game(capture, _ply(60, "black", AFTER_TRADE, "e8e7"))
    assert plans.analyze(not_recaptured, settings) == []


def test_plan_categories_ai_only():
    """Plan 029 M5: the two plan categories exist for the note review only; the lens run never writes them."""
    plan_categories = ("aimless_plan", "ignoring_opponent_plan")
    assert [dictionary.CATEGORIES.get(key) for key in plan_categories] == ["plans", "plans"]

    settings = Settings()
    capture = _ply(59, "white", TRADE, "c3d5", quality="mistake", win_drop=25.0)
    game = _game(capture, _ply(60, "black", AFTER_TRADE, "e6d5"))
    found = [candidate for lens in run.default_lenses() for candidate in lens(game, settings)]
    assert all(candidate.category not in plan_categories for candidate in found), found
    # Even a candidate naming one is never chosen into the mistakes rows.
    forged = [Candidate(ply=59, lens="plans", category=key) for key in plan_categories]
    rows = run.choose(game, found + forged, settings)
    assert [row["category"] for row in rows] == ["bad_exchange"]
