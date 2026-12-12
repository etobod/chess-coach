import chess
import pytest

from chess_coach import db
from chess_coach.lenses import endgame_stats, endgames
from chess_coach.lenses.facts import GameFacts, PlyFacts
from chess_coach.settings import Settings

# Rook ending, K+R v K+R. White to move: a1a8 gives check, a1a3 is quiet.
ROOK_W = "4k2r/8/8/8/8/8/8/R3K3 w - - 0 31"
ROOK_B = "4k2r/8/8/8/8/8/8/R3K3 b - - 0 31"
# White to move: a1a2 captures the rook on a2.
CAPTURE_W = "4k3/8/8/8/8/8/r7/R3K3 w - - 0 35"
# Pawn ending, K+P v K+P.
PAWN_W = "4k3/4p3/8/8/8/8/4P3/4K3 w - - 0 31"
PAWN_B = "4k3/4p3/8/8/8/8/4P3/4K3 b - - 0 31"
START_W = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


def _ply(ply, *, cp=0, mate=None, drop=0.0, phase="endgame", fen=None, uci=None, best=None, tablebase=None,
         white_fen=ROOK_W, black_fen=ROOK_B):
    white = ply % 2 == 1
    return PlyFacts(
        ply=ply, color="white" if white else "black", san="x",
        uci=uci or ("e1d1" if white else "e8d8"),
        fen_before=fen or (white_fen if white else black_fen), clock_after=None, time_spent=None, tension=False,
        eval_before_cp=0, eval_before_mate=None, eval_after_cp=None if mate is not None else cp,
        eval_after_mate=mate, best_move_uci=best, win_before=80.0, win_after=80.0 - (drop or 0.0), win_drop=drop,
        quality=None, player_color="white", phase=phase, tablebase_after=tablebase,
    )


def _game(game_id, result, peak_cp, drops=(5.0, 12.0, 3.0), *, played_at=None, best="a1a8", middle_drops=(),
          peak=None, white_fen=ROOK_W, black_fen=ROOK_B, flagged_fen=None):
    """White's game: middlegame moves with `middle_drops`, then the endgame peak at ply 61 (`peak_cp` or the
    kwargs `peak`), then White's endgame moves 63, 65, ... with `drops`, each with the better move `best`."""
    plies = []
    for index, drop in enumerate(middle_drops):
        ply = 41 + 2 * index
        plies.append(_ply(ply, drop=drop, phase="middlegame", fen=START_W, uci="g1f3"))
    plies.append(_ply(61, white_fen=white_fen, black_fen=black_fen, **(peak or {"cp": peak_cp})))
    plies.append(_ply(62, cp=peak_cp, white_fen=white_fen, black_fen=black_fen))
    for index, drop in enumerate(drops):
        ply = 63 + 2 * index
        plies.append(_ply(ply, cp=100, drop=drop, best=best, fen=flagged_fen or white_fen))
        plies.append(_ply(ply + 1, cp=100, white_fen=white_fen, black_fen=black_fen))
    return GameFacts(game_id=game_id, profile_id=1, color="white", result=result, player_rating=1500,
                     opponent_rating=1500, played_at=played_at or f"2026-11-{game_id:02d}T12:00:00Z", plies=plies)


def _stat(stat):
    return (pytest.approx(stat.value), stat.base)


def test_endgame_type():
    def kind(fen):
        return endgame_stats.endgame_type(chess.Board(fen))

    assert kind("4k3/4p3/8/8/8/8/4P3/4K3 w - - 0 1") == "pawn"
    assert kind("4k3/8/8/2n5/8/8/8/2B1K3 w - - 0 1") == "minor"
    assert kind("r3k3/8/8/8/8/8/8/R3K3 w - - 0 1") == "rook"
    assert kind("r3k3/8/8/8/8/8/8/R1B1K3 w - - 0 1") == "rook_minor"
    assert kind("r3k3/8/8/8/8/8/8/3QK3 w - - 0 1") == "queen"
    assert endgame_stats.TYPES == ("pawn", "minor", "rook", "rook_minor", "queen")


def _four_games():
    won = _game(1, "win", 250)
    drawn = _game(2, "draw", 250)
    lost = _game(3, "loss", 300)
    never = _game(4, "loss", 50)
    # Newest first, as page_games gives them.
    return [never, lost, drawn, won]


def test_summary_conversion_and_thrown():
    summary = endgame_stats.summary(_four_games(), Settings())

    assert _stat(summary["conversion"]) == (pytest.approx(100 / 3), 3)
    assert [(row.type, row.share.value, row.share.base) for row in summary["by_type"]] == [
        ("rook", pytest.approx(100 / 3), 3)]
    assert [(entry.game_id, entry.result) for entry in summary["thrown"]] == [(3, "loss"), (2, "draw")]
    assert (summary["thrown_losses"], summary["thrown_draws"]) == (1, 1)
    assert summary["thrown_points"] == pytest.approx(30.0)
    assert [entry.rating_points for entry in summary["thrown"]] == [pytest.approx(20.0), pytest.approx(10.0)]
    lost = summary["thrown"][0]
    assert (lost.type, lost.peak_ply, lost.peak_move, lost.peak) == ("rook", 61, 31, pytest.approx(3.0))
    assert (lost.ply, lost.move, lost.best_move) == (65, "33. x", "Ra8+")
    assert lost.played_at == "2026-11-03T12:00:00Z"
    assert summary["reached"] == 4


def test_type_board_and_boundary_points():
    settings = Settings()
    # The peak ply is a rook capture: K+R+R v K+R+R before it.
    before = "r2rk3/8/8/8/8/8/8/R2RK3 w - - 0 31"
    trade = _game(1, "draw", 200, peak={"cp": 200, "fen": before, "uci": "d1d8"})
    summary = endgame_stats.summary([trade], settings)
    assert [row.type for row in summary["by_type"]] == ["rook"]
    assert summary["thrown"][0].type == "rook"
    # The type is the board before the peak ply: K+R v K+R+N, White's rook takes the knight.
    minor_before = "4k3/8/8/8/8/8/n7/R3K3 w - - 0 31"
    takes = _game(2, "draw", 250, peak={"cp": 250, "fen": minor_before, "uci": "a1a2"})
    assert endgame_stats.summary([takes], settings)["thrown"][0].type == "rook_minor"

    # Peak at exactly thresholds.wasted_win_eval (+2.0): a winning endgame; the draw gives cost_k * 0.5.
    assert summary["thrown"][0].rating_points == pytest.approx(10.0)
    assert summary["thrown_points"] == pytest.approx(10.0)
    assert summary["thrown"][0].peak == pytest.approx(2.0)


def test_thrown_matches_lens_and_forcing():
    settings = Settings()
    check = _game(1, "draw", 250, best="a1a8")
    quiet = _game(2, "loss", 250, best="a1a3")
    capture = _game(3, "draw", 250, best="a1a2", flagged_fen=CAPTURE_W)
    # No positive drop after the peak: the lens flags the player's last move.
    flat = _game(4, "draw", 250, drops=(0.0, 0.0))
    tablebase = _game(5, "loss", 0, peak={"mate": 1, "tablebase": "win"})
    games = [tablebase, flat, capture, quiet, check]

    summary = endgame_stats.summary(games, settings)
    by_game = {entry.game_id: entry for entry in summary["thrown"]}
    assert set(by_game) == {1, 2, 3, 4, 5}
    for game in games:
        wasted = [c for c in endgames.analyze(game, settings) if c.category == "wasted_win"]
        assert len(wasted) == 1
        entry = by_game[game.game_id]
        assert (entry.ply, entry.peak_ply) == (wasted[0].ply, wasted[0].details["peak_ply"])
    assert by_game[4].ply == 65
    assert by_game[1].forcing is True
    assert by_game[3].forcing is True
    assert by_game[2].forcing is False
    assert by_game[5].peak == "tablebase"
    mate = endgame_stats.summary([_game(6, "draw", 0, peak={"mate": 3})], settings)
    assert mate["thrown"][0].peak == "mate"


def test_drops_and_ratio():
    settings = Settings()
    # Endgame drops of White: 0 (the peak move), 5, 12, 3 and 0, 4, 8; middlegame drops: 2, 6 and 4.
    # Black's drops are not the player's.
    first = _game(1, "draw", 250, drops=(5.0, 12.0, 3.0), middle_drops=(2.0, 6.0))
    second = _game(2, "win", 50, drops=(4.0, 8.0), middle_drops=(4.0,))
    for ply in first.plies:
        if not ply.is_player:
            ply.win_drop = 40.0
    summary = endgame_stats.summary([second, first], settings)
    assert _stat(summary["endgame_drop"]) == (pytest.approx(32.0 / 7), 7)
    assert _stat(summary["middlegame_drop"]) == (pytest.approx(4.0), 3)
    assert summary["ratio"] == pytest.approx(8.0 / 7)

    no_middle = endgame_stats.summary([_game(3, "draw", 250)], settings)
    assert no_middle["middlegame_drop"].base == 0
    assert no_middle["ratio"] is None
    zero_middle = endgame_stats.summary([_game(4, "draw", 250, middle_drops=(0.0,))], settings)
    assert zero_middle["ratio"] is None


def _pawn_game(game_id, result):
    return _game(game_id, result, 250, white_fen=PAWN_W, black_fen=PAWN_B, best="e2e4")


def test_insight():
    settings = Settings()
    games = [_game(1, "draw", 250), _game(2, "loss", 250), _pawn_game(3, "draw"), _game(4, "win", 250)]
    assert endgame_stats.summary(games, settings)["insight"] == ("rook", 2, 3)

    tie = [_game(1, "draw", 250), _pawn_game(2, "loss")]
    assert endgame_stats.summary(tie, settings)["insight"] is None
    assert endgame_stats.summary([_game(1, "win", 250)], settings)["insight"] is None
    assert endgame_stats.summary([], settings)["insight"] is None


def test_settings_change_numbers():
    settings = Settings()
    games = _four_games()
    settings.set("thresholds.wasted_win_eval", 2.8)
    summary = endgame_stats.summary(games, settings)
    # Only the lost game peaked at +3.0.
    assert _stat(summary["conversion"]) == (pytest.approx(0.0), 1)
    assert [entry.game_id for entry in summary["thrown"]] == [3]

    settings = Settings()
    settings.set("lenses.cost_k", 40)
    assert endgame_stats.summary(games, settings)["thrown_points"] == pytest.approx(60.0)


@pytest.fixture
def conn(data_dir):
    connection = db.connect()
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (1, 'lichess', 'alice')")
    connection.execute("INSERT INTO profiles (id, source, username) VALUES (2, 'lichess', 'bob')")
    connection.commit()
    yield connection
    connection.close()


def _stored(conn, source_id, played_at, time_class, analysed=True, profile_id=1):
    game_id = conn.execute(
        "INSERT INTO games (profile_id, source_game_id, played_at, color, result, time_class, pgn, analyzed_at,"
        " analysis_engine_key) VALUES (?, ?, ?, 'white', 'draw', ?, '', ?, ?)",
        (profile_id, source_id, played_at, time_class, "2026-12-05T00:00:00Z" if analysed else None,
         "e" if analysed else None),
    ).lastrowid
    conn.execute(
        "INSERT INTO moves (game_id, ply, color, san, uci, fen_before, win_before, win_after, win_drop)"
        " VALUES (?, 1, 'white', 'e4', 'e2e4', ?, 50, 48, 2)", (game_id, START_W))
    conn.commit()
    return game_id


def test_page_games_window(conn):
    _stored(conn, "r-old", "2026-10-20T12:00:00Z", "rapid")
    edge = _stored(conn, "r-edge", "2026-11-01T00:00:00Z", "rapid")
    newest = _stored(conn, "r-new", "2026-12-01T12:00:00Z", "rapid")
    blitz = _stored(conn, "b-new", "2026-12-02T12:00:00Z", "blitz")
    _stored(conn, "r-raw", "2026-11-20T12:00:00Z", "rapid", analysed=False)
    _stored(conn, "x-new", "2026-12-03T12:00:00Z", "rapid", profile_id=2)
    settings = Settings()

    games = endgame_stats.page_games(conn, 1, settings, "2026-11-01", "rapid")
    assert [game.game_id for game in games] == [newest, edge]
    assert [len(game.plies) for game in games] == [1, 1]
    assert games[0].plies[0].win_drop == pytest.approx(2.0)

    every_class = endgame_stats.page_games(conn, 1, settings, "2026-11-01", None)
    assert [game.game_id for game in every_class] == [blitz, newest, edge]


@pytest.mark.parametrize("result", [None, "aborted"])
def test_unknown_result_skipped(result):
    # A game with no known result is neither converted nor thrown, and the counts add up without it.
    settings = Settings()
    lost = _game(1, "loss", 300)
    unknown = _game(2, result, 300)
    summary = endgame_stats.summary([unknown, lost], settings)
    alone = endgame_stats.summary([lost], settings)
    assert [entry.game_id for entry in summary["thrown"]] == [1]
    assert _stat(summary["conversion"]) == _stat(alone["conversion"])
    assert (summary["thrown_losses"], summary["thrown_draws"]) == (1, 0)
    assert summary["thrown_points"] == pytest.approx(alone["thrown_points"])
