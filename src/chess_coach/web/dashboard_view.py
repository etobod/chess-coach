"""The dashboard page: weakness cards, key-number tiles and recent games over a window and a time class."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from chess_coach import games
from chess_coach.lenses import clock_results, dashboard
from chess_coach.settings import TIME_CLASSES, Settings

Translate = Callable[..., str]
MINUS = "−"
DASH = "—"
ALL = "all"
# The toggle's first classes, as the mockup shows them; other enabled classes follow in TIME_CLASSES order.
FIRST_CLASSES = ("rapid", "blitz", "bullet")
# The page a weakness card links to, by its lens; the mistakes explorer opens filtered to the card.
LENS_PAGES = {"tactics": "/mistakes", "plans": "/mistakes", "other": "/mistakes",
              "endgames": "/endgames", "opening": "/openings"}
EXPLORER = "/mistakes"
# The colour token of a lens on the card's edge; `other` has none and stays neutral.
LENS_TOKENS = {"tactics": "tactics", "opening": "openings", "plans": "plans", "endgames": "endgames"}
# Which way a key number's change is good: +1 higher, -1 lower, 0 neither (shown muted).
DIRECTIONS = {"errors_per_game": -1, "seconds_per_move": 1, "luck": 0, "awareness": 1}
TILES = tuple(DIRECTIONS)


def toggle_classes(settings: Settings) -> list[str]:
    """Rapid, Blitz, Bullet, then the other enabled classes, then All."""
    enabled = set(settings.get("import.time_classes"))
    others = [value for value in TIME_CLASSES if value not in FIRST_CLASSES and value in enabled]
    return [*FIRST_CLASSES, *others, ALL]


def default_class(settings: Settings) -> str:
    """The first enabled class in toggle order, or All when none is."""
    enabled = set(settings.get("import.time_classes"))
    order = [*FIRST_CLASSES, *(value for value in TIME_CLASSES if value not in FIRST_CLASSES)]
    return next((value for value in order if value in enabled), ALL)


def read_class(query: Mapping[str, str], settings: Settings) -> str:
    """`?time_class=`: All, a known class, or else the default class."""
    value = query.get("time_class")
    return value if value == ALL or value in TIME_CLASSES else default_class(settings)


def class_label(value: str, t: Translate) -> str:
    return t("dashboard.class.all") if value == ALL else t(f"choice.import.time_classes.{value}")


def _number(value: float) -> str:
    """One decimal below 10, none above; a real minus."""
    text = f"{abs(value):.1f}" if abs(value) < 10 else f"{abs(value):.0f}"
    return f"{MINUS}{text}" if value < 0 and text.strip("0.") else text


def _signed(value: float) -> str:
    text = _number(value)
    return text if text.startswith(MINUS) or not text.strip("0.") else f"+{text}"


def _meaning(name: str, delta: float) -> str:
    direction = DIRECTIONS[name]
    if direction == 0 or not _number(delta).strip(MINUS + "0."):
        return "muted"
    return "good" if delta * direction > 0 else "bad"


def _value(name: str, value: float | None, t: Translate) -> str:
    if value is None:
        return DASH
    if name == "seconds_per_move":
        return t("dashboard.unit.seconds", value=_number(value))
    if name in ("luck", "awareness"):
        return t("dashboard.unit.percent", value=f"{value:.0f}")
    return _number(value)


def _tiles(numbers: dashboard.KeyNumbers, t: Translate) -> list[dict[str, Any]]:
    tiles = []
    for name in TILES:
        number: dashboard.KeyNumber = getattr(numbers, name)
        delta = None
        if number.delta is not None:
            delta = {"text": _signed(number.delta), "meaning": _meaning(name, number.delta)}
        tiles.append({
            "name": name,
            "label": t(f"dashboard.tile.{name}"),
            "help": t(f"dashboard.help.{name}"),
            "value": _value(name, number.value, t),
            "delta": delta,
            "note": t(f"dashboard.base.{name}", count=number.base),
        })
    return tiles


def _card_href(lens: str, category: str, chosen: str) -> str:
    """The explorer filtered to the card's class, lens and category; the endgames and openings pages as they are."""
    target = LENS_PAGES.get(lens, EXPLORER)
    if target != EXPLORER:
        return target
    return f"{EXPLORER}?{urlencode({'time_class': chosen, 'lens': lens, 'category': category})}"


def _cards(weakness: dashboard.Weakness, t: Translate, chosen: str) -> list[dict[str, Any]]:
    return [{
        "rank": rank,
        "category": entry.category,
        "lens": entry.lens,
        "token": LENS_TOKENS.get(entry.lens),
        "rating_points": _number(-entry.rating_points),
        "win_pct": t("dashboard.unit.percent", value=_number(entry.win_pct_lost_per_game)),
        "games": entry.games,
        "text": t("dashboard.card.text", mistakes=entry.mistakes, decided=entry.decided_games),
        "href": _card_href(entry.lens, entry.category, chosen),
    } for rank, entry in enumerate(weakness.entries, start=1)]


def _agreement(found: Any, t: Translate) -> str | None:
    if not found.judged:
        return None
    share = t("dashboard.unit.percent", value=f"{100 * found.agreeing / found.judged:.0f}")
    return t("report.plan_agreement", agreeing=found.agreeing, judged=found.judged, share=share)


# The clock figures in display order; `time_deviation` is in seconds, the others in %.
CLOCK_FIGURES = ("pressure_rate", "calm_rate", "fast_blunder_rate", "slow_blunder_rate", "time_deviation")
TILT_GROUPS = ("after_loss", "other")
# The colour token of a loss cause's bar: a lens's token; `other`, `timeout` and `outplayed` stay neutral.
CAUSE_TOKENS = LENS_TOKENS


def _decimal(value: float | None, unit: str, t: Translate) -> str:
    """One decimal with its unit (`%` or ` s`, as the CLI report writes them), or a dash for None."""
    if value is None:
        return DASH
    key = "dashboard.unit.seconds" if unit == "s" else "dashboard.unit.percent"
    return t(key, value=f"{value:.1f}")


def _plural(key: str, count: int, t: Translate) -> str:
    """`key` with its `.one`, `.few` or `.many` form for `count`, the rule of the templates' `plural` macro."""
    tens, hundreds = count % 10, count % 100
    form = "one" if count == 1 else ("few" if 2 <= tens <= 4 and not 12 <= hundreds <= 14 else "many")
    return t(f"{key}.{form}", count=count)


def _clock_results(conn: sqlite3.Connection, profile_id: int, settings: Settings, since: str, until: str,
                   time_class: str | None, t: Translate) -> dict[str, Any]:
    """The clock, after-a-loss and how-you-lost blocks, every figure with the count it is based on."""
    clock = clock_results.clock(conn, profile_id, settings, since, until, time_class)
    tilt = clock_results.tilt(conn, profile_id, settings, since, until, time_class)
    losses = clock_results.losses(conn, profile_id, settings, since, until, time_class)
    minutes = int(settings.get("dashboard.tilt_gap_minutes"))
    return {
        "clock": {
            "figures": [{
                "name": name,
                "label": t(f"dashboard.clock.figure.{name}"),
                "value": _decimal(clock[name].value, "s" if name == "time_deviation" else "%", t),
                "base": t("dashboard.clock.base.moves", count=clock[name].base),
            } for name in CLOCK_FIGURES],
            "no_clock": (_plural("dashboard.clock.no_clock", clock["no_clock_games"], t)
                         if clock["no_clock_games"] else None),
            "no_clock_games": clock["no_clock_games"],
        },
        "tilt": [{
            "name": name,
            "label": t(f"dashboard.tilt.group.{name}", minutes=minutes),
            "games": tilt[name]["games"],
            "score": _decimal(tilt[name]["score"].value, "%", t),
            "errors": DASH if tilt[name]["errors_per_game"].value is None
            else _number(tilt[name]["errors_per_game"].value),
            "base": _plural("dashboard.tilt.base", tilt[name]["games"], t),
        } for name in TILT_GROUPS],
        "losses": {
            "games": losses["games"],
            "base": t("dashboard.losses.base", count=losses["games"]),
            "causes": [{
                "key": row["key"],
                "label": t(f"dashboard.losses.cause.{row['key']}"),
                "games": row["games"],
                "share": round(row["share"], 1),
                "token": CAUSE_TOKENS.get(row["key"]),
            } for row in losses["causes"]],
            "endings": [{
                "key": row["key"],
                "label": t(f"dashboard.losses.ending.{row['key']}"),
                "games": row["games"],
            } for row in losses["endings"]],
        },
    }


def _recent(conn: sqlite3.Connection, profile_id: int, time_class: str | None, settings: Settings,
            t: Translate) -> list[dict[str, Any]]:
    rows, _ = games.list_games(conn, profile_id, {"time_class": time_class}, 1,
                               int(settings.get("dashboard.recent_games")),
                               band=int(settings.get("games.opponent_band")))
    recent = []
    for row in rows:
        if not row["analysed"]:
            errors = t("dashboard.not_analysed")
        elif not (row["mistakes"] or row["blunders"]):
            errors = t("dashboard.recent.clean")
        else:
            parts = [t(f"dashboard.recent.{kind}", count=row[kind]) for kind in ("mistakes", "blunders") if row[kind]]
            errors = " · ".join(parts)
        recent.append({**row, "errors": errors, "href": f"/games/{row['id']}"})
    return recent


def view(conn: sqlite3.Connection, profile_id: int, query: Mapping[str, str], settings: Settings,
         t: Translate, today: date | None = None) -> dict[str, Any]:
    """The page's context. `today` is the UTC date by default: `games.played_at` is stored in UTC."""
    today = today or datetime.now(timezone.utc).date()
    chosen = read_class(query, settings)
    time_class = None if chosen == ALL else chosen
    days = int(settings.get("dashboard.window_days"))
    since, until = dashboard.window(today, days)
    numbers = dashboard.key_numbers(conn, profile_id, settings, today, time_class)
    label = class_label(chosen, t)
    analysed = numbers.errors_per_game.base
    context: dict[str, Any] = {
        "classes": [{"value": value, "label": class_label(value, t), "href": f"?time_class={value}",
                     "current": value == chosen} for value in toggle_classes(settings)],
        "subtitle": t("dashboard.subtitle", time_class=label, days=days, count=analysed),
        "empty": t("dashboard.empty", time_class=label, days=days) if not analysed else None,
        "top": int(settings.get("dashboard.top_categories")),
    }
    if analysed:
        weakness = dashboard.weakness(conn, profile_id, settings, since, time_class)
        context.update({
            "cards": _cards(weakness, t, chosen),
            "agreement": _agreement(weakness.agreement, t),
            "tiles": _tiles(numbers, t),
            "recent": _recent(conn, profile_id, time_class, settings, t),
            "clock_results": _clock_results(conn, profile_id, settings, since, until, time_class, t),
        })
        context["trend"] = _trend(dashboard.trend(conn, profile_id, settings, today, time_class),
                                  context["tiles"], t)
    return context



# The drawing boxes, in viewBox units; the SVGs scale to their container.
CHART_WIDTH, CHART_HEIGHT = 600, 160
BAR_SHARE = 0.6
SPARK_WIDTH, SPARK_HEIGHT, SPARK_PAD = 120, 28, 3


def _lens_values(bucket: Any) -> list[float]:
    return [bucket.lenses.get(lens) or 0.0 for lens in dashboard.TREND_LENSES]


def trend_chart(buckets: list[Any]) -> dict[str, Any]:
    """One stacked bar per week (one segment per lens), scaled to the highest week; an empty week has no bar."""
    sums = [sum(_lens_values(bucket)) if bucket.games else 0.0 for bucket in buckets]
    top = max(sums, default=0.0)
    slot = CHART_WIDTH / max(len(buckets), 1)
    bars = []
    for index, (bucket, total) in enumerate(zip(buckets, sums)):
        height = total / top * CHART_HEIGHT if top else 0.0
        segments, y = [], CHART_HEIGHT
        for lens, value in zip(dashboard.TREND_LENSES, _lens_values(bucket)):
            part = value / top * CHART_HEIGHT if top and bucket.games else 0.0
            if part > 0:
                y -= part
                segments.append({"lens": lens, "token": LENS_TOKENS[lens], "y": round(y, 2), "height": part})
        bars.append({
            "start": bucket.start,
            "games": bucket.games,
            "value": total,
            "x": round(index * slot + slot * (1 - BAR_SHARE) / 2, 2),
            "center": round(index * slot + slot / 2, 2),
            "width": round(slot * BAR_SHARE, 2),
            "height": height,
            "segments": segments,
        })
    return {"width": CHART_WIDTH, "height": CHART_HEIGHT, "top": top, "bars": bars,
            "games": sum(bucket.games for bucket in buckets)}


def sparkline(values: list[float | None]) -> list[str]:
    """The polyline segments ("x,y x,y") of one value per week; a None leaves a gap."""
    known = [value for value in values if value is not None]
    if not known:
        return []
    low, high = min(known), max(known)
    span = high - low
    step = SPARK_WIDTH / (len(values) - 1) if len(values) > 1 else 0.0
    segments: list[list[str]] = [[]]
    for index, value in enumerate(values):
        if value is None:
            if segments[-1]:
                segments.append([])
            continue
        x = index * step if len(values) > 1 else SPARK_WIDTH / 2
        share = (value - low) / span if span else 0.5
        y = SPARK_HEIGHT - SPARK_PAD - share * (SPARK_HEIGHT - 2 * SPARK_PAD)
        segments[-1].append(f"{x:.1f},{y:.1f}")
    return [" ".join(points) for points in segments if points]


def trend_summary(buckets: list[Any]) -> dict[str, Any] | None:
    """The top lens of the last week with games (ties: the first in TREND_LENSES order; None: no errors
    in the four lenses), or None when no week has games."""
    week = next((bucket for bucket in reversed(buckets) if bucket.games), None)
    if week is None:
        return None
    values = _lens_values(week)
    best = max(values)
    lens = dashboard.TREND_LENSES[values.index(best)] if best > 0 else None
    return {"lens": lens, "value": best, "start": week.start}


def _week(start: date, t: Translate) -> str:
    return t("dashboard.trend.week", day=start.day, month=start.month)


def _trend(buckets: list[Any], tiles: list[dict[str, Any]], t: Translate) -> dict[str, Any]:
    chart = trend_chart(buckets)
    for bar in chart["bars"]:
        bar["label"] = _week(bar["start"], t)
        if bar["games"]:
            bar["title"] = t("dashboard.trend.title", week=bar["label"], value=_number(bar["value"]))
    found = trend_summary(buckets)
    summary = None
    if found and found["lens"]:
        summary = t("dashboard.trend.summary", week=_week(found["start"], t), lens=t(f"lens.{found['lens']}"),
                    value=_number(found["value"]))
    elif found:
        summary = t("dashboard.trend.summary_none", week=_week(found["start"], t))
    for tile in tiles:
        tile["spark"] = sparkline([getattr(bucket, tile["name"]) for bucket in buckets])
    return {**chart, "summary": summary, "base": t("dashboard.trend.base", count=chart["games"]),
            "max": _number(chart["top"]), "spark_width": SPARK_WIDTH, "spark_height": SPARK_HEIGHT}
