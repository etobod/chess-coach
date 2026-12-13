"""The Markdown report of a profile's last games: pure numbers over `GameFacts`, then text.

Every number carries the count it is based on (`Stat.base`). "Blunders" are moves of
quality blunder; "mistakes" are moves with a `mistakes` row.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from dataclasses import dataclass
from typing import Callable

import chess

from chess_coach import pgn
from chess_coach.lenses import cost as cost_module
from chess_coach.lenses import dictionary
from chess_coach.lenses.facts import GameFacts, PlyFacts, build_facts, player_eval
from chess_coach.settings import Settings

Translate = Callable[..., str]


@dataclass
class Stat:
    value: float | None
    base: int


def _mean(values: list[float]) -> Stat:
    return Stat(statistics.fmean(values) if values else None, len(values))


def _share(part: int, whole: int) -> Stat:
    return Stat(100 * part / whole if whole else None, whole)


def _count(part: int, whole: int) -> Stat:
    return Stat(part, whole)


def _player(game: GameFacts) -> list[PlyFacts]:
    return game.player_plies()


def _opponent(game: GameFacts) -> list[PlyFacts]:
    return [ply for ply in game.plies if not ply.is_player]


def _has_clock(game: GameFacts) -> bool:
    return any(ply.time_spent is not None for ply in _player(game))


def punished_drop(error_drop: float | None, answer_drop: float | None, settings: Settings) -> bool | None:
    """Whether an answer losing `answer_drop` win% kept what an error losing `error_drop` gave: it is
    punished when the answer gives back less than `lenses.own_chance_share` of it. None (not judged)
    when either has no win% drop. The one rule of the report and the dashboard."""
    if error_drop is None or answer_drop is None:
        return None
    return answer_drop < float(settings.get("lenses.own_chance_share")) * error_drop


def punished(error: PlyFacts, game: GameFacts, settings: Settings) -> bool | None:
    """Whether the other side's next move kept what `error` gave; None when there is no next move."""
    answer = game.by_ply().get(error.ply + 1)
    if answer is None:
        return None
    return punished_drop(error.win_drop, answer.win_drop, settings)


def _unpunished(errors: list[tuple[PlyFacts, GameFacts]], settings: Settings) -> Stat:
    judged = [punished(ply, game, settings) for ply, game in errors]
    judged = [value for value in judged if value is not None]
    return _count(sum(1 for value in judged if not value), len(judged))


# --------------------------------------------------------------------- numbers


def move_time_figures(timed: list[tuple[float, str | None]], settings: Settings) -> dict:
    """The spread of the player's time per move and the blunder rates of fast and slower moves, over the
    player's timed moves as `(time_spent, quality)`. A move is fast below `thresholds.fast_move_seconds`.
    The one rule of the report and the dashboard."""
    fast = float(settings.get("thresholds.fast_move_seconds"))
    times = [seconds for seconds, _ in timed]
    fast_moves = [quality for seconds, quality in timed if seconds < fast]
    slow_moves = [quality for seconds, quality in timed if seconds >= fast]
    return {
        "time_deviation": Stat(statistics.pstdev(times) if times else None, len(times)),
        "fast_blunder_rate": _share(sum(1 for quality in fast_moves if quality == "blunder"), len(fast_moves)),
        "slow_blunder_rate": _share(sum(1 for quality in slow_moves if quality == "blunder"), len(slow_moves)),
    }


def tactics(games: list[GameFacts], settings: Settings) -> dict:
    fast = float(settings.get("thresholds.fast_move_seconds"))
    timed = [ply for game in games for ply in _player(game) if ply.time_spent is not None]
    blunders_timed = [ply for ply in timed if ply.quality == "blunder"]
    others_timed = [ply for ply in timed if ply.quality != "blunder"]
    blunders = [(ply, game) for game in games for ply in _player(game) if ply.quality == "blunder"]
    opponent_minimum = settings.get("lenses.opponent_min_quality")
    opponent_mistakes = [(ply, game) for game in games for ply in _opponent(game)
                         if dictionary.at_least(ply.quality, opponent_minimum)]
    opponent_blunders = [(ply, game) for game in games for ply in _opponent(game) if ply.quality == "blunder"]
    moves = move_time_figures([(ply.time_spent, ply.quality) for ply in timed], settings)
    return {
        "blunder_seconds": _mean([ply.time_spent for ply in blunders_timed]),
        "other_seconds": _mean([ply.time_spent for ply in others_timed]),
        "time_deviation": moves["time_deviation"],
        "fast_blunder_share": _share(sum(1 for ply in blunders_timed if ply.time_spent < fast), len(blunders_timed)),
        "fast_blunder_rate": moves["fast_blunder_rate"],
        "slow_blunder_rate": moves["slow_blunder_rate"],
        "tension_blunder_share": _share(sum(1 for ply, _ in blunders if ply.tension), len(blunders)),
        "unpunished_opponent_mistakes": _unpunished(opponent_mistakes, settings),
        "luck": _unpunished(blunders, settings),
        "awareness": _unpunished(opponent_blunders, settings),
        "no_clock_games": sum(1 for game in games if not _has_clock(game)),
    }


def pressure_walk(time_control: str | None, plies: list[tuple[float | None, str | None]],
                  settings: Settings) -> tuple[list[str | None], list[str | None]] | None:
    """The qualities of one game's player moves under time pressure and when calm, from the game's time
    control text and the player's moves in ply order as `(clock_after, quality)`; None when the game has no
    clock (no parsable time control or no `clock_after`).

    The line is `lenses.time_pressure_pct` % of the starting time plus
    `lenses.time_pressure_increments` increments; a move is under pressure when the
    player's clock before it (the clock after their previous move, the starting time
    on their first) is below the line.
    """
    control = pgn.parse_time_control(time_control)
    if control is None or not any(clock_after is not None for clock_after, _ in plies):
        return None
    pct = float(settings.get("lenses.time_pressure_pct"))
    increments = float(settings.get("lenses.time_pressure_increments"))
    line = control.base * pct / 100 + increments * control.increment
    pressure: list[str | None] = []
    calm: list[str | None] = []
    clock = control.base
    for clock_after, quality in plies:
        if clock is not None:
            (pressure if clock < line else calm).append(quality)
        clock = clock_after
    return pressure, calm


def pressure_figures(games: list[tuple[str | None, list[tuple[float | None, str | None]]]],
                     settings: Settings) -> dict:
    """Blunder rates below and above the time-pressure line (`pressure_walk`) over games given as
    `(time_control, the player's moves as (clock_after, quality))`, and the games without a clock.
    The one rule of the report and the dashboard."""
    pressure: list[str | None] = []
    calm: list[str | None] = []
    no_clock = 0
    for time_control, plies in games:
        walk = pressure_walk(time_control, plies, settings)
        if walk is None:
            no_clock += 1
            continue
        pressure += walk[0]
        calm += walk[1]
    return {
        "pressure_rate": _share(sum(1 for quality in pressure if quality == "blunder"), len(pressure)),
        "calm_rate": _share(sum(1 for quality in calm if quality == "blunder"), len(calm)),
        "no_clock_games": no_clock,
    }


def time_pressure(games: list[GameFacts], settings: Settings) -> dict:
    """Blunder rates below and above the time-pressure line (`pressure_walk`)."""
    return pressure_figures([(game.time_control, [(ply.clock_after, ply.quality) for ply in _player(game)])
                             for game in games], settings)


def _reached_win(ply: PlyFacts, limit: float) -> bool:
    if ply.phase != "endgame":
        return False
    if ply.tablebase_after == "win":
        return True
    value = player_eval(ply)
    return value is not None and value >= limit


def endgames(games: list[GameFacts], settings: Settings) -> dict:
    limit = float(settings.get("thresholds.wasted_win_eval"))
    winning = [game for game in games if any(_reached_win(ply, limit) for ply in game.plies)]
    drops = [ply.win_drop for game in games for ply in _player(game)
             if ply.phase == "endgame" and ply.win_drop is not None]
    return {
        "conversion": _share(sum(1 for game in winning if game.result == "win"), len(winning)),
        "endgame_drop": _mean(drops),
    }


@dataclass
class OpeningRow:
    name: str
    games: int
    wins: int
    draws: int
    losses: int
    eval_after: Stat


def openings(games: list[GameFacts], settings: Settings) -> list[OpeningRow]:
    last_ply = 2 * int(settings.get("thresholds.opening_move_number"))
    groups: dict[str, list[GameFacts]] = {}
    for game in games:
        groups.setdefault(game.opening_name or "?", []).append(game)
    rows = []
    for name, group in groups.items():
        evals = []
        for game in group:
            end = game.by_ply().get(last_ply)
            value = player_eval(end) if end is not None else None
            if value is not None and math.isfinite(value):
                evals.append(value)
        rows.append(OpeningRow(
            name=name, games=len(group),
            wins=sum(1 for game in group if game.result == "win"),
            draws=sum(1 for game in group if game.result == "draw"),
            losses=sum(1 for game in group if game.result == "loss"),
            eval_after=_mean(evals),
        ))
    rows.sort(key=lambda row: (-row.games, row.name))
    return rows


@dataclass
class ThrownWin:
    game_id: int
    url: str | None
    ply: int
    move: str
    win_drop: float
    best_move: str | None
    forcing: bool


def _forcing(ply: PlyFacts) -> bool:
    if not ply.best_move_uci:
        return False
    board = ply.board_before()
    try:
        move = chess.Move.from_uci(ply.best_move_uci)
    except ValueError:
        return False
    if move not in board.legal_moves:
        return False
    return board.is_capture(move) or board.gives_check(move)


def best_san(ply: PlyFacts) -> str | None:
    if not ply.best_move_uci:
        return None
    board = ply.board_before()
    try:
        move = chess.Move.from_uci(ply.best_move_uci)
        return board.san(move) if move in board.legal_moves else None
    except ValueError:
        return None


def move_label(ply: PlyFacts) -> str:
    """`12. Nf3` or `12... Nf6`."""
    return f"{ply.move_number}{'.' if ply.color == 'white' else '...'} {ply.san}"


def thrown_wins(games: list[GameFacts], settings: Settings) -> list[ThrownWin]:
    band = float(settings.get("lenses.band_win_pct"))
    found = []
    for game in games:
        if game.result == "win":
            continue
        plies = _player(game)
        start = next((index for index, ply in enumerate(plies)
                      if ply.win_before is not None and ply.win_before >= band), None)
        if start is None:
            continue
        later = [ply for ply in plies[start:] if ply.win_drop is not None]
        if not later:
            continue
        worst = max(later, key=lambda ply: ply.win_drop)
        found.append(ThrownWin(game_id=game.game_id, url=game.url, ply=worst.ply, move=move_label(worst),
                               win_drop=worst.win_drop, best_move=best_san(worst), forcing=_forcing(worst)))
    return found


# ------------------------------------------------------------------------ text


def report_games(conn: sqlite3.Connection, profile_id: int, settings: Settings,
                 last: int) -> list[GameFacts]:
    """Facts of the profile's newest `last` analysed games, newest first."""
    games = []
    for game_id, _ in cost_module.analysed_games(conn, profile_id, last):
        engine_key = conn.execute("SELECT analysis_engine_key FROM games WHERE id = ?", (game_id,)).fetchone()[0]
        games.append(build_facts(conn, game_id, settings, engine_key))
    return games


def _categories_by_ply(conn: sqlite3.Connection, game_ids: list[int]) -> dict[tuple[int, int], str]:
    found = {}
    for game_id in game_ids:
        for ply, category in conn.execute("SELECT ply, category FROM mistakes WHERE game_id = ?", (game_id,)):
            found[(game_id, ply)] = category
    return found


def _number(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _line(t: Translate, key: str, stat: Stat, digits: int = 1, unit: str = "") -> str:
    return f"- {t(key)}: {_number(stat.value, digits)}{unit} ({t('report.based_on', count=stat.base)})"


def _count_line(t: Translate, key: str, stat: Stat) -> str:
    value = "—" if stat.value is None else f"{int(stat.value)} / {stat.base}"
    return f"- {t(key)}: {value}"


def repertoire_lines(conn: sqlite3.Connection, profile_id: int, settings: Settings, last: int | None,
                     t: Translate) -> list[str]:
    """The Opening section's repertoire part: per colour with a file, the share still in it and the exits.

    Counted over the profile's newest `last` analysed games (all of them when None).
    """
    # Imported here: `openings` builds on this module's `Stat`.
    from chess_coach import openings, repertoire

    indexes = {}
    for color in repertoire.COLORS:
        try:
            index = repertoire.load(color)
        except (repertoire.RepertoireError, OSError):
            index = None
        if index is not None:
            indexes[color] = index
    if not indexes:
        return [t("report.repertoire.none"), ""]
    games = openings.load_games(conn, [game_id for game_id, _ in cost_module.analysed_games(conn, profile_id, last)])
    pending = openings.lenses_pending(conn)
    check = int(settings.get("repertoire.check_move"))
    out = []
    for color, index in indexes.items():
        out += [f"**{t('report.repertoire.title', color=t('report.repertoire.' + color))}**", ""]
        found = openings.tiles(games, color, settings, index, pending=pending)
        if found.still_in == openings.PENDING:
            out.append(f"- {t('report.repertoire.still_in', move=check)}: {t('report.repertoire.pending')}")
        else:
            out.append(f"- {t('report.repertoire.still_in', move=check)}: {_number(found.still_in.value, 0)}% "
                       f"({t('report.based_on', count=found.still_in.base)})")
        groups = openings.all_exits(games, color, settings)
        out.append("")
        if not groups:
            out += [t("report.repertoire.no_exits"), ""]
            continue
        out.append(f"| {t('report.repertoire.played')} | {t('report.repertoire.moves')} "
                   f"| {t('report.repertoire.left_by')} | {t('report.games')} |")
        out.append("|---|---|---|---|")
        for group in groups:
            mover = color if group.by_player else ("black" if color == "white" else "white")
            dots = "." if mover == "white" else "..."
            instead = ", ".join(f"{group.move_number}{dots} {san}" for san in group.repertoire_moves)
            who = t("report.repertoire.you") if group.by_player else t("report.repertoire.opponent")
            out.append(f"| {group.move_number}{dots} {group.san} | {instead} | {who} | {group.games} |")
        out.append("")
    return out


def render(conn: sqlite3.Connection, profile_id: int, settings: Settings, last: int, t: Translate) -> str:
    """The whole report as Markdown, in the language of `t`."""
    games = report_games(conn, profile_id, settings, last)
    if not games:
        return f"# {t('report.title')}\n\n{t('report.no_games')}\n"
    categories = _categories_by_ply(conn, [game.game_id for game in games])
    blunders = [(game, ply) for game in games for ply in _player(game) if ply.quality == "blunder"]
    count = len(games)
    out = [f"# {t('report.title')}", ""]

    out += [f"## {t('report.summary')}", ""]
    out.append(f"- {t('report.games')}: {count}")
    out.append(f"- {t('report.blunders')}: {len(blunders)} ({_number(len(blunders) / count, 2)} "
               f"{t('report.per_game')}; {t('report.based_on', count=count)})")
    out.append(f"- {t('report.mistakes')}: {len(categories)} ({_number(len(categories) / count, 2)} "
               f"{t('report.per_game')}; {t('report.based_on', count=count)})")
    out.append("")

    numbers = tactics(games, settings)
    pressure = time_pressure(games, settings)
    out += [f"## {t('report.tactics')}", ""]
    out.append(_line(t, "report.blunder_seconds", numbers["blunder_seconds"], unit=" s"))
    out.append(_line(t, "report.other_seconds", numbers["other_seconds"], unit=" s"))
    out.append(_line(t, "report.time_deviation", numbers["time_deviation"], unit=" s"))
    out.append(_line(t, "report.fast_blunder_share", numbers["fast_blunder_share"], unit="%"))
    out.append(_line(t, "report.fast_blunder_rate", numbers["fast_blunder_rate"], unit="%"))
    out.append(_line(t, "report.slow_blunder_rate", numbers["slow_blunder_rate"], unit="%"))
    out.append(_line(t, "report.tension_blunder_share", numbers["tension_blunder_share"], unit="%"))
    out.append(_count_line(t, "report.unpunished_opponent_mistakes", numbers["unpunished_opponent_mistakes"]))
    out.append(_count_line(t, "report.luck", numbers["luck"]))
    out.append(_count_line(t, "report.awareness", numbers["awareness"]))
    out.append(_line(t, "report.pressure_rate", pressure["pressure_rate"], unit="%"))
    out.append(_line(t, "report.calm_rate", pressure["calm_rate"], unit="%"))
    if numbers["no_clock_games"]:
        out.append(f"- {t('report.no_clock', count=numbers['no_clock_games'])}")
    out.append("")

    ending = endgames(games, settings)
    out += [f"## {t('report.endgames')}", ""]
    out.append(_line(t, "report.conversion", ending["conversion"], unit="%"))
    out.append(_line(t, "report.endgame_drop", ending["endgame_drop"]))
    out.append("")

    out += [f"## {t('report.opening')}", ""]
    out.append(f"| {t('report.opening_name')} | {t('report.games')} | {t('report.results')} "
               f"| {t('report.eval_after')} |")
    out.append("|---|---|---|---|")
    for row in openings(games, settings):
        out.append(f"| {row.name} | {row.games} | {row.wins}/{row.draws}/{row.losses} "
                   f"| {_number(row.eval_after.value, 2)} ({t('report.based_on', count=row.eval_after.base)}) |")
    out.append("")
    out += repertoire_lines(conn, profile_id, settings, last, t)

    thrown = thrown_wins(games, settings)
    out += [f"## {t('report.thrown')}", ""]
    if not thrown:
        out.append(t("report.no_data"))
    for item in thrown:
        forcing = t("report.forcing") if item.forcing else t("report.quiet")
        out.append(f"- {item.url or item.game_id}: {item.move}, −{_number(item.win_drop)} pp, "
                   f"{t('report.best_move')} {item.best_move or '—'} ({forcing})")
    out.append(f"\n{t('report.based_on', count=count)}")
    out.append("")

    costs = sorted(cost_module.category_costs(conn, profile_id, settings, last).values(),
                   key=lambda item: (-item.rating_points, -item.win_pct_lost))
    out += [f"## {t('report.categories')}", ""]
    if not costs:
        out.append(t("report.no_data"))
    else:
        out.append(f"| {t('report.category')} | {t('report.mistakes')} | {t('report.win_pct_lost')} "
                   f"| {t('report.rating_points')} | {t('report.decided_games')} | {t('report.base')} |")
        out.append("|---|---|---|---|---|---|")
        for item in costs:
            out.append(f"| {t('category.' + item.category)} | {item.mistakes} | {_number(item.win_pct_lost)} "
                       f"| {_number(item.rating_points)} | {item.decided_games} "
                       f"| {t('report.based_on', count=item.games)} |")
        if any(item.category in dictionary.PLAN_CATEGORIES for item in costs):
            out += ["", t("report.plan_categories_note")]
    out.append("")

    plans = cost_module.plan_agreement(conn, profile_id, last)
    out += [f"## {t('report.plans')}", ""]
    if not plans.reviews:
        out.append(t("report.no_data"))
    else:
        for key, number in plans.by_category.items():
            label = t("game.review.none") if key == "none" else t("category." + key)
            out.append(f"- {label}: {number}")
        if plans.judged:
            share = f"{_number(100 * plans.agreeing / plans.judged, 0)}%"
            out.append(f"- {t('report.plan_agreement', agreeing=plans.agreeing, judged=plans.judged, share=share)}")
        out.append(f"\n{t('report.based_on', count=plans.games)}")
    out.append("")

    out += [f"## {t('report.blunder_list')}", ""]
    if not blunders:
        out.append(t("report.no_data"))
    for game, ply in blunders:
        category = categories.get((game.game_id, ply.ply))
        name = t("category." + category) if category else "—"
        seconds = "—" if ply.time_spent is None else f"{ply.time_spent:.1f} s"
        out.append(f"- {game.url or game.game_id} · {move_label(ply)} · `{ply.fen_before}` · "
                   f"{t('report.best_move')} {best_san(ply) or '—'} · −{_number(ply.win_drop)} pp · "
                   f"{seconds} · {name}")
    out.append("")
    return "\n".join(out)
