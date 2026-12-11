from chess_coach.lenses import plans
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
