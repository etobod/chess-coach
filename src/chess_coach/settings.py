"""Settings store: one field list, the user's values in `settings.json`.

Every setting is a `Field` with a dotted key, a type, a default, its limits
and a group. The user's values live in `settings.json` in the data folder as a
flat JSON object `{"<dotted key>": value}`; missing keys keep their default.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from chess_coach import paths

FILE_NAME = "settings.json"
BAD_SUFFIX = ".bad"
TYPES = ("int", "float", "bool", "str", "choice", "secret")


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
        elif self.type == "choice":
            if value not in self.choices:
                allowed = ", ".join(map(str, self.choices))
                raise SettingsError(f"{self.key}: expected one of {allowed}, got {value!r}")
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
        else:
            value = text
        return self.validate(value)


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
]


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
        except (ValueError, UnicodeDecodeError) as exc:
            bad = path.with_name(path.name + BAD_SUFFIX)
            os.replace(path, bad)
            self.warnings.append(f"{path.name} could not be read ({exc}); defaults used, the file moved to {bad.name}")
            return
        for key, value in data.items():
            field = self.fields.get(key)
            if field is None:
                self._unknown[key] = value
                continue
            try:
                self._values[key] = field.validate(value)
            except SettingsError as exc:
                self.warnings.append(f"{key}: invalid value in {path.name}, default {field.default!r} used ({exc})")

    def field(self, key: str) -> Field:
        try:
            return self.fields[key]
        except KeyError:
            raise SettingsError(f"unknown setting {key!r}") from None

    def get(self, key: str) -> Any:
        field = self.field(key)
        return self._values.get(key, field.default)

    def set(self, key: str, value: Any) -> None:
        field = self.field(key)
        self._values[key] = field.validate(value)

    def set_text(self, key: str, text: str) -> None:
        field = self.field(key)
        self._values[key] = field.parse(text)

    def as_dict(self, public: bool = False) -> dict[str, Any]:
        return {
            key: self._values.get(key, field.default)
            for key, field in self.fields.items()
            if not (public and field.type == "secret")
        }

    def save(self) -> None:
        """Write the user's values atomically: a temporary file, then a rename."""
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {**self._unknown, **self._values}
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
