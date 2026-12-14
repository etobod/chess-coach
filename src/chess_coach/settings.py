"""Settings store: one field list, the user's values in `settings.json`.

Every setting is a `Field` with a dotted key, a type, a default, its limits
and a group. The user's values live in `settings.json` in the data folder as a
flat JSON object `{"<dotted key>": value}`; missing keys keep their default.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from chess_coach import paths
from chess_coach.ai import models as ai_models

FILE_NAME = "settings.json"
BAD_SUFFIX = ".bad"
TYPES = ("int", "float", "bool", "str", "choice", "secret", "multichoice", "intlist")


class SettingsError(ValueError):
    """An unknown key or a value the field does not accept."""


@dataclass(frozen=True)
class Field:
    key: str
    type: str
    default: Any
    group: str
    label: str
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple = ()
    # A `str` field's value must match this regular expression as a whole.
    pattern: str | None = None
    # A rarely changed technical field: the settings page shows it in its section's "Advanced" fold (B-09).
    advanced: bool = False

    def validate(self, value: Any) -> Any:
        """Return the value in the field's type, or raise `SettingsError`."""
        if self.type == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise SettingsError(f"{self.key}: expected a whole number, got {value!r}")
        elif self.type == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SettingsError(f"{self.key}: expected a number, got {value!r}")
            value = float(value)
            if not math.isfinite(value):
                raise SettingsError(f"{self.key}: expected a finite number, got {value!r}")
        elif self.type == "bool":
            if not isinstance(value, bool):
                raise SettingsError(f"{self.key}: expected true or false, got {value!r}")
        elif self.type in ("str", "secret"):
            if not isinstance(value, str):
                raise SettingsError(f"{self.key}: expected text, got {value!r}")
            if self.pattern is not None and not re.fullmatch(self.pattern, value):
                raise SettingsError(f"{self.key}: {value!r} does not have the expected form")
        elif self.type == "choice":
            if value not in self.choices:
                allowed = ", ".join(map(str, self.choices))
                raise SettingsError(f"{self.key}: expected one of {allowed}, got {value!r}")
        elif self.type == "multichoice":
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise SettingsError(f"{self.key}: expected a list, got {value!r}")
            value = list(value)
            if not value:
                raise SettingsError(f"{self.key}: choose at least one value")
            allowed = ", ".join(map(str, self.choices))
            for item in value:
                if item not in self.choices:
                    raise SettingsError(f"{self.key}: expected values from {allowed}, got {item!r}")
            if len(set(value)) != len(value):
                raise SettingsError(f"{self.key}: a value is repeated in {value!r}")
        elif self.type == "intlist":
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise SettingsError(f"{self.key}: expected a list of whole numbers, got {value!r}")
            value = list(value)
            if not value:
                raise SettingsError(f"{self.key}: expected at least one number")
            for item in value:
                if isinstance(item, bool) or not isinstance(item, int):
                    raise SettingsError(f"{self.key}: expected whole numbers, got {item!r}")
                if self.minimum is not None and item < self.minimum:
                    raise SettingsError(f"{self.key}: {item} is below the minimum {self.minimum}")
                if self.maximum is not None and item > self.maximum:
                    raise SettingsError(f"{self.key}: {item} is above the maximum {self.maximum}")
            if any(later <= earlier for earlier, later in zip(value, value[1:])):
                raise SettingsError(f"{self.key}: expected strictly increasing numbers, got {value!r}")
        else:
            raise SettingsError(f"{self.key}: unknown field type {self.type!r}")

        if self.type in ("int", "float"):
            if self.minimum is not None and value < self.minimum:
                raise SettingsError(f"{self.key}: {value} is below the minimum {self.minimum}")
            if self.maximum is not None and value > self.maximum:
                raise SettingsError(f"{self.key}: {value} is above the maximum {self.maximum}")
        return value

    def parse(self, text: str) -> Any:
        """Convert text typed by the user (e.g. on the command line), then validate."""
        if self.type == "int":
            try:
                value: Any = int(text.strip())
            except ValueError:
                raise SettingsError(f"{self.key}: expected a whole number, got {text!r}") from None
        elif self.type == "float":
            try:
                value = float(text.strip())
            except ValueError:
                raise SettingsError(f"{self.key}: expected a number, got {text!r}") from None
        elif self.type == "bool":
            lowered = text.strip().lower()
            if lowered in ("true", "yes", "on", "1"):
                value = True
            elif lowered in ("false", "no", "off", "0"):
                value = False
            else:
                raise SettingsError(f"{self.key}: expected true or false, got {text!r}")
        elif self.type == "choice":
            matches = [c for c in self.choices if str(c) == text]
            value = matches[0] if matches else text
        elif self.type == "multichoice":
            value = [part.strip() for part in text.split(",") if part.strip()]
        elif self.type == "intlist":
            try:
                value = [int(part.strip()) for part in text.split(",")]
            except ValueError:
                raise SettingsError(f"{self.key}: expected comma-separated whole numbers, got {text!r}") from None
        else:
            value = text
        return self.validate(value)


TIME_CLASSES = ("bullet", "blitz", "rapid", "classical", "daily")


def _threshold(key: str, type_: str, default: Any, minimum: float, maximum: float) -> Field:
    return Field(
        key=f"thresholds.{key}",
        type=type_,
        default=default,
        group="thresholds",
        label=f"settings.thresholds.{key}",
        minimum=minimum,
        maximum=maximum,
    )


# The field list. Later plans add their own groups here.
FIELDS: list[Field] = [
    # Mover's win% drop, in percentage points, that makes a move an inaccuracy, mistake, blunder (D-03).
    _threshold("inaccuracy_pp", "int", 10, 1, 100),
    _threshold("mistake_pp", "int", 20, 1, 100),
    _threshold("blunder_pp", "int", 30, 1, 100),
    # Moves made from a win% below this are not judged: the position was already lost.
    _threshold("lost_position_win_pct", "int", 10, 0, 50),
    # A move made in less time than this counts as fast.
    _threshold("fast_move_seconds", "int", 10, 0, 3600),
    # Moves up to this number belong to the opening.
    _threshold("opening_move_number", "int", 12, 1, 60),
    # Evaluation (pawns, player's view) at the end of the opening that counts as a bad opening.
    _threshold("bad_opening_eval", "float", -1.0, -20.0, 0.0),
    # Advantage (pawns) that counts as a winning position, for "wasted win".
    _threshold("wasted_win_eval", "float", 2.0, 0.0, 20.0),
    # Sum of piece values without kings and pawns at or below which an endgame begins.
    _threshold("endgame_max_non_pawn_material", "int", 13, 0, 62),
    Field(
        key="thresholds.endgame_no_queens",
        type="bool",
        default=True,
        group="thresholds",
        label="settings.thresholds.endgame_no_queens",
    ),
    # Tension (for 'Rushed move' and the report) counts only captures that do not lose
    # material in the exchange (SEE >= 0); off: any capture counts, as stored at import.
    Field(
        key="thresholds.tension_see",
        type="bool",
        default=True,
        group="thresholds",
        label="settings.thresholds.tension_see",
    ),
    # The lowest move quality of the player's that gets a mistake category.
    Field(key="lenses.min_quality", type="choice", default="mistake", group="lenses",
          label="settings.lenses.min_quality", choices=("inaccuracy", "mistake", "blunder")),
    Field(key="lenses.threat_pv_plies", type="int", default=4, group="lenses",
          label="settings.lenses.threat_pv_plies", minimum=1, maximum=20),
    Field(key="lenses.threat_material_pawns", type="int", default=2, group="lenses",
          label="settings.lenses.threat_material_pawns", minimum=1, maximum=39),
    Field(key="lenses.opponent_min_quality", type="choice", default="mistake", group="lenses",
          label="settings.lenses.opponent_min_quality", choices=("inaccuracy", "mistake", "blunder")),
    Field(key="lenses.own_chance_share", type="float", default=0.5, group="lenses",
          label="settings.lenses.own_chance_share", minimum=0, maximum=10),
    Field(key="lenses.passive_king_moves", type="int", default=4, group="lenses",
          label="settings.lenses.passive_king_moves", minimum=1, maximum=50),
    # Rating cost of a category: the mistake's position is "winning" above band_win_pct and
    # "losing" below band_loss_pct of win chance; cost_k is the Elo K of one decided game.
    Field(key="lenses.band_win_pct", type="int", default=70, group="lenses",
          label="settings.lenses.band_win_pct", minimum=0, maximum=100),
    Field(key="lenses.band_loss_pct", type="int", default=30, group="lenses",
          label="settings.lenses.band_loss_pct", minimum=0, maximum=100),
    Field(key="lenses.cost_k", type="int", default=20, group="lenses",
          label="settings.lenses.cost_k", minimum=1, maximum=100),
    # `coach report`: how many of the newest analysed games it covers by default.
    Field(key="lenses.report_games", type="int", default=20, group="lenses",
          label="settings.lenses.report_games", minimum=1, maximum=10000),
    # Time pressure: the clock is below time_pressure_pct % of the starting time plus
    # time_pressure_increments increments.
    Field(key="lenses.time_pressure_pct", type="int", default=10, group="lenses",
          label="settings.lenses.time_pressure_pct", minimum=0, maximum=100),
    Field(key="lenses.time_pressure_increments", type="int", default=10, group="lenses",
          label="settings.lenses.time_pressure_increments", minimum=0, maximum=100),
    # The profile the UI shows, as `<source>:<nick>`; empty = the first profile.
    Field(key="profiles.current", type="str", default="", group="profiles", label="settings.profiles.current"),
    # Contact sent in the User-Agent of every request to chess.com and Lichess.
    Field(key="import.contact", type="str", default="", group="import", label="settings.import.contact"),
    # Time classes imported; the others are skipped.
    Field(
        key="import.time_classes",
        type="multichoice",
        default=("rapid",),
        group="import",
        label="settings.import.time_classes",
        choices=TIME_CLASSES,
    ),
    # How many games of a class the import reaches back per profile (0 = all); new games always come in.
    Field(
        key="import.max_games",
        type="int",
        default=0,
        group="import",
        label="settings.import.max_games",
        minimum=0,
        maximum=100000,
    ),
    # Minimum pause between two requests to a source.
    Field(
        key="import.request_gap_seconds",
        type="float",
        default=1.0,
        group="import",
        label="settings.import.request_gap_seconds",
        minimum=0,
        maximum=60,
    ),
    # Wait after `429 Too Many Requests` when the answer has no `Retry-After`.
    Field(
        key="import.retry_wait_seconds",
        type="int",
        default=60,
        group="import",
        label="settings.import.retry_wait_seconds",
        minimum=1,
        maximum=3600,
    ),
    # Longest `Retry-After` the import waits out; a longer one fails the import.
    Field(
        key="import.max_retry_after_seconds",
        type="int",
        default=3600,
        group="import",
        label="settings.import.max_retry_after_seconds",
        minimum=1,
        maximum=86400,
    ),
    # How long an account check waits for a source a running import is using.
    Field(
        key="import.check_wait_seconds",
        type="int",
        default=15,
        group="import",
        label="settings.import.check_wait_seconds",
        minimum=1,
        maximum=600,
    ),
    # How long one request may take before it fails.
    Field(
        key="import.request_timeout_seconds",
        type="float",
        default=30.0,
        group="import",
        label="settings.import.request_timeout_seconds",
        minimum=1,
        maximum=300,
    ),
    # Retries after `429` before the import gives up.
    Field(
        key="import.max_retries",
        type="int",
        default=3,
        group="import",
        label="settings.import.max_retries",
        minimum=0,
        maximum=10,
    ),
    # The Stockfish program to use; empty = the one `coach setup` downloads into the data folder.
    Field(key="engine.path", type="str", default="", group="engine", label="settings.engine.path"),
    # Search depth per position (B-28: 16-18 is the useful range for a coach).
    Field(key="engine.depth", type="int", default=18, group="engine", label="settings.engine.depth", minimum=8, maximum=40),
    # Engine threads and hash table size (MB).
    Field(key="engine.threads", type="int", default=1, group="engine", label="settings.engine.threads", minimum=1, maximum=64),
    Field(key="engine.hash_mb", type="int", default=128, group="engine", label="settings.engine.hash_mb", minimum=16, maximum=4096),
    # Number of best lines kept per position.
    Field(key="engine.multipv", type="int", default=2, group="engine", label="settings.engine.multipv", minimum=1, maximum=5),
    # Ask the Lichess tablebase about positions with at most `max_pieces` pieces.
    Field(key="tablebase.enabled", type="bool", default=True, group="tablebase", label="settings.tablebase.enabled"),
    Field(
        key="tablebase.max_pieces",
        type="int",
        default=7,
        group="tablebase",
        label="settings.tablebase.max_pieces",
        minimum=3,
        maximum=7,
    ),
    # A `running` job goes back to the queue at start only when its owner process is gone
    # or its heartbeat is older than this many seconds.
    Field(key="jobs.stale_seconds", type="int", default=300, group="jobs", label="settings.jobs.stale_seconds", minimum=30, maximum=3600),
    # Finished jobs kept in the jobs snapshot for the UI.
    Field(key="jobs.history_size", type="int", default=20, group="jobs", label="settings.jobs.history_size", minimum=1, maximum=500),
    # How often the idle worker looks for jobs another process queued.
    Field(key="jobs.poll_seconds", type="int", default=2, group="jobs", label="settings.jobs.poll_seconds", minimum=1, maximum=60),
    # The look of the site; dark is the default (D-09).
    Field(key="ui.theme", type="choice", default="dark", group="ui", label="settings.ui.theme", choices=("dark", "light")),
    # Port of the local site on 127.0.0.1; `coach serve` takes the next free one when it is in use.
    Field(key="ui.port", type="int", default=8765, group="ui", label="settings.ui.port", minimum=1024, maximum=65535),
    Field(key="ui.language", type="choice", default="en", group="ui", label="settings.ui.language", choices=("en", "pl")),
    # Board colours are CSS-variable themes of the tokens file.
    Field(key="ui.board_theme", type="choice", default="brown", group="ui", label="settings.ui.board_theme",
          choices=("brown", "blue", "green", "grey")),
    Field(key="ui.piece_set", type="choice", default="cburnett", group="ui", label="settings.ui.piece_set",
          choices=("cburnett", "fantasy", "spatial")),
    Field(key="ui.coordinates", type="choice", default="inside", group="ui", label="settings.ui.coordinates",
          choices=("inside", "outside", "off")),
    Field(key="ui.sounds", type="bool", default=True, group="ui", label="settings.ui.sounds"),
    # How often an open page asks for job progress while a job runs.
    Field(key="ui.poll_seconds", type="int", default=2, group="ui", label="settings.ui.poll_seconds",
          minimum=1, maximum=30),
    # Rows per page of the games list.
    Field(key="games.page_size", type="int", default=50, group="games", label="settings.games.page_size",
          minimum=1, maximum=500),
    # Rating points around the player's rating that count as an opponent of similar strength.
    Field(key="games.opponent_band", type="int", default=100, group="games", label="settings.games.opponent_band",
          minimum=1, maximum=1000),
    # The Claude API key stays in the data folder (CLAUDE.md), never in the repository.
    Field(key="ai.api_key", type="secret", default="", group="ai", label="settings.ai.api_key"),
    # The model list with prices ships in `ai_models.json`; its first model is the default.
    Field(key="ai.model", type="choice", default=ai_models.ids()[0], group="ai", label="settings.ai.model",
          choices=ai_models.ids()),
    # The budget, its action and (on the page) the month's spend follow the key and the model (B-03).
    Field(key="ai.monthly_budget_usd", type="float", default=5.0, group="ai", label="settings.ai.monthly_budget_usd",
          minimum=0.0, maximum=1000.0),
    # What happens when this month's spend reaches the budget (D-14): nothing, a bar on every page,
    # or the bar and paused explanations.
    Field(key="ai.budget_action", type="choice", default="stop", group="ai", label="settings.ai.budget_action",
          choices=("nothing", "info", "stop")),
    Field(key="ai.explanation_language", type="choice", default="ui", group="ai",
          label="settings.ai.explanation_language", choices=("ui", "en", "pl")),
    # Longest answer of one Claude call, in tokens (thinking included).
    Field(key="ai.max_tokens", type="int", default=16000, group="ai", label="settings.ai.max_tokens",
          minimum=1000, maximum=64000),
    # How often an explanation that fails the fact check is asked for again.
    Field(key="ai.reask_count", type="int", default=1, group="ai", label="settings.ai.reask_count",
          minimum=0, maximum=5),
    # Largest repertoire PGN file accepted, in KB.
    Field(key="repertoire.max_file_kb", type="int", default=1024, group="repertoire",
          label="settings.repertoire.max_file_kb", minimum=1, maximum=102400),
    # "Still in repertoire at move N" on the openings page and in the report.
    Field(key="repertoire.check_move", type="int", default=8, group="repertoire",
          label="settings.repertoire.check_move", minimum=1, maximum=100),
    # Opening tree rows with fewer games than this are left out.
    Field(key="openings.tree_min_games", type="int", default=2, group="openings",
          label="settings.openings.tree_min_games", minimum=1, maximum=10000),
    # Rows of "Where you leave it" (most common player exits).
    Field(key="openings.exits_shown", type="int", default=5, group="openings",
          label="settings.openings.exits_shown", minimum=1, maximum=100),
    # Plan notes (B-31): how many key moments a game gets, the win% drop that makes a swing
    # one, and the longest note.
    Field(key="notes.key_moments", type="int", default=3, group="notes", label="settings.notes.key_moments",
          minimum=0, maximum=10),
    Field(key="notes.min_swing_pct", type="int", default=10, group="notes", label="settings.notes.min_swing_pct",
          minimum=1, maximum=100),
    Field(key="notes.max_chars", type="int", default=500, group="notes", label="settings.notes.max_chars",
          minimum=50, maximum=5000),
    Field(key="notes.trend_plies", type="int", default=6, group="notes", label="settings.notes.trend_plies",
          minimum=1, maximum=40),
    # The most arrows and circles the player may draw on one position of the game board (B-35).
    Field(key="notes.max_marks", type="int", default=64, group="notes", label="settings.notes.max_marks",
          minimum=1, maximum=256),
    # The dashboard: how many of the costliest mistake categories its weakness profile shows.
    Field(key="dashboard.top_categories", type="int", default=3, group="dashboard",
          label="settings.dashboard.top_categories", minimum=1, maximum=20),
    # The dashboard's window: its figures cover the games of the last this many days.
    Field(key="dashboard.window_days", type="int", default=90, group="dashboard",
          label="settings.dashboard.window_days", minimum=1, maximum=3650),
    # The dashboard's trend: how many weeks, the current one last.
    Field(key="dashboard.trend_weeks", type="int", default=12, group="dashboard",
          label="settings.dashboard.trend_weeks", minimum=1, maximum=104),
    # The dashboard's recent games: how many of the newest it lists.
    Field(key="dashboard.recent_games", type="int", default=5, group="dashboard",
          label="settings.dashboard.recent_games", minimum=1, maximum=50),
    # The dashboard's tilt figures: a game played at most this many minutes after a lost game follows a loss.
    Field(key="dashboard.tilt_gap_minutes", type="int", default=30, group="dashboard",
          label="settings.dashboard.tilt_gap_minutes", minimum=1, maximum=1440),
    # The mistakes explorer: items per page of its error list.
    Field(key="mistakes.page_size", type="int", default=50, group="mistakes", label="settings.mistakes.page_size",
          minimum=1, maximum=500),
    # The mistakes explorer's material filter: the player is up (or down) in material from this many pawns.
    Field(key="mistakes.material_level_pawns", type="int", default=1, group="mistakes",
          label="settings.mistakes.material_level_pawns", minimum=1, maximum=9),
    # The Endgames page (plan 046): a conversion-by-type bar below this percentage is drawn as weak.
    Field(key="endgames.weak_conversion_pct", type="int", default=55, group="endgames",
          label="settings.endgames.weak_conversion_pct", minimum=0, maximum=100),
    # The weekly report page (plan 049): how many priorities it shows, the weeks the errors per game
    # are averaged over, the weeks of the before/after training windows, and when a change counts as
    # about the same (in % of the before value; for the eval after the opening, in pawns).
    Field(key="report.priorities", type="int", default=3, group="report", label="settings.report.priorities",
          minimum=1, maximum=10),
    Field(key="report.average_weeks", type="int", default=4, group="report", label="settings.report.average_weeks",
          minimum=1, maximum=52),
    Field(key="report.compare_weeks", type="int", default=4, group="report", label="settings.report.compare_weeks",
          minimum=1, maximum=52),
    Field(key="report.same_pct", type="float", default=10, group="report", label="settings.report.same_pct",
          minimum=0, maximum=100),
    Field(key="report.same_eval_pawns", type="float", default=0.1, group="report",
          label="settings.report.same_eval_pawns", minimum=0, maximum=5),
    # Training (plan 043): the Leitner boxes' intervals in days, how close to the best move an answer
    # must be, when a position has one clear solution, which moves become drills, the box caps after
    # hints, the engine lines the drills job asks for, the dashboard's time estimate and the queue length.
    Field(key="training.boxes", type="intlist", default=[1, 3, 7, 21], group="training",
          label="settings.training.boxes", minimum=1, maximum=365),
    Field(key="training.answer_tolerance", type="float", default=10, group="training",
          label="settings.training.answer_tolerance", minimum=0, maximum=50),
    Field(key="training.unique_margin", type="float", default=10, group="training",
          label="settings.training.unique_margin", minimum=0, maximum=50),
    Field(key="training.min_quality", type="choice", default="mistake", group="training",
          label="settings.training.min_quality", choices=("inaccuracy", "mistake", "blunder")),
    Field(key="training.hint_cap_some", type="int", default=2, group="training",
          label="settings.training.hint_cap_some", minimum=1, maximum=10),
    Field(key="training.hint_cap_all", type="int", default=1, group="training",
          label="settings.training.hint_cap_all", minimum=1, maximum=10),
    Field(key="training.drill_multipv", type="int", default=2, group="training",
          label="settings.training.drill_multipv", minimum=2, maximum=5),
    Field(key="training.seconds_per_position", type="int", default=40, group="training",
          label="settings.training.seconds_per_position", minimum=5, maximum=600),
    Field(key="training.queue_size", type="int", default=6, group="training",
          label="settings.training.queue_size", minimum=1, maximum=100),
    Field(key="app.first_run_done", type="bool", default=False, group="app", label="settings.app.first_run_done"),
    Field(key="app.auto_sync_on_start", type="bool", default=True, group="app", label="settings.app.auto_sync_on_start"),
    Field(key="app.start_with_windows", type="bool", default=False, group="app", label="settings.app.start_with_windows"),
    Field(key="app.check_updates", type="bool", default=True, group="app", label="settings.app.check_updates"),
    # The update check (plan 073): the GitHub repository whose latest release is asked for, and the
    # hours between two automatic checks.
    Field(key="app.update_repo", type="str", default="etobod/chess-coach", group="app",
          label="settings.app.update_repo", pattern=r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+"),
    Field(key="app.update_check_hours", type="int", default=24, group="app",
          label="settings.app.update_check_hours", minimum=1, maximum=720),
    # `coach doctor` (plan 073): how long the engine has to answer `uci`.
    Field(key="app.doctor_engine_seconds", type="int", default=10, group="app",
          label="settings.app.doctor_engine_seconds", minimum=1, maximum=120),
    # The launcher (plan 050): how long it waits for a running instance to answer, and for the start
    # lock that another launcher holds while its server starts.
    Field(key="app.instance_timeout_seconds", type="float", default=1.0, group="app",
          label="settings.app.instance_timeout_seconds", minimum=0.1, maximum=10),
    Field(key="app.start_lock_seconds", type="int", default=30, group="app",
          label="settings.app.start_lock_seconds", minimum=1, maximum=300),
    # How long a backup or a reset waits for the other one to finish, also one run in another process
    # (the data lock `data.lock` in the data folder, plan 058).
    Field(key="app.data_lock_seconds", type="int", default=60, group="app",
          label="settings.app.data_lock_seconds", minimum=1, maximum=600),
    # The largest backup a restore accepts, in MB (plan 077): checked on the uploaded zip and on the
    # declared uncompressed size of the entries it reads, so a restore never extracts more.
    Field(key="app.restore_max_mb", type="int", default=500, group="app",
          label="settings.app.restore_max_mb", minimum=1, maximum=4096),
]

# Rarely changed technical fields (B-09): each section shows them in a closed "Advanced" fold.
# `engine.path` stays visible: the engine messages send the player to it.
ADVANCED_KEYS = (
    "ui.port", "ui.poll_seconds",
    "import.request_gap_seconds", "import.retry_wait_seconds", "import.max_retry_after_seconds",
    "import.check_wait_seconds", "import.request_timeout_seconds", "import.max_retries",
    "engine.threads", "engine.hash_mb", "engine.multipv",
    "tablebase.max_pieces",
    "lenses.report_games",
    "jobs.stale_seconds", "jobs.history_size", "jobs.poll_seconds",
    "ai.max_tokens", "ai.reask_count",
    "repertoire.max_file_kb",
    "notes.max_chars", "notes.max_marks",
    "training.drill_multipv",
    "app.first_run_done", "app.update_repo", "app.update_check_hours", "app.doctor_engine_seconds",
    "app.instance_timeout_seconds", "app.start_lock_seconds", "app.data_lock_seconds", "app.restore_max_mb",
)
_unknown_advanced = set(ADVANCED_KEYS) - {f.key for f in FIELDS}
if _unknown_advanced:
    raise RuntimeError(f"advanced keys without a field: {sorted(_unknown_advanced)}")
FIELDS = [replace(f, advanced=True) if f.key in ADVANCED_KEYS else f for f in FIELDS]


class Settings:
    """The current settings: defaults plus the user's valid values."""

    def __init__(self, fields: Iterable[Field] | None = None, folder: Path | None = None):
        self.fields: dict[str, Field] = {}
        for field in FIELDS if fields is None else fields:
            if field.type not in TYPES:
                raise ValueError(f"{field.key}: unknown field type {field.type!r}")
            if field.key in self.fields:
                raise ValueError(f"duplicate field key {field.key!r}")
            field.validate(field.default)
            self.fields[field.key] = field
        self.folder = folder
        self.warnings: list[str] = []
        self._values: dict[str, Any] = {}
        # Keys in the file that no field knows (e.g. written by a newer version): kept on save.
        self._unknown: dict[str, Any] = {}
        # Values in the file a field refused: the default is used, but the value is
        # kept on save until the user sets that key, so it is never lost silently.
        self._invalid: dict[str, Any] = {}
        # Set when the file is still in place but could not be read: saving would
        # replace the user's values with defaults, so save() refuses.
        self._unread: str | None = None

    @property
    def path(self) -> Path:
        return (self.folder or paths.data_dir()) / FILE_NAME

    @classmethod
    def load(cls, fields: Iterable[Field] | None = None, folder: Path | None = None) -> "Settings":
        settings = cls(fields, folder)
        settings._read()
        return settings

    def _read(self) -> None:
        path = self.path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("the file does not hold a JSON object")
        except OSError as exc:
            # Unreadable (locked, no permission, a directory): defaults, the file left as it is.
            self.warnings.append(f"{path.name} could not be read ({exc}); defaults used")
            self._unread = str(exc)
            return
        except (ValueError, UnicodeDecodeError) as exc:
            bad = path.with_name(path.name + BAD_SUFFIX)
            try:
                os.replace(path, bad)
            except OSError as move_error:
                self.warnings.append(
                    f"{path.name} could not be read ({exc}); defaults used, the file could not be moved ({move_error})"
                )
                self._unread = str(exc)
                return
            self.warnings.append(f"{path.name} could not be read ({exc}); defaults used, the file moved to {bad.name}")
            return
        self._take(data)

    @classmethod
    def from_data(
        cls, data: dict, fields: Iterable[Field] | None = None, folder: Path | None = None
    ) -> "Settings":
        """Settings built from a dict of values (e.g. a backup's `settings.json`); never reads the file."""
        settings = cls(fields, folder)
        settings._take(data)
        return settings

    def _take(self, data: dict) -> None:
        """Validate each key of `data`: known valid values, unknown keys and refused values are kept apart."""
        name = self.path.name
        for key, value in data.items():
            field = self.fields.get(key)
            if field is None:
                self._unknown[key] = value
                continue
            try:
                self._values[key] = field.validate(value)
            except SettingsError as exc:
                self._invalid[key] = value
                self.warnings.append(f"{key}: invalid value in {name}, default {field.default!r} used ({exc})")

    def field(self, key: str) -> Field:
        try:
            return self.fields[key]
        except KeyError:
            raise SettingsError(f"unknown setting {key!r}") from None

    def _current(self, key: str, field: Field) -> Any:
        value = self._values[key] if key in self._values else field.validate(field.default)
        # A list is copied, so a caller cannot change the stored value by accident.
        return list(value) if isinstance(value, list) else value

    def get(self, key: str) -> Any:
        return self._current(key, self.field(key))

    def set(self, key: str, value: Any) -> None:
        field = self.field(key)
        self._values[key] = field.validate(value)

    def set_text(self, key: str, text: str) -> None:
        field = self.field(key)
        self._values[key] = field.parse(text)

    def as_dict(self, public: bool = False) -> dict[str, Any]:
        return {
            key: self._current(key, field)
            for key, field in self.fields.items()
            if not (public and field.type == "secret")
        }

    def save(self) -> None:
        """Write the user's values atomically: a temporary file, then a rename."""
        path = self.path
        if self._unread is not None:
            raise SettingsError(f"{path.name} could not be read ({self._unread}); not overwritten")
        path.parent.mkdir(parents=True, exist_ok=True)
        kept = {key: value for key, value in self._invalid.items() if key not in self._values}
        data = {**self._unknown, **kept, **self._values}
        fd, tmp = tempfile.mkstemp(prefix=FILE_NAME + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
