"""Plan 029 M1: the key moments of a game, picked from the player's own moves."""

from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.lenses.key_moments import key_moments
from chess_coach.settings import Settings

FEN = "4k3/8/8/8/8/8/8/4K3 w - - 0 1"


def _ply(ply, phase="middlegame", win_drop=None, quality=None):
    color = "white" if ply % 2 == 1 else "black"
    return PlyFacts(
        ply=ply, color=color, san="Ke2", uci="e1e2", fen_before=FEN, clock_after=None, time_spent=None,
        tension=None, eval_before_cp=None, eval_before_mate=None, eval_after_cp=None, eval_after_mate=None,
        best_move_uci=None, win_before=None if win_drop is None else 60.0,
        win_after=None if win_drop is None else 60.0 - win_drop, win_drop=win_drop, quality=quality,
        player_color="white", phase=phase,
    )


def _game(plies):
    return GameFacts(game_id=1, profile_id=1, color="white", result="loss", player_rating=1500,
                     opponent_rating=1500, plies=plies)


def _settings(**values):
    settings = Settings()
    for key, value in values.items():
        settings.set(f"notes.{key}", value)
    return settings


def _phases(count, middlegame_from, endgame_from, drops=None, qualities=None):
    """Plies 1..count; phase by ply; drops and qualities by ply."""
    drops, qualities = drops or {}, qualities or {}
    plies = []
    for ply in range(1, count + 1):
        phase = "opening" if ply < middlegame_from else "middlegame" if ply < endgame_from else "endgame"
        plies.append(_ply(ply, phase, drops.get(ply, 0.0), qualities.get(ply)))
    return plies


def test_swings_first():
    drops = {3: 12.0, 5: 40.0, 7: 25.0, 9: 15.0, 11: 9.9}
    qualities = {3: "inaccuracy", 5: "blunder", 7: "mistake", 9: "inaccuracy"}
    game = _game(_phases(12, 100, 100, drops, qualities))

    moments = key_moments(game, _settings(key_moments=3, min_swing_pct=10))

    assert moments == [
        {"ply": 5, "kind": "blunder", "win_drop": 40.0},
        {"ply": 7, "kind": "mistake", "win_drop": 25.0},
        {"ply": 9, "kind": "inaccuracy", "win_drop": 15.0},
    ]

    # A swing without a quality is a `swing`; the threshold comes from the settings.
    game = _game(_phases(12, 100, 100, {5: 30.0, 7: 12.0}, {}))
    assert key_moments(game, _settings(key_moments=3, min_swing_pct=20)) == [
        {"ply": 5, "kind": "swing", "win_drop": 30.0},
    ]


def test_transitions_fill():
    # Middlegame from ply 6 (player's first: 7), endgame from ply 14 (player's first: 15).
    game = _game(_phases(20, 6, 14, {9: 30.0}, {9: "blunder"}))

    assert key_moments(game, _settings(key_moments=3)) == [
        {"ply": 7, "kind": "middlegame", "win_drop": 0.0},
        {"ply": 9, "kind": "blunder", "win_drop": 30.0},
        {"ply": 15, "kind": "endgame", "win_drop": 0.0},
    ]
    # Only one slot left after the swing: the middlegame move takes it.
    assert key_moments(game, _settings(key_moments=2)) == [
        {"ply": 7, "kind": "middlegame", "win_drop": 0.0},
        {"ply": 9, "kind": "blunder", "win_drop": 30.0},
    ]

    # The first middlegame move is itself the swing: it is not counted twice, the endgame move fills.
    game = _game(_phases(20, 6, 14, {7: 30.0}, {7: "blunder"}))
    assert key_moments(game, _settings(key_moments=3)) == [
        {"ply": 7, "kind": "blunder", "win_drop": 30.0},
        {"ply": 15, "kind": "endgame", "win_drop": 0.0},
    ]


def test_edges():
    # Opponent (black, even plies) drops never count, even the largest.
    drops = {2: 90.0, 4: 80.0, 5: 20.0, 7: 20.0, 9: 20.0, 11: 20.0}
    game = _game(_phases(12, 100, 100, drops, {}))

    assert key_moments(game, _settings(key_moments=2)) == [
        {"ply": 5, "kind": "swing", "win_drop": 20.0},
        {"ply": 7, "kind": "swing", "win_drop": 20.0},
    ]
    assert key_moments(game, _settings(key_moments=0)) == []
    assert key_moments(_game(_phases(20, 6, 14, {9: 30.0}, {})), _settings(key_moments=0)) == []


def test_no_evaluations():
    plies = _phases(20, 6, 14)
    for ply in plies:
        ply.win_drop = None
        ply.win_before = ply.win_after = None

    assert key_moments(_game(plies), _settings(key_moments=3)) == [
        {"ply": 7, "kind": "middlegame", "win_drop": None},
        {"ply": 15, "kind": "endgame", "win_drop": None},
    ]
