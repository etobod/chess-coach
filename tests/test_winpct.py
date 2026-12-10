import math

import pytest

from chess_coach import winpct
from chess_coach.settings import Settings

# Mover's win% before the move, well above `lost_position_win_pct` (10), so
# only the drop decides the quality.
CLEAR_WIN_BEFORE = 60.0


def test_quality_thresholds_from_settings(data_dir):
    settings = Settings.load()

    assert winpct.quality(9.9, CLEAR_WIN_BEFORE, settings) is None
    assert winpct.quality(10, CLEAR_WIN_BEFORE, settings) == "inaccuracy"
    assert winpct.quality(20, CLEAR_WIN_BEFORE, settings) == "mistake"
    assert winpct.quality(30, CLEAR_WIN_BEFORE, settings) == "blunder"

    settings.set("thresholds.blunder_pp", 35)

    assert winpct.quality(30, CLEAR_WIN_BEFORE, settings) == "mistake"


def test_lost_position_skipped(data_dir):
    settings = Settings.load()

    assert winpct.quality(40, 8, settings) is None




def _lichess(cp):
    # D-03, written out from the decision record in loc/PRD.md.
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def test_cp_values():
    assert winpct.win_pct(cp=0) == pytest.approx(50.0)
    assert winpct.win_pct(cp=100) == pytest.approx(59.1, abs=0.1)
    assert winpct.win_pct(cp=-100) == pytest.approx(40.9, abs=0.1)
    assert winpct.win_pct(cp=5000) == winpct.win_pct(cp=1000)
    assert winpct.win_pct(cp=-5000) == winpct.win_pct(cp=-1000)
    assert winpct.win_pct(cp=1000) == pytest.approx(_lichess(1000))


def test_mate_values():
    assert winpct.win_pct(mate=3) == pytest.approx(_lichess(1800), abs=0.01)
    assert winpct.win_pct(mate=3) == pytest.approx(99.87, abs=0.01)
    assert winpct.win_pct(mate=3) > winpct.win_pct(cp=1000)
    assert winpct.win_pct(mate=3) > winpct.win_pct(mate=12)
    assert winpct.win_pct(mate=12) == winpct.win_pct(mate=10)
    assert winpct.win_pct(mate=-3) == pytest.approx(100 - winpct.win_pct(mate=3))
    assert winpct.win_pct(mate=0, mated="black") > 99.9
    assert winpct.win_pct(mate=0, mated="white") < 0.1


def test_black_point_of_view():
    before = winpct.win_pct(cp=-200)
    after = winpct.win_pct(cp=100)
    assert before == pytest.approx(_lichess(-200))
    assert after == pytest.approx(_lichess(100))
    drop = winpct.mover_drop(before, after, "black")
    # Black's win% goes from 100 - before to 100 - after.
    assert drop == pytest.approx((100 - before) - (100 - after))
    assert drop == pytest.approx(_lichess(100) - _lichess(-200))
    assert drop > 0
    assert winpct.mover_drop(before, after, "white") == 0
