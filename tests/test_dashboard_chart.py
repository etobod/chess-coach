"""Trend chart, sparklines and trend summary geometry (plan 036 M6, K1-K3)."""

from datetime import date

import pytest

from chess_coach.web import dashboard_view

# API assumptions kept in one place (plan 036 M6 fixes only "a pure helper in
# `dashboard_view.py`" turning the M3 buckets into SVG geometry; the names below
# are this file's assumptions and must be confirmed or adapted):
# - `dashboard_view.trend_chart(buckets)` takes the M3 buckets, oldest first,
#   and returns the chart geometry with `bars`: one entry per bucket, in the
#   same order. Each bar has `height` (viewBox units; 0 or None for a week
#   without games) and `segments`, each with `lens` (one of the four lens
#   series) and `height`. A week without games has no segment of positive
#   height.
# - `dashboard_view.sparkline(values)` takes one value per bucket (None for a
#   gap) and returns the list of polyline segments, left to right; a segment is
#   a list of (x, y) points, a "x,y x,y" points string, or an object with
#   `points` holding either. All values None gives an empty list.
# - `dashboard_view.trend_summary(buckets)` returns None when no bucket has
#   games; otherwise an object with `lens`: the top lens of the last week that
#   has games, or None when that week's four lens values are all 0 (the
#   "no errors" sentence).
# Buckets follow M3: `start`, `games`, `lenses` (tactics, opening, plans,
# endgames -> mistakes plus blunders per game, None for an empty week) and
# `total` (None for an empty week). They are built here readable both as
# mappings and through attributes.

LENSES = ("tactics", "opening", "plans", "endgames")


class _Bucket(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error


def _bucket(start, games, lenses=None, other=0.0):
    if not games:
        return _Bucket(start=start, games=0, lenses={lens: None for lens in LENSES}, total=None)
    return _Bucket(start=start, games=games, lenses=dict(lenses), total=sum(lenses.values()) + other)


def _field(obj, name):
    return obj[name] if isinstance(obj, dict) else getattr(obj, name)


def _segments(bar):
    return [segment for segment in _field(bar, "segments") if (_field(segment, "height") or 0) > 0]


def _points(segment):
    if not isinstance(segment, (str, list, tuple)):
        segment = _field(segment, "points")
    if isinstance(segment, str):
        return [tuple(float(part) for part in pair.split(",")) for pair in segment.split()]
    return [(float(x), float(y)) for x, y in segment]


# -------------------------------------------------------------------- tests


def test_trend_bars():
    buckets = [
        _bucket(date(2026, 11, 23), 2, {"tactics": 0.5, "opening": 0.0, "plans": 0.5, "endgames": 0.0}),
        _bucket(date(2026, 11, 30), 0),
        _bucket(date(2026, 12, 7), 3, {"tactics": 1.0, "opening": 0.5, "plans": 0.0, "endgames": 0.5}),
    ]

    bars = list(_field(dashboard_view.trend_chart(buckets), "bars"))

    assert len(bars) == 3, bars
    first, empty, last = bars
    # The empty week draws no bar.
    assert not _field(empty, "height"), empty
    assert _segments(empty) == [], empty
    # Heights scale to the highest week (total 2.0): the 1.0 week is half as tall.
    top = _field(last, "height")
    assert top > 0, last
    assert _field(first, "height") == pytest.approx(top * 0.5), (first, last)
    # Each segment is its lens value scaled like the bar, and the segments add up to the bar.
    for bar, bucket in ((first, buckets[0]), (last, buckets[2])):
        heights = {_field(segment, "lens"): _field(segment, "height") for segment in _segments(bar)}
        expected = {lens: top * value / 2.0 for lens, value in bucket["lenses"].items() if value > 0}
        assert heights == pytest.approx(expected), (heights, expected)
        assert sum(heights.values()) == pytest.approx(_field(bar, "height")), bar


def test_sparkline_gaps():
    segments = list(dashboard_view.sparkline([1, None, 3]))

    assert len(segments) == 2, segments
    left, right = (_points(segment) for segment in segments)
    assert len(left) == 1 and len(right) == 1, (left, right)
    assert left[0][0] < right[0][0], (left, right)

    assert list(dashboard_view.sparkline([None, None, None])) == []


def test_summary_last_week():
    # The last bucket is empty: the summary names the top lens of the one before (plans), not
    # the top lens of an older week (tactics).
    buckets = [
        _bucket(date(2026, 11, 23), 2, {"tactics": 1.5, "opening": 0.0, "plans": 0.5, "endgames": 0.0}),
        _bucket(date(2026, 11, 30), 2, {"tactics": 0.5, "opening": 0.0, "plans": 1.0, "endgames": 0.5}),
        _bucket(date(2026, 12, 7), 0),
    ]
    summary = dashboard_view.trend_summary(buckets)
    assert summary is not None
    assert _field(summary, "lens") == "plans", summary

    # All buckets empty: no summary.
    assert dashboard_view.trend_summary([_bucket(date(2026, 11, 30), 0), _bucket(date(2026, 12, 7), 0)]) is None

    # A last week with games whose four lens values are all 0 (its errors are all `other`):
    # the "no errors" sentence.
    zero = [
        _bucket(date(2026, 11, 30), 1, {"tactics": 1.0, "opening": 0.0, "plans": 0.0, "endgames": 0.0}),
        _bucket(date(2026, 12, 7), 2, {"tactics": 0.0, "opening": 0.0, "plans": 0.0, "endgames": 0.0},
                other=0.5),
    ]
    summary = dashboard_view.trend_summary(zero)
    assert summary is not None
    assert _field(summary, "lens") is None, summary

    # Tactics and plans tied: tactics wins, whatever the order of the lens mapping.
    tied = [_bucket(date(2026, 12, 7), 2, {"plans": 0.5, "endgames": 0.0, "opening": 0.0, "tactics": 0.5})]
    summary = dashboard_view.trend_summary(tied)
    assert summary is not None
    assert _field(summary, "lens") == "tactics", summary
