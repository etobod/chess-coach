"""The settings page: every field of the field list, grouped, through one widget per type (B-18).

A group is saved as a whole: every value is checked first and nothing is stored
when one is refused. A secret input left empty keeps the stored value.
"""

from __future__ import annotations

import math
import sys
from typing import Any, Callable, Mapping

from datetime import datetime, timezone

from chess_coach import __version__, db, jobs, repertoire, resources, updates, winpct
from chess_coach.ai import models as ai_models
from chess_coach.ai import spend
from chess_coach.settings import FIELDS, Field, Settings, SettingsError

# The settings page's headings in page order, each with its sections (ids without "group-", B-08).
# `accounts` and `data` are page sections without settings fields.
HEADINGS = (
    ("general", ("ui", "app")),
    ("accounts", ("accounts", "profiles", "import")),
    ("analysis", ("engine", "tablebase", "thresholds", "lenses", "jobs")),
    ("ai", ("ai", "notes")),
    ("pages", ("dashboard", "games", "mistakes", "openings", "repertoire", "endgames", "training", "report")),
    ("data", ("data",)),
)
PAGE_SECTIONS = ("accounts", "data")
GROUP_ORDER = tuple(name for _, names in HEADINGS for name in names if name not in PAGE_SECTIONS)
_unplaced = {field.group for field in FIELDS} - set(GROUP_ORDER)
if _unplaced:
    raise RuntimeError(f"settings groups without a heading in HEADINGS: {sorted(_unplaced)}")


def headings(sections: list[dict[str, Any]], t: Callable[..., str]) -> list[dict[str, Any]]:
    """The page's sections under their headings, in heading order; a section no heading names
    goes under the last one that holds a section, so it still shows."""
    by_id = {section["id"]: section for section in sections}
    result = []
    for key, names in HEADINGS:
        held = [by_id.pop(f"group-{name}") for name in names if f"group-{name}" in by_id]
        if held:
            result.append({"key": key, "id": f"heading-{key}", "title": t(f"settings.heading.{key}"),
                           "sections": held})
    if by_id and result:
        result[-1]["sections"].extend(by_id.values())
    return result
# Choices up to this many show as a segmented control, more as a select.
SEGMENTED_MAX = 4
# Choices shown as a select whatever their count: their labels are too long for a segment.
SELECT_ALWAYS = {"ai.model"}
# Choices whose labels are proper names, the same in every language.
NAMED_CHOICES = {"ui.language": {"en": "English", "pl": "Polski"},
                 "ai.model": {model.id: model.label for model in ai_models.load()}}

Translate = Callable[..., str]


def groups(settings: Settings) -> list[str]:
    present = []
    for field in settings.fields.values():
        if field.group not in present:
            present.append(field.group)
    known = [group for group in GROUP_ORDER if group in present]
    return known + [group for group in present if group not in known]


def _text(field: Field, value: Any) -> str:
    if field.type == "float":
        # str() keeps every digit, so saving another field never rounds this one;
        # a whole number is shown without ".0" (a browser would show "1,0" in some locales).
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return str(value)
    if field.type == "intlist" and isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return str(value)


def _choice_label(field: Field, value: Any, t: Translate) -> str:
    if field.key == "ai.model":
        model = ai_models.get(str(value))
        return t("settings.ai.model_option", label=model.label, input=f"{model.input_usd_per_mtok:.2f}",
                 output=f"{model.output_usd_per_mtok:.2f}")
    named = NAMED_CHOICES.get(field.key)
    if named:
        return named[str(value)]
    return t(f"choice.{field.key}.{value}")


def _widget(field: Field) -> str:
    if field.key == "profiles.current":
        return "profile"
    return {
        "int": "number",
        "float": "number",
        "bool": "toggle",
        "str": "text",
        "intlist": "text",
        "secret": "secret",
        "multichoice": "checks",
        "choice": "segmented" if len(field.choices) <= SEGMENTED_MAX and field.key not in SELECT_ALWAYS
        else "select",
    }[field.type]


def _label_key(field: Field) -> str:
    """The field's label key; start at login is named after Windows only on Windows."""
    if field.key == "app.start_with_windows" and sys.platform != "win32":
        return "settings.app.start_at_login"
    return field.label


def field_view(field: Field, value: Any, t: Translate, *, error: str | None = None,
               profile_keys: list[tuple[str, str]] = (), is_set: bool = False) -> dict[str, Any]:
    """What the `settings_field` macro needs for one field; `value` is stored or as submitted."""
    view: dict[str, Any] = {
        "key": field.key,
        "id": "set-" + field.key.replace(".", "-"),
        "label": t(_label_key(field)),
        "widget": _widget(field),
        "error": error,
    }
    widget = view["widget"]
    if widget == "number":
        view.update(value=_text(field, value) if not isinstance(value, str) else value,
                    min=None if field.minimum is None else _text(field, field.minimum),
                    max=None if field.maximum is None else _text(field, field.maximum),
                    step="1" if field.type == "int" else "any")
    elif widget == "toggle":
        view["checked"] = bool(value)
    elif widget in ("segmented", "select"):
        view["options"] = [{"value": str(c), "label": _choice_label(field, c, t), "selected": str(c) == str(value)}
                           for c in field.choices]
    elif widget == "checks":
        chosen = {str(v) for v in value}
        view["options"] = [{"value": str(c), "label": _choice_label(field, c, t), "selected": str(c) in chosen}
                           for c in field.choices]
    elif widget == "profile":
        view["options"] = [{"value": "", "label": t("settings.profile.first"), "selected": value == ""}] + [
            {"value": key, "label": label, "selected": key == value} for key, label in profile_keys]
    elif widget == "secret":
        view["is_set"] = is_set
    else:
        view["value"] = _text(field, value) if field.type == "intlist" else value
    return view


def win_formula() -> dict[str, str]:
    """The fixed win% formula of D-03, shown read-only with its constant."""
    return {"formula": "win% = 50 + 50 · (2 / (1 + e^(−k · cp)) − 1)", "constant": f"k = {winpct._K}"}


def group_view(settings: Settings, group: str, t: Translate, *, submitted: Mapping[str, Any] | None = None,
               errors: Mapping[str, str] | None = None, profile_keys: list[tuple[str, str]] = (),
               saved: bool = False, repertoire_notes: Mapping[str, tuple[str, str]] | None = None,
               update_error: str | None = None) -> dict[str, Any]:
    """One section of the settings page; `update_error` is the App group's refused update action."""
    errors = errors or {}
    fields = []
    advanced_fields = []
    for field in settings.fields.values():
        if field.group != group:
            continue
        stored = settings.get(field.key)
        value = submitted[field.key] if submitted is not None and field.key in submitted else stored
        if field.type == "secret":
            value = ""
        (advanced_fields if field.advanced else fields).append(
            field_view(field, value, t, error=errors.get(field.key), profile_keys=profile_keys,
                       is_set=field.type == "secret" and bool(stored)))
    view = {"name": group, "id": f"group-{group}", "title": t(f"settings.group.{group}"),
            "fields": fields, "advanced_fields": advanced_fields,
            # A field refused on save shows its fold open.
            "advanced_open": any(f["error"] for f in advanced_fields),
            "saved": saved, "failed": bool(errors)}
    if group == "thresholds":
        view["win_formula"] = win_formula()
    if group == "ai":
        view["month_spend"] = month_spend_line(settings, t)
    if group == "repertoire":
        # The file rows are rendered with the group whatever was posted, so every answer holds them.
        view["repertoire"] = repertoire_rows(t, repertoire_notes)
    if group == "app":
        view["update"] = update_view(update_error, int(settings.get("ui.poll_seconds")))
    return view


# The upgrade command of a pip/uv install, as the README's "Updating" section gives it.
UPGRADE_COMMAND = "uv tool upgrade chess-coach"


def update_view(error: str | None = None, poll_seconds: int = 2) -> dict[str, Any]:
    """The Version row of the App group (plan 073): the version, the last check's result and what can be done.

    `status` is `never` (no check stored), `current` or `available`; `job` is the queued or running
    `update_app` job (`state`, `done`, `total`, `percent`), when there is one; `downloadable`: the release has
    the installer and SHA256SUMS assets; `failed`: the message of the last `update_app` job when it failed
    downloading the latest version found (only while "Update" can be offered); `error` is a refused action;
    `poll_seconds` is how often the section reloads itself (GET /settings/app/status) while the job runs.
    """
    stored = updates.state()
    found = updates.result(stored)
    status = "never" if not found["checked_at"] else "available" if found["available"] else "current"
    active = jobs.active("update_app")
    job = None
    if active is not None:
        done, total = int(active["done"] or 0), int(active["total"] or 0)
        job = {"state": active["state"], "done": done, "total": total,
               "percent": min(100, round(100 * done / total)) if total > 0 else None}
    frozen = resources.frozen()
    # Not while a download runs: hashing the file would hold it open while the job replaces it (Windows).
    installer_ready = frozen and job is None and updates.verified_installer() is not None
    failed = None
    downloadable = updates.downloadable(stored)
    # Only where "Update" is the offered action: the Windows app, nothing running, no installer ready.
    if frozen and job is None and status == "available" and downloadable and not installer_ready:
        newest = jobs.last("update_app")
        if (newest is not None and newest["state"] == "failed"
                and (newest["params"] or {}).get("version") == found["latest"]):
            failed = newest["message"] or ""
    return {"version": __version__, "status": status, "latest": found["latest"], "frozen": frozen, "job": job,
            "installer_ready": installer_ready,
            "downloadable": downloadable, "failed": failed,
            "upgrade_command": UPGRADE_COMMAND, "error": error, "poll_seconds": poll_seconds}


# The downloads of the Exports block, in the order shown; each posts to /data/export/<kind>.
EXPORT_KINDS = ("anki", "pgn", "csv", "json")


def data_view(current_account: Mapping[str, str] | None, t: Translate) -> dict[str, Any]:
    """The Data group: backup and reset, then the exports of `current_account` (`key`, `username`,
    `source_label`), or the add-an-account text when it is None."""
    return {"kind": "data", "id": "group-data", "title": t("settings.data.title"),
            "data": {"account": dict(current_account) if current_account else None,
                     "exports": list(EXPORT_KINDS)}}


def _error(field: Field, raw: Any, t: Translate) -> str:
    """The field's error in the page's language."""
    if field.type in ("int", "float"):
        try:
            number = int(str(raw).strip()) if field.type == "int" else float(str(raw).strip())
        except ValueError:
            return t("settings.error.whole_number" if field.type == "int" else "settings.error.number")
        if field.type == "float" and not math.isfinite(number):
            return t("settings.error.number")
        return t("settings.error.range", minimum=_text(field, field.minimum), maximum=_text(field, field.maximum))
    if field.type == "multichoice":
        return t("settings.error.pick_one")
    if field.type == "intlist":
        return t("settings.error.increasing_list", minimum=_text(field, field.minimum),
                 maximum=_text(field, field.maximum))
    if field.key == "app.update_repo":
        return t("settings.error.update_repo")
    return t("settings.error.choice")


def save_group(settings: Settings, group: str, form: Any, t: Translate,
               valid_profiles: set[str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Apply the posted group to `settings` (not saved): (submitted values, errors by key).

    `form` is the posted form (`getlist` for multichoice). A checkbox not sent is off;
    an empty secret is left as it is.
    """
    submitted: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for field in settings.fields.values():
        if field.group != group:
            continue
        key = field.key
        if field.type == "bool":
            value: Any = form.get(key) in ("true", "on", "1")
            submitted[key] = value
            settings.set(key, value)
            continue
        if field.type == "multichoice":
            chosen = [str(v) for v in form.getlist(key)]
            submitted[key] = chosen
            try:
                settings.set(key, chosen)
            except SettingsError:
                errors[key] = _error(field, chosen, t)
            continue
        raw = form.get(key)
        if raw is None:
            continue  # not on the form: left as it is
        raw = str(raw)
        if field.type == "secret":
            if raw:
                settings.set(key, raw)
            continue
        submitted[key] = raw
        if key == "profiles.current" and raw and raw not in valid_profiles:
            errors[key] = t("settings.error.choice")
            continue
        try:
            settings.set_text(key, raw)
        except SettingsError:
            errors[key] = _error(field, raw, t)
    return submitted, errors


def month_spend_line(settings: Settings, t: Translate) -> str:
    """This calendar month's spend on Claude calls against the monthly budget."""
    conn = db.connect()
    try:
        used = spend.month_spend(conn, datetime.now(timezone.utc))
    finally:
        conn.close()
    return t("settings.ai.month_spend", spend=f"{used:.2f}",
             budget=f"{float(settings.get('ai.monthly_budget_usd')):.2f}")


def budget_bar(settings: Settings) -> dict[str, str] | None:
    """The top bar of every page once this month's spend reaches the budget (D-14): the action
    (`info` or `stop`) and both amounts in the month-spend line's format; None for no bar."""
    conn = db.connect()
    try:
        state = spend.budget_state(conn, settings, datetime.now(timezone.utc))
    finally:
        conn.close()
    if state is None:
        return None
    return {"action": state["action"], "spent": f"{state['spent']:.2f}", "budget": f"{state['budget']:.2f}"}


def repertoire_rows(t: Translate, notes: Mapping[str, tuple[str, str]] | None = None) -> list[dict[str, Any]]:
    """The White and Black file rows of the Repertoire section.

    `notes` maps a colour to ("saved" or "error", text) after an upload or a removal.
    """
    notes = notes or {}
    rows = []
    for color in repertoire.COLORS:
        stored = repertoire.info(color)
        if stored is None:
            status = t("settings.repertoire.no_file")
        elif stored["error"]:
            status = t("settings.repertoire.unreadable", error=stored["error"])
        else:
            status = t("settings.repertoire.stored", lines=stored["lines"],
                       date=stored["updated"].strftime("%Y-%m-%d"))
        kind, text = notes.get(color, (None, None))
        rows.append({"color": color, "id": f"repertoire-{color}", "label": t(f"settings.repertoire.{color}"),
                     "status": status, "has_file": stored is not None,
                     "saved": text if kind == "saved" else None, "error": text if kind == "error" else None})
    return rows
