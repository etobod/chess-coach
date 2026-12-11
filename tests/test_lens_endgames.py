from chess_coach.lenses import endgames
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.lenses.run import choose
from chess_coach.settings import Settings

# Rook ending, White's king on e1.
ROOK_W = "4k3/8/8/8/8/8/8/R3K3 w - - 0 {n}"
ROOK_B = "4k3/8/8/8/8/8/8/R3K3 b - - 0 {n}"


def _ply(ply, uci="a1a2", quality=None, win_drop=0.0, phase="endgame", cp=0, mate=None, tablebase_after=None,
         fen=None):
    white = ply % 2 == 1
    number = (ply + 1) // 2
    return PlyFacts(
        ply=ply, color="white" if white else "black", san=uci, uci=uci,
        fen_before=fen or (ROOK_W if white else ROOK_B).format(n=number), clock_after=None, time_spent=None,
        tension=False, eval_before_cp=0, eval_before_mate=None,
        eval_after_cp=None if mate is not None else cp, eval_after_mate=mate, best_move_uci=None,
        win_before=60.0, win_after=60.0 - (win_drop or 0.0), win_drop=win_drop, quality=quality,
        player_color="white", phase=phase, tablebase_after=tablebase_after,
    )


def _black(ply, **kwargs):
    kwargs.setdefault("uci", "e8d8")
    return _ply(ply, **kwargs)


def _game(plies, result="draw"):
    return GameFacts(game_id=1, profile_id=1, color="white", result=result, player_rating=1500,
                     opponent_rating=1500, plies=plies)


def _found(facts, settings, category):
    return [c.ply for c in endgames.analyze(facts, settings) if c.category == category]


def test_passive_king():
    settings = Settings()

    def game(still_moves, last_uci="a1a2", last_phase="endgame"):
        plies = []
        # White's moves 31..: the first ones in the middlegame, then `still_moves` endgame
        # moves with the king on e1, then the mistake.
        for index in range(6):
            ply = 61 + 2 * index
            phase = "endgame" if index >= 6 - still_moves else "middlegame"
            plies.append(_ply(ply, phase=phase))
            plies.append(_black(ply + 1, phase=phase))
        plies.append(_ply(73, uci=last_uci, quality="mistake", win_drop=25.0, phase=last_phase))
        return _game(plies)

    assert _found(game(4), settings, "passive_king") == [73]
    assert _found(game(3), settings, "passive_king") == []
    assert _found(game(4, last_uci="e1e2"), settings, "passive_king") == []
    assert _found(game(6, last_phase="middlegame"), settings, "passive_king") == []

    settings.set("lenses.passive_king_moves", 3)
    assert _found(game(3), settings, "passive_king") == [73]


def _wasted(peak, drops=(5.0, 15.0, 3.0), qualities=(None, "inaccuracy", None), result="draw"):
    """White reaches `peak` (kwargs of the ply) at ply 61, then plays 63, 65, 67 with these drops."""
    plies = [_ply(61, **peak), _black(62, cp=peak.get("cp", 0))]
    for index, (drop, quality) in enumerate(zip(drops, qualities)):
        plies.append(_ply(63 + 2 * index, win_drop=drop, quality=quality, cp=100))
        plies.append(_black(64 + 2 * index, cp=100))
    return _game(plies, result)


def test_wasted_win():
    settings = Settings()
    reached = {"cp": 250}

    drawn = _wasted(reached)
    assert _found(drawn, settings, "wasted_win") == [65]
    rows = choose(drawn, endgames.analyze(drawn, settings), settings)
    assert [(row["ply"], row["category"], row["severity"]) for row in rows] == [(65, "wasted_win", "inaccuracy")]

    flat = _wasted(reached, drops=(0.0, 0.0, 0.0), qualities=(None, None, None))
    rows = choose(flat, endgames.analyze(flat, settings), settings)
    # No drop after the peak: the row is on the player's last move (ply 67, not 69: Black's).
    assert [(row["ply"], row["category"], row["severity"]) for row in rows] == [(67, "wasted_win", "game")]

    assert _found(_wasted(reached, result="win"), settings, "wasted_win") == []
    assert _found(_wasted({"cp": 150}), settings, "wasted_win") == []
    # A tablebase win (stored as mate 1 for the winner) and an engine mate for the player count.
    assert _found(_wasted({"mate": 1, "tablebase_after": "win"}), settings, "wasted_win") == [65]
    assert _found(_wasted({"mate": 3}), settings, "wasted_win") == [65]
    # A middlegame advantage is not an endgame one.
    middle = _wasted(reached)
    middle.plies[0].phase = "middlegame"
    middle.plies[1].phase = "middlegame"
    assert _found(middle, settings, "wasted_win") == []

    # Lost by mate in the endgame: mate 0 after Black's move is against the player.
    mated = _game([_ply(61, cp=0), _black(62, cp=0), _ply(63, cp=0), _black(64, mate=0)], result="loss")
    assert _found(mated, settings, "wasted_win") == []
