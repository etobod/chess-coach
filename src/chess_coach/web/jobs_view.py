"""What the Jobs page and the top-bar progress line show, built from the jobs table."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Callable

import httpx

from chess_coach import jobs, profiles
from chess_coach.settings import Settings

Translate = Callable[..., str]

_URL = re.compile(r"https?://\S+")
# The page a failed job's next step links to, by kind.
NEXT_HREF = {"update_app": "/settings#group-app"}
# The kinds whose running job makes the engine think: the job line shows a spinner for them (D-15).
ENGINE_KINDS = ("analyze", "lenses", "drills")


def _short(message: str) -> str:
    """The worker's error text with each URL cut to its host (the full text stays in `detail_full`)."""

    def host(match: re.Match) -> str:
        try:
            return httpx.URL(match.group(0)).host or match.group(0)
        except httpx.InvalidURL:
            return match.group(0)

    return _URL.sub(host, message)


def _local(text: str | None) -> dt.datetime | None:
    """A UTC time of the jobs table (`datetime('now')`) in local time."""
    if not text:
        return None
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone()


def _duration(start: str | None, end: str | None) -> str:
    begun, ended = _local(start), _local(end)
    if begun is None or ended is None:
        return ""
    seconds = max(0, int((ended - begun).total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _title(job: dict[str, Any], by_id: dict[int, profiles.Profile], t: Translate) -> str:
    if job["kind"] in ("setup_engine", "lenses", "explain", "drills", "update_app"):
        # Not tied to one account.
        return t(f"jobs.kind.{job['kind']}")
    profile = by_id.get(job["params"].get("profile_id"))
    account = (f"{profile.username} · {t(f'source.{profile.source}')}" if profile is not None
               else t("jobs.account_gone"))
    return t(f"jobs.kind.{job['kind']}", account=account)


def _result(job: dict[str, Any], t: Translate) -> str:
    if job["state"] == "failed":
        # The worker's own error text is English and technical: it follows in `detail`.
        return t("jobs.result.failed") if job["message"] else t("jobs.result.failed_unknown")
    stats = job["stats"] or {}
    if job["state"] != "done":
        return ""
    if job["kind"] == "sync":
        return t("jobs.result.sync", new=stats.get("new", 0))
    if job["kind"] == "analyze":
        speed = stats.get("seconds_per_position")
        if speed is None:
            return t("jobs.result.analyze", games=stats.get("games", 0))
        return t("jobs.result.analyze_speed", games=stats.get("games", 0), seconds=f"{speed:.2f}")
    if job["kind"] == "lenses":
        return t("jobs.result.lenses", games=stats.get("games", 0), mistakes=stats.get("mistakes", 0))
    if job["kind"] == "drills":
        return t("jobs.result.drills", added=stats.get("added", 0), candidates=stats.get("candidates", 0))
    if job["kind"] == "explain":
        if stats.get("stopped") == "no_key":
            return t("jobs.result.explain_no_key")
        key = "jobs.result.explain_budget" if stats.get("stopped") == "budget" else "jobs.result.explain"
        # Jobs from before the ideas were written ahead have no `ideas` count.
        line = t(key, written=stats.get("written", 0), ideas=stats.get("ideas", 0), cost=f"{float(stats.get('cost_usd') or 0):.2f}")
        reviewed = int(stats.get("reviewed") or 0)
        return f"{line} · {t('jobs.result.reviewed', reviewed=reviewed)}" if reviewed > 0 else line
    if job["kind"] == "update_app":
        return t("jobs.result.update_app", version=stats.get("version", ""))
    return t("jobs.result.setup_engine")


def next_step(job: dict[str, Any], t: Translate) -> str:
    """The advice for a failed job, by its cause (`jobs.failure_cause`); older jobs without one get the general line."""
    if job["kind"] == "update_app":
        # Its next step is in Settings › App ("Check now", then "Update"), never the engine download.
        return t("jobs.next.update_app", settings=t("nav.settings"), app_group=t("settings.group.app"),
                 check=t("settings.update.check"), update=t("settings.update.update"))
    cause = (job["stats"] or {}).get("cause")
    if cause not in jobs.FAILURE_CAUSES:
        cause = "other"
    if job["kind"] == "explain" and cause != "ai_auth":
        # No button runs it again: the next analysis queues it, and its settings are the AI group.
        cause = "explain"
    # Sync and analysis run again with the one Update button of the Games and Jobs pages.
    retry = {"sync": "games.update", "analyze": "games.update",
             "lenses": "jobs.lenses_now"}.get(job["kind"], "jobs.engine.download")
    return t(f"jobs.next.{cause}", retry=t(retry), engine=t("jobs.engine.download"),
             analyze=t("games.update"), settings=t("nav.settings"),
             import_group=t("settings.group.import"), accounts=t("settings.group.accounts"),
             engine_group=t("settings.group.engine"), engine_path=t("settings.engine.path"),
             ai_group=t("settings.group.ai"))


def _item(job: dict[str, Any], by_id: dict[int, profiles.Profile], t: Translate) -> dict[str, Any]:
    done, total = job["done"] or 0, job["total"] or 0
    started = _local(job["started_at"])
    failed_text = (job["message"] or "") if job["state"] == "failed" else ""
    return {
        "id": job["id"],
        "kind": job["kind"],
        "state": job["state"],
        "state_label": t(f"job.state.{job['state']}"),
        "title": _title(job, by_id, t),
        "done": done,
        "total": total,
        "percent": round(100 * done / total) if total else 0,
        # What the running job does, in the UI language (the worker's own message is English).
        "message": t(f"jobs.running.{job['kind']}") if job["state"] == "running" else "",
        # The worker's English error text of a failed job: short under its result, whole on request.
        "detail": _short(failed_text),
        "detail_full": failed_text if _short(failed_text) != failed_text else "",
        # What the player can do about a failed job, in the UI language.
        "next_step": next_step(job, t) if job["state"] == "failed" else "",
        # Where the next step is done, when it is a page of its own (a failed app update: Settings › App).
        "next_href": NEXT_HREF.get(job["kind"], "") if job["state"] == "failed" else "",
        "cancelling": bool(job.get("cancel_requested")),
        "started": started.strftime("%Y-%m-%d %H:%M") if started else "",
        "duration": _duration(job["started_at"], job["finished_at"]),
        "result": _result(job, t),
    }


def view(settings: Settings, t: Translate) -> dict[str, Any]:
    """The running job, the queue and the history, ready for the templates."""
    snap = jobs.snapshot(settings=settings)
    by_id = {p.id: p for p in profiles.list_profiles()}
    active = None if snap["active"] is None else _item(snap["active"], by_id, t)
    queued = [_item(job, by_id, t) for job in snap["queued"]]
    thinking = active is not None and active["state"] == "running" and active["kind"] in ENGINE_KINDS
    # The job line's poll sends `signature` back; a change of `shape` (another job, kind, state or spinner)
    # redraws the whole line, any other change only its text and bar.
    if active is None:
        shape = "-.-.-.0"
        progress = "0.0"
    else:
        shape = f"{active['id']}.{active['kind']}.{active['state']}.{1 if thinking else 0}"
        progress = f"{active['done']}.{active['total']}"
    return {
        "active": active,
        "queued": queued,
        "history": [_item(job, by_id, t) for job in snap["history"]],
        # Poll while there is work; a page with nothing to wait for stays still.
        "working": active is not None or bool(queued),
        # A running job of an engine kind: the job line shows the spinner.
        "thinking": thinking,
        "poll_seconds": settings.get("ui.poll_seconds"),
        "shape": shape,
        "signature": f"{shape}.{progress}.{len(queued)}",
    }
