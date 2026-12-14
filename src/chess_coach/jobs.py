"""Background jobs: one worker thread runs queued jobs in order.

A job is claimed atomically (`state='queued'` → `running` with this process
as its owner), so a job another process holds is never run twice. Jobs report
progress through a callback that refreshes `done`, `total`, `message` and the
heartbeat; `cancel` marks a job and its next progress call raises `Cancelled`.
At start a `running` job goes back to the queue only when its owner process is
gone or its heartbeat is older than `jobs.stale_seconds`.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sqlite3
import sys
import threading
from typing import Any, Callable

import chess

from chess_coach import db as db_module
from chess_coach import drills, notes
from chess_coach.ai import explain, review, spend
from chess_coach.ai.client import AiError, ClaudeClient
from chess_coach.analysis import analyze_pending
import httpx

from chess_coach.engine.evaluate import EngineFailed, EngineMissing, Evaluator
from chess_coach.lenses import dictionary
from chess_coach.lenses.facts import build_facts
from chess_coach.lenses.key_moments import key_moments
from chess_coach.lenses.run import run_lenses
from chess_coach.engine.setup import EngineAssetMissing, EngineDownloadError, find_engine, install_stockfish
from chess_coach.settings import Settings
from chess_coach.sources.common import ContactMissing
from chess_coach.sources.http import HttpError, PoliteClient, RateLimited, SourceBusy
from chess_coach.sync import AccountNotFound, sync_profile

logger = logging.getLogger(__name__)

KINDS = ("sync", "analyze", "setup_engine", "lenses", "explain", "drills", "update_app")
FINISHED = ("done", "failed", "cancelled")
COLUMNS = (
    "id", "kind", "params_json", "state", "done", "total", "message", "stats_json",
    "owner_pid", "heartbeat_at", "created_at", "started_at", "finished_at", "cancel_requested",
)

Progress = Callable[..., None]

# Heartbeats per `jobs.stale_seconds`: a ratio of two settings, so a missed beat or two
# never makes a live job look stale.
BEATS_PER_STALE_PERIOD = 3


class Cancelled(Exception):
    """The job was cancelled; raised from its progress callback."""


class JobBusy(RuntimeError):
    """The job is not queued: another process holds it, or it has finished."""


class _Stopping(Exception):
    """The worker is stopping; the job goes back to the queue."""


# ------------------------------------------------------------------ the table


def _job_dict(row: tuple) -> dict[str, Any]:
    job = dict(zip(COLUMNS, row))
    job["params"] = json.loads(job.pop("params_json") or "{}")
    stats = job.pop("stats_json")
    job["stats"] = json.loads(stats) if stats else None
    return job


def _get(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return None if row is None else _job_dict(row)


def get_many(job_ids: list[int], conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """The jobs of `job_ids`, in that order; ids that are not in the table are left out."""
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        found = (_get(conn, int(job_id)) for job_id in job_ids)
        return [job for job in found if job is not None]
    finally:
        if own:
            conn.close()


def _parse_time(text: str | None) -> dt.datetime | None:
    if not text:
        return None
    try:
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)


def _process_alive(pid: int | None) -> bool:
    if pid is None:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        process_query_limited_information = 0x1000
        error_access_denied = 5
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return ctypes.get_last_error() == error_access_denied
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def requeue_stale(conn: sqlite3.Connection, settings: Settings) -> list[int]:
    """Put back in the queue the `running` jobs whose owner is gone or whose heartbeat is stale."""
    limit = dt.timedelta(seconds=int(settings.get("jobs.stale_seconds")))
    now = dt.datetime.now(dt.timezone.utc)
    requeued = []
    rows = conn.execute(
        "SELECT id, owner_pid, heartbeat_at, started_at FROM jobs WHERE state = 'running'"
    ).fetchall()
    for job_id, owner_pid, heartbeat_at, started_at in rows:
        beat = _parse_time(heartbeat_at) or _parse_time(started_at)
        stale = beat is None or now - beat > limit
        if _process_alive(owner_pid) and not stale:
            continue
        cursor = conn.execute(
            "UPDATE jobs SET state = 'queued', owner_pid = NULL WHERE id = ? AND state = 'running'"
            " AND owner_pid IS ?",
            (job_id, owner_pid),
        )
        if cursor.rowcount:
            requeued.append(job_id)
    conn.commit()
    return requeued


def beat_interval(settings: Settings) -> float:
    """Seconds between heartbeats: well inside `jobs.stale_seconds`, so a live job never looks stale."""
    stale = int(settings.get("jobs.stale_seconds"))
    return min(float(settings.get("jobs.poll_seconds")), stale / BEATS_PER_STALE_PERIOD)


def _claim(conn: sqlite3.Connection, job_id: int) -> bool:
    # Never while a job of the same kind and profile runs (a cancelled one finishing its
    # work, say), and never two syncs at once, of any profile: PubAPI requests go one after
    # another, never in parallel (CLAUDE.md Limits).
    cursor = conn.execute(
        "UPDATE jobs SET state = 'running', owner_pid = ?, heartbeat_at = datetime('now'),"
        " started_at = COALESCE(started_at, datetime('now')) WHERE id = ? AND state = 'queued'"
        " AND NOT EXISTS (SELECT 1 FROM jobs AS other WHERE other.state = 'running'"
        " AND other.kind = jobs.kind AND other.id != jobs.id"
        " AND (jobs.kind = 'sync'"
        " OR json_extract(other.params_json, '$.profile_id') IS json_extract(jobs.params_json, '$.profile_id')))",
        (os.getpid(), job_id),
    )
    conn.commit()
    return cursor.rowcount == 1


# --------------------------------------------------------------- public calls


def queue(kind: str, params: dict[str, Any] | None = None, conn: sqlite3.Connection | None = None) -> int:
    """Queue a job; a queued or running job of the same kind and params is returned instead."""
    return queue_new(kind, params, conn)[0]


def queue_new(
    kind: str, params: dict[str, Any] | None = None, conn: sqlite3.Connection | None = None,
    after_id: int | None = None,
) -> tuple[int, bool]:
    """As `queue`, and whether this call created the job (False: an existing one was returned).

    `after_id`: only a job queued after that one is the same work, as an analysis that must follow a
    sync; an older one chose its input before the sync ran.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    params = dict(params or {})
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # A running `lenses`, `explain` or `drills` job read the settings (or its candidates) when it was
        # claimed: a change during the run needs a second run, so only a queued one is the same work.
        states = "('queued')" if kind in ("lenses", "explain", "drills") else "('queued', 'running')"
        for job_id, params_json in conn.execute(
            f"SELECT id, params_json FROM jobs WHERE kind = ? AND state IN {states}"
            " AND cancel_requested = 0 AND id > ? ORDER BY id",
            (kind, after_id or 0),
        ).fetchall():
            existing = json.loads(params_json or "{}")
            # Only the same work is a duplicate: `analyze --last 1` is not a queued full analysis.
            if existing == params:
                conn.rollback()
                return job_id, False
        cursor = conn.execute(
            "INSERT INTO jobs (kind, params_json) VALUES (?, ?)", (kind, json.dumps(params))
        )
        conn.commit()
        job_id = cursor.lastrowid
    finally:
        if own:
            conn.close()
    wake = _wake
    if wake is not None:
        wake.set()
    return job_id, True


# Settings groups whose change alters the mistake categories without the engine.
LENSES_GROUPS = ("thresholds", "lenses")


def lenses_values(settings: Settings) -> dict[str, Any]:
    """The values of the settings the lenses read: a change of any of them queues a `lenses` job."""
    return {key: settings.get(key) for key, field in settings.fields.items() if field.group in LENSES_GROUPS}


def queue_lenses_if_changed(before: dict[str, Any], settings: Settings,
                            conn: sqlite3.Connection | None = None) -> int | None:
    """Queue a `lenses` job when a lenses setting differs from `before`; the job id, or None."""
    if lenses_values(settings) == before:
        return None
    return queue("lenses", {}, conn)


# Settings outside the `ai` group that change an explanation's or a note review's input hash: the
# language, and every `notes.*` setting (each can change a review's key moment kind or trend).
EXPLAIN_KEYS = ("ui.language", "notes.key_moments", "notes.min_swing_pct", "notes.max_chars", "notes.trend_plies")


def explain_values(settings: Settings) -> dict[str, Any]:
    """The values of the settings an explanation depends on: a change of any of them queues an `explain` job."""
    return {key: settings.get(key) for key, field in settings.fields.items()
            if field.group == "ai" or key in EXPLAIN_KEYS}


def queue_explain(conn: sqlite3.Connection | None = None) -> int | None:
    """Queue one `explain` job when a key is set; the job id, or None (no key, or a busy database)."""
    if not Settings.load().get("ai.api_key"):
        return None
    try:
        return queue("explain", {}, conn)
    except sqlite3.Error:
        logger.exception("could not queue the explain job")
        return None


def queue_explain_if_changed(before: dict[str, Any], settings: Settings,
                             conn: sqlite3.Connection | None = None) -> int | None:
    """Queue an `explain` job when a setting the explanations read differs from `before`; the job id, or None.

    A new key, a raised budget, another model or language leaves the analysed games' mistakes
    without a stored explanation for the current hash: this explains them without a new analysis.
    """
    if explain_values(settings) == before:
        return None
    return queue_explain(conn)


def queued_ids(kind: str, conn: sqlite3.Connection | None = None) -> list[int]:
    """The ids of the queued jobs of `kind`, oldest first."""
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        return [row[0] for row in conn.execute(
            "SELECT id FROM jobs WHERE kind = ? AND state = 'queued' AND cancel_requested = 0 ORDER BY id", (kind,))]
    finally:
        if own:
            conn.close()


def active(kind: str, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    """The oldest queued or running job of `kind`, or None.

    A running job being cancelled counts: it runs on until its next progress call (a download
    may still be replacing its file), so nothing may start beside it.
    """
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        row = conn.execute(
            f"SELECT {', '.join(COLUMNS)} FROM jobs WHERE kind = ? AND state IN ('queued', 'running')"
            " ORDER BY id LIMIT 1", (kind,)).fetchone()
        return None if row is None else _job_dict(row)
    finally:
        if own:
            conn.close()


def last(kind: str, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    """The newest job of `kind` in any state, or None."""
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        row = conn.execute(
            f"SELECT {', '.join(COLUMNS)} FROM jobs WHERE kind = ? ORDER BY id DESC LIMIT 1", (kind,)).fetchone()
        return None if row is None else _job_dict(row)
    finally:
        if own:
            conn.close()


def cancel(job_id: int, conn: sqlite3.Connection | None = None) -> None:
    """A queued job is cancelled at once; a running one stops at its next progress call."""
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        conn.execute(
            "UPDATE jobs SET state = 'cancelled', finished_at = datetime('now') WHERE id = ? AND state = 'queued'",
            (job_id,),
        )
        conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND state = 'running'", (job_id,))
        conn.commit()
    finally:
        if own:
            conn.close()


def _profile_jobs(profile_id: int, states: tuple[str, ...], conn: sqlite3.Connection) -> list[int]:
    marks = ", ".join("?" for _ in states)
    rows = conn.execute(f"SELECT id, params_json FROM jobs WHERE state IN ({marks})", states).fetchall()
    return [job_id for job_id, params_json in rows
            if json.loads(params_json or "{}").get("profile_id") == profile_id]


def running_for_profile(profile_id: int, conn: sqlite3.Connection | None = None) -> bool:
    """Whether a job of the profile is running now."""
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        return bool(_profile_jobs(profile_id, ("running",), conn))
    finally:
        if own:
            conn.close()


def profile_jobs(profile_id: int, kinds: tuple[str, ...] = ("sync", "analyze"),
                 conn: sqlite3.Connection | None = None) -> list[int]:
    """The ids, oldest first, of the queued or running jobs of one of `kinds` for the profile, any params."""
    if not kinds:
        return []
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        marks = ", ".join("?" for _ in kinds)
        rows = conn.execute(
            f"SELECT id, params_json FROM jobs WHERE kind IN ({marks}) AND state IN ('queued', 'running')"
            " ORDER BY id", tuple(kinds)).fetchall()
        return [job_id for job_id, params_json in rows
                if json.loads(params_json or "{}").get("profile_id") == profile_id]
    finally:
        if own:
            conn.close()


def profile_busy(profile_id: int, kinds: tuple[str, ...] = ("sync", "analyze"),
                 conn: sqlite3.Connection | None = None) -> bool:
    """Whether a job of one of `kinds` for the profile is queued or running, with any params.

    The Games page's Update button and live list use it: the profile's `explain`, `drills` and
    `lenses` jobs do not count by default.
    """
    return bool(profile_jobs(profile_id, kinds, conn))


def withdraw_for_profile(profile_id: int, conn: sqlite3.Connection | None = None,
                         then: Callable[[], None] | None = None) -> bool:
    """Cancel the profile's queued jobs unless one of its jobs runs; False (nothing done) when one runs.

    One write transaction with `then` (the removal of the profile): a worker's claim or a
    new job, which need the write lock too, come before it or after it, never between the
    check, the cancel and the removal. When `then` raises, nothing is cancelled.
    """
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _profile_jobs(profile_id, ("running",), conn):
                conn.rollback()
                return False
            for job_id in _profile_jobs(profile_id, ("queued",), conn):
                conn.execute(
                    "UPDATE jobs SET state = 'cancelled', finished_at = datetime('now') WHERE id = ? AND state = 'queued'",
                    (job_id,),
                )
            if then is not None:
                then()
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise
    finally:
        if own:
            conn.close()


def snapshot(conn: sqlite3.Connection | None = None, settings: Settings | None = None) -> dict[str, Any]:
    """The active job (or None), the queued ones and the last `jobs.history_size` finished ones."""
    own = conn is None
    conn = conn if conn is not None else db_module.connect()
    try:
        settings = settings if settings is not None else Settings.load()
        columns = ", ".join(COLUMNS)
        active = conn.execute(
            f"SELECT {columns} FROM jobs WHERE state = 'running' ORDER BY id LIMIT 1"
        ).fetchone()
        queued = conn.execute(f"SELECT {columns} FROM jobs WHERE state = 'queued' ORDER BY id").fetchall()
        history = conn.execute(
            f"SELECT {columns} FROM jobs WHERE state IN ('done', 'failed', 'cancelled')"
            " ORDER BY finished_at DESC, id DESC LIMIT ?",
            (int(settings.get("jobs.history_size")),),
        ).fetchall()
        return {
            "active": None if active is None else _job_dict(active),
            "queued": [_job_dict(row) for row in queued],
            "history": [_job_dict(row) for row in history],
        }
    finally:
        if own:
            conn.close()


# ------------------------------------------------------------------- running


def _run_analyze(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    client = PoliteClient(settings, conn)
    evaluator = Evaluator(settings, conn, client=client)
    try:
        result = analyze_pending(
            int(params["profile_id"]), last=params.get("last"), evaluator=evaluator,
            settings=settings, db=conn, progress=progress,
        )
    finally:
        evaluator.close()
        client.close()
    positions = evaluator.engine_positions
    return {
        "games": result.games,
        "blunders": result.blunders,
        "mistakes": result.mistakes,
        "inaccuracies": result.inaccuracies,
        "failed_games": result.failed,
        # Only positions the engine itself evaluated: cache and tablebase hits are left out (B-28).
        "engine_positions": positions,
        "seconds_per_position": evaluator.engine_seconds / positions if positions else None,
    }


def _run_sync(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    progress(0, 1, "importing")
    client = PoliteClient(settings, conn)
    # Before each request and after each wait: a cancel or a stop interrupts the import there.
    client.checkpoint = lambda: progress(0, 1, None)
    client.checkpoint_seconds = float(settings.get("jobs.poll_seconds"))
    try:
        result = sync_profile(int(params["profile_id"]), conn=conn, client=client, settings=settings)
    finally:
        client.close()
    # No progress call after the import: a cancel arriving now must not turn a finished
    # import into `cancelled` (`_finish` sets done to total).
    return {
        "new": result.new,
        "skipped": result.skipped,
        "failed": result.failed,
        "missing_fields": dict(result.missing_fields),
    }


def _run_setup_engine(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    client = PoliteClient(settings, conn)
    try:
        path = install_stockfish(client, progress=lambda done, total: progress(done, total, "downloading"))
    finally:
        client.close()
    return {"path": str(path)}


def _run_update_app(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    """Download and verify the newer release's installer (the frozen Windows build only).

    The job downloads the version it was queued for: when a check has since found another release,
    it is refused, so its `version` param always names what it tried to download.
    """
    from chess_coach import updates

    return updates.download_installer(settings, progress=lambda done, total: progress(done, total, "downloading"),
                                      version=params.get("version"))


def _run_lenses(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    """Recompute the categories of every analysed game of every profile; no engine."""
    # The caller loaded `settings` before claiming the job, while it was still queued and so
    # still absorbing new saves (`queue_new`): read them again now that it runs.
    settings = Settings.load()
    games = conn.execute(
        "SELECT id, analysis_engine_key FROM games WHERE analyzed_at IS NOT NULL ORDER BY id"
    ).fetchall()
    progress(0, len(games), None)
    written = 0
    failed: list[int] = []
    for index, (game_id, engine_key) in enumerate(games, start=1):
        try:
            written += run_lenses(conn, game_id, settings, engine_key)
        except sqlite3.Error:
            # Not about this game's data (a locked database, say): the whole job fails and
            # keeps its cause, rather than end "done" having changed nothing.
            raise
        except Exception:
            # A game whose stored data cannot be read (a bad FEN, a missing key) must not keep
            # every later game on its old categories; it keeps its own.
            logger.exception("lenses: game %s could not be categorised", game_id)
            failed.append(game_id)
        progress(index, len(games), None)
    if games and len(failed) == len(games):
        # Every game failing is a fault of the recompute (a lens bug), not of the games.
        raise RuntimeError(f"no game could be categorised ({len(failed)} failed); see the log")
    return {"games": len(games) - len(failed), "mistakes": written, "failed_games": failed}


def _explain_rows(conn: sqlite3.Connection) -> list[tuple]:
    """The player's mistakes rows of analysed games whose ply has a quality badge, newest game first, then by ply.

    A game-level row on a ply without a badge is left out: the game view shows no card for it.
    """
    badges = ", ".join("?" for _ in dictionary.QUALITY_ORDER)
    return conn.execute(
        "SELECT m.id, m.game_id, m.ply, m.lens, m.category, m.severity, m.details_json, g.analysis_engine_key"
        " FROM mistakes m JOIN games g ON g.id = m.game_id"
        " JOIN moves mv ON mv.game_id = m.game_id AND mv.ply = m.ply"
        f" WHERE g.analyzed_at IS NOT NULL AND m.category IS NOT NULL AND mv.quality IN ({badges})"
        " ORDER BY g.played_at DESC, g.id DESC, m.ply, m.id",
        dictionary.QUALITY_ORDER,
    ).fetchall()


def _waiting_notes(conn: sqlite3.Connection, settings: Settings) -> list[tuple[int, int]]:
    """The (game, ply) of the stored notes of analysed games with no review for the current prompt version,
    model and language written at or after the note's last edit; key moments are not checked here."""
    return [tuple(row) for row in conn.execute(
        "SELECT n.game_id, n.ply FROM notes n JOIN games g ON g.id = n.game_id"
        " WHERE g.analyzed_at IS NOT NULL AND g.analysis_engine_key IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM note_reviews r WHERE r.game_id = n.game_id AND r.ply = n.ply"
        " AND r.prompt_version = ? AND r.model = ? AND r.language = ? AND r.created_at >= n.updated_at)"
        " ORDER BY g.played_at DESC, g.id DESC, n.ply",
        (review.PROMPT_VERSION, settings.get("ai.model"), explain.language(settings)),
    ).fetchall()]


def explain_waiting(conn: sqlite3.Connection, settings: Settings) -> bool:
    """Whether a badged mistake has no stored explanation for the current prompt version, model and language,
    or a note on a key moment has no current review."""
    badges = ", ".join("?" for _ in dictionary.QUALITY_ORDER)
    row = conn.execute(
        "SELECT 1 FROM mistakes m JOIN games g ON g.id = m.game_id"
        " JOIN moves mv ON mv.game_id = m.game_id AND mv.ply = m.ply"
        f" WHERE g.analyzed_at IS NOT NULL AND m.category IS NOT NULL AND mv.quality IN ({badges})"
        " AND NOT EXISTS (SELECT 1 FROM explanations e WHERE e.game_id = m.game_id AND e.ply = m.ply"
        " AND e.prompt_version = ? AND e.model = ? AND e.language = ?) LIMIT 1",
        (*dictionary.QUALITY_ORDER, explain.PROMPT_VERSION, settings.get("ai.model"), explain.language(settings)),
    ).fetchone()
    if row is not None:
        return True
    # Only the few games with a waiting note get their facts read, for their key moments.
    plies_of: dict[int, set[int]] = {}
    for game_id, ply in _waiting_notes(conn, settings):
        plies_of.setdefault(game_id, set()).add(ply)
    return any(plies & set(_key_moment_plies(conn, game_id, settings)) for game_id, plies in plies_of.items())


def _key_moment_plies(conn: sqlite3.Connection, game_id: int, settings: Settings) -> dict[int, str]:
    """The current key moments of an analysed game, `{ply: kind}`."""
    return {moment["ply"]: moment["kind"] for moment in notes.game_key_moments(conn, game_id, settings)}


def queue_explain_on_start(conn: sqlite3.Connection | None = None) -> int | None:
    """At the app's start, queue an `explain` job only when a mistake waits for one (e.g. a new prompt version)."""
    settings = Settings.load()
    if not settings.get("ai.api_key"):
        return None
    own = conn is None
    try:
        conn = conn if conn is not None else db_module.connect()
        try:
            if not explain_waiting(conn, settings):
                return None
        finally:
            if own:
                conn.close()
    except sqlite3.Error:
        logger.exception("could not check for mistakes to explain")
        return None
    return queue_explain()


def _review_rows(conn: sqlite3.Connection) -> list[tuple]:
    """The stored notes of analysed games, `(game_id, ply, text, engine_key)`, newest game first, then by ply."""
    return conn.execute(
        "SELECT n.game_id, n.ply, n.text, g.analysis_engine_key FROM notes n JOIN games g ON g.id = n.game_id"
        " WHERE g.analyzed_at IS NOT NULL AND g.analysis_engine_key IS NOT NULL"
        " ORDER BY g.played_at DESC, g.id DESC, n.ply"
    ).fetchall()


def _run_explain(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    """Review the notes, then explain the badged mistakes, that have nothing stored for their current input yet,
    all of them in one run unless the budget action stops it (`spend.budget_blocks`).

    A note is reviewed only on a current key moment (D-10); the notes come first, since a note just saved is
    what queued the job.
    """
    stats: dict[str, Any] = {"written": 0, "reviewed": 0, "failed_check": 0, "refused": 0, "errors": 0,
                             "cost_usd": 0.0, "stopped": None}
    # The caller loaded `settings` before claiming the job, while it was still queued and so
    # still absorbing new saves (`queue_new`): read them again now that it runs.
    settings = Settings.load()
    if not settings.get("ai.api_key"):
        stats["stopped"] = "no_key"
        return stats
    language = explain.language(settings)
    model = settings.get("ai.model")
    client = ClaudeClient(settings)
    first_usage = conn.execute("SELECT COALESCE(MAX(id), 0) FROM ai_usage").fetchone()[0]
    facts_of: dict[int, Any] = {}

    def facts(game_id: int, engine_key: str) -> Any:
        if game_id not in facts_of:
            facts_of[game_id] = build_facts(conn, game_id, settings, engine_key)
        return facts_of[game_id]

    # Each task: (game, ply, whether its current input is stored, the call that asks and stores, its outcome).
    tasks: list[tuple[int, int, Callable[[], bool], Callable[[], dict], str]] = []
    for game_id, ply, text, engine_key in _review_rows(conn):
        game_facts = facts(game_id, engine_key)
        if ply not in {moment["ply"] for moment in key_moments(game_facts, settings)}:
            continue
        key = explain.input_hash(review.dossier(game_facts, ply, text, settings), review.PROMPT_VERSION, model,
                                 language)
        tasks.append((game_id, ply,
                      lambda key=key: review.stored(conn, key) is not None,
                      lambda game_facts=game_facts, ply=ply, text=text: review.review_one(
                          conn, client, settings, game_facts, ply, text, language),
                      "reviewed"))
    for row in _explain_rows(conn):
        game_facts, mistake = facts(row[1], row[7]), explain.mistake(row[:7])
        key = explain.input_hash(explain.dossier(game_facts, mistake["ply"], mistake), explain.PROMPT_VERSION,
                                 model, language)
        tasks.append((row[1], mistake["ply"],
                      lambda key=key: conn.execute(
                          "SELECT 1 FROM explanations WHERE input_hash = ?", (key,)).fetchone() is not None,
                      lambda game_facts=game_facts, mistake=mistake: explain.explain_one(
                          conn, client, settings, game_facts, mistake, language),
                      "written"))

    # Only what still waits counts, once: 3 new mistakes read "of 3", not "of" every stored one too.
    waiting_tasks = [task for task in tasks if not task[2]()]
    total = len(waiting_tasks)
    progress(0, total, None)
    asked = 0
    for game_id, ply, done, ask, written in waiting_tasks:
        if done():
            continue
        if spend.budget_blocks(conn, settings, dt.datetime.now(dt.timezone.utc)):
            stats["stopped"] = "budget"
            break
        asked += 1
        try:
            stored = ask()
        except AiError as error:
            if error.cause in ("rate_limit", "network"):
                # The rest waits for the next run.
                stats["stopped"] = "network"
                break
            if error.cause in ("bad_request", "other"):
                logger.warning("explain: game %s ply %s: %s", game_id, ply, error)
                stats["errors"] += 1
            else:
                raise
        else:
            # `ok`, `failed_check` or `refused`.
            outcome = written if stored.get("status") == "ok" else str(stored.get("status"))
            stats[outcome] = stats.get(outcome, 0) + 1
        progress(asked, total, None)
    spent = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM ai_usage WHERE id > ?", (first_usage,)).fetchone()
    stats["cost_usd"] = round(float(spent[0]), 6)
    return stats


def _drill_candidates(conn: sqlite3.Connection, settings: Settings, key: str) -> list[tuple]:
    """The player's moves of analysed games at `training.min_quality` or worse with neither a drill
    nor a check row under `key`: (game id, ply, fen before the move), oldest game first."""
    minimum = settings.get("training.min_quality")
    qualities = [q for q in dictionary.QUALITY_ORDER if dictionary.at_least(q, minimum)]
    marks = ", ".join("?" for _ in qualities)
    return conn.execute(
        "SELECT m.game_id, m.ply, m.fen_before FROM moves m JOIN games g ON g.id = m.game_id"
        f" WHERE g.analyzed_at IS NOT NULL AND m.color = g.color AND m.quality IN ({marks})"
        " AND NOT EXISTS (SELECT 1 FROM drills d WHERE d.game_id = m.game_id AND d.ply = m.ply)"
        " AND NOT EXISTS (SELECT 1 FROM drill_checks c WHERE c.game_id = m.game_id AND c.ply = m.ply"
        " AND c.check_key = ?)"
        " ORDER BY m.game_id, m.ply",
        (*qualities, key),
    ).fetchall()


def _run_drills(params: dict, conn: sqlite3.Connection, settings: Settings, progress: Progress) -> dict:
    """Turn the player's qualifying mistakes with one clear solution into drills (plan 043)."""
    # Read again now that it runs, as `_run_lenses` does: a queued job absorbs later saves.
    settings = Settings.load()
    engine_path = find_engine(settings)
    if engine_path is None:
        raise EngineMissing()
    key = drills.check_key(settings, engine_path)
    candidates = _drill_candidates(conn, settings, key)
    margin = float(settings.get("training.unique_margin"))
    today = dt.date.today()
    added = not_unique = 0
    failed: list[list[int]] = []
    last_error: Exception | None = None
    progress(0, len(candidates), None)
    with Evaluator(settings, conn, engine_path=engine_path,
                   multipv=int(settings.get("training.drill_multipv"))) as evaluator:
        for index, (game_id, ply, fen) in enumerate(candidates, start=1):
            try:
                board = chess.Board(fen)
                result = evaluator.evaluate_lines(board)
            except sqlite3.Error:
                raise
            except Exception as error:
                # One position the engine cannot answer (or a bad stored FEN) must not keep every later
                # candidate from its drill: it gets no check row, so a later run tries it again.
                logger.exception("drills: game %s ply %s could not be evaluated", game_id, ply)
                failed.append([game_id, ply])
                last_error = error
                evaluator.close()  # a crashed engine is started again for the next candidate
                progress(index, len(candidates), None)
                continue
            if result.line_scores is None:
                # A partial engine answer proves nothing about a unique solution: no check row, tried again later.
                logger.warning("drills: game %s ply %s got no line scores", game_id, ply)
                failed.append([game_id, ply])
                progress(index, len(candidates), None)
                continue
            scores = result.line_scores
            best = result.lines[0][0] if result.lines and result.lines[0] else None
            if best is not None and drills.unique_solution(scores, board.turn, board.legal_moves.count(), margin):
                drills.add_drill(conn, game_id, ply, "auto", best, today)
                added += 1
            else:
                not_unique += 1
            conn.execute("INSERT OR IGNORE INTO drill_checks (game_id, ply, check_key) VALUES (?, ?, ?)",
                         (game_id, ply, key))
            conn.commit()
            progress(index, len(candidates), None)
    if candidates and len(failed) == len(candidates) and last_error is not None:
        # Every candidate failing is the engine's fault (it cannot start, say), not the positions'.
        raise last_error
    return {"candidates": len(candidates), "added": added, "not_unique": not_unique, "failed": failed}


def queue_drills(conn: sqlite3.Connection | None = None) -> int | None:
    """Queue one `drills` job; the job id, or None on a busy database."""
    try:
        return queue("drills", {}, conn)
    except sqlite3.Error:
        logger.exception("could not queue the drills job")
        return None


def training_values(settings: Settings) -> dict[str, Any]:
    """The `training.*` values: a saved change of any of them queues a `drills` job."""
    return {key: settings.get(key) for key, field in settings.fields.items() if field.group == "training"}


def queue_drills_if_changed(before: dict[str, Any], settings: Settings,
                            conn: sqlite3.Connection | None = None) -> int | None:
    """Queue a `drills` job when a training setting differs from `before` and an engine is found."""
    if training_values(settings) == before or find_engine(settings) is None:
        return None
    return queue_drills(conn)


def queue_drills_on_start(conn: sqlite3.Connection | None = None) -> int | None:
    """At the app's start, queue a `drills` job only when an engine is found and a candidate move has
    neither a drill nor a check row under the current key. Never starts the engine, never raises."""
    try:
        settings = Settings.load()
        engine_path = find_engine(settings)
        if engine_path is None:
            return None
        key = drills.check_key(settings, engine_path)
        own = conn is None
        conn = conn if conn is not None else db_module.connect()
        try:
            waiting = bool(_drill_candidates(conn, settings, key))
        finally:
            if own:
                conn.close()
        if not waiting:
            return None
        return queue_drills()
    except Exception:
        logger.exception("could not check for moves to drill")
        return None


RUNNERS: dict[str, Callable[[dict, sqlite3.Connection, Settings, Progress], dict]] = {
    "drills": _run_drills,
    "explain": _run_explain,
    "lenses": _run_lenses,
    "analyze": _run_analyze,
    "sync": _run_sync,
    "setup_engine": _run_setup_engine,
    "update_app": _run_update_app,
}


FAILURE_CAUSES = ("contact", "not_found", "engine", "engine_build", "network", "ai_auth", "other")


def failure_cause(error: BaseException) -> str:
    """What made a job fail, for the advice the Jobs page gives: one of FAILURE_CAUSES."""
    if isinstance(error, ContactMissing):
        return "contact"
    if isinstance(error, AccountNotFound) or (isinstance(error, HttpError) and error.status == 404):
        return "not_found"
    if isinstance(error, (EngineMissing, EngineFailed)):
        return "engine"
    if isinstance(error, EngineAssetMissing):
        return "engine_build"
    if isinstance(error, AiError) and error.cause in ("auth", "no_key"):
        # The only AiError that fails an `explain` run: the key is the player's to fix.
        return "ai_auth"
    if isinstance(error, (HttpError, RateLimited, SourceBusy, httpx.HTTPError, EngineDownloadError)):
        return "network"
    return "other"


def _finish(conn: sqlite3.Connection, job_id: int, state: str, message: str | None, stats: dict | None) -> None:
    conn.execute(
        "UPDATE jobs SET state = ?, message = COALESCE(?, message), stats_json = ?,"
        " done = CASE WHEN ? = 'done' THEN total ELSE done END,"
        " finished_at = datetime('now'), owner_pid = NULL WHERE id = ?",
        (state, message, None if stats is None else json.dumps(stats), state, job_id),
    )
    conn.commit()


def _execute(
    job_id: int,
    conn: sqlite3.Connection,
    settings: Settings,
    stop: threading.Event | None,
    on_progress: Progress | None = None,
) -> None:
    """Run a job this process has claimed, to its final state."""
    job = _get(conn, job_id)
    assert job is not None

    def progress(done: int, total: int, message: str | None = None) -> None:
        if stop is not None and stop.is_set():
            raise _Stopping()
        conn.execute(
            "UPDATE jobs SET done = ?, total = ?, message = COALESCE(?, message), heartbeat_at = datetime('now')"
            " WHERE id = ?",
            (done, total, message, job_id),
        )
        conn.commit()
        row = conn.execute("SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is not None and row[0]:
            raise Cancelled()
        if on_progress is not None:
            on_progress(done, total, message)

    # Some work (an import between its requests, a long 429 wait) calls progress rarely, so
    # the heartbeat is also kept fresh from a side thread with its own connection.
    beating = threading.Event()
    beat = threading.Thread(
        target=_heartbeat, args=(job_id, beat_interval(settings), beating),
        name=f"coach-job-{job_id}-heartbeat", daemon=True,
    )
    beat.start()
    try:
        stats = RUNNERS[job["kind"]](job["params"], conn, settings, progress)
    except Cancelled:
        _finish(conn, job_id, "cancelled", "cancelled", None)
    except _Stopping:
        conn.execute("UPDATE jobs SET state = 'queued', owner_pid = NULL WHERE id = ?", (job_id,))
        conn.commit()
    except Exception as error:
        # The cause goes in the stats, so the Jobs page can say what to do about it.
        _finish(conn, job_id, "failed", str(error) or type(error).__name__, {"cause": failure_cause(error)})
    except BaseException:
        # Interrupted (Ctrl+C): back to the queue, so the next start resumes it.
        conn.execute("UPDATE jobs SET state = 'queued', owner_pid = NULL WHERE id = ?", (job_id,))
        conn.commit()
        raise
    else:
        _finish(conn, job_id, "done", None, stats)
        if job["kind"] in ("analyze", "lenses"):
            queue_explain(conn)
        if job["kind"] == "analyze":
            # Newly analysed moves may make drills.
            queue_drills(conn)
    finally:
        beating.set()
        beat.join()


def _heartbeat(job_id: int, interval: float, done: threading.Event) -> None:
    conn = db_module.connect()
    try:
        while not done.wait(interval):
            try:
                conn.execute(
                    "UPDATE jobs SET heartbeat_at = datetime('now') WHERE id = ? AND state = 'running'"
                    " AND owner_pid = ?",
                    (job_id, os.getpid()),
                )
                conn.commit()
            except sqlite3.Error:
                # A busy database: the next beat tries again.
                conn.rollback()
    finally:
        conn.close()


def run_job(job_id: int, on_progress: Progress | None = None, withdraw_if_busy: bool = False) -> dict[str, Any]:
    """Run one job in the calling thread (the CLI); `JobBusy` when it cannot run now.

    `on_progress(done, total, message)` follows the job's progress, for a progress line.
    With `withdraw_if_busy`, a queued job that cannot run now is cancelled before `JobBusy`,
    so a command that reports the failure leaves nothing behind for the worker.
    """
    conn = db_module.connect()
    try:
        settings = Settings.load()
        requeue_stale(conn, settings)
        if not _claim(conn, job_id):
            job = _get(conn, job_id)
            state = "missing" if job is None else job["state"]
            if withdraw_if_busy and state == "queued":
                # Only while still queued: another process may have claimed it meanwhile.
                withdrawn = conn.execute(
                    "UPDATE jobs SET state = 'cancelled', finished_at = datetime('now')"
                    " WHERE id = ? AND state = 'queued'",
                    (job_id,),
                ).rowcount
                conn.commit()
                if withdrawn:
                    raise JobBusy(f"job {job_id} cannot run now: another {job['kind']} job is running")
                state = "taken by another process"
            raise JobBusy(f"job {job_id} cannot run: it is {state}")
        _execute(job_id, conn, settings, None, on_progress)
        result = _get(conn, job_id)
        assert result is not None
        return result
    finally:
        conn.close()


# ------------------------------------------------------------- worker thread

_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop: threading.Event | None = None
_wake: threading.Event | None = None


def _next_job(conn: sqlite3.Connection) -> int | None:
    for (job_id,) in conn.execute("SELECT id FROM jobs WHERE state = 'queued' ORDER BY id").fetchall():
        if _claim(conn, job_id):
            return job_id
    return None


def _release(conn: sqlite3.Connection, job_id: int | None) -> None:
    """Give a job this process holds back to the queue, when the database lets it."""
    try:
        conn.rollback()
        if job_id is not None:
            conn.execute(
                "UPDATE jobs SET state = 'queued', owner_pid = NULL WHERE id = ? AND state = 'running'"
                " AND owner_pid = ?",
                (job_id, os.getpid()),
            )
            conn.commit()
    except sqlite3.Error:
        # Still held under this live pid; it goes back once its heartbeat is stale.
        logger.exception("job %s could not be given back to the queue", job_id)


def _loop(stop: threading.Event, wake: threading.Event) -> None:
    # SQLite connections belong to their thread, so the worker opens its own.
    conn = db_module.connect()
    try:
        while not stop.is_set():
            settings = Settings.load()
            job_id = None
            try:
                # A process that died mid-job leaves its row `running`; it would block
                # that kind and profile until the next start.
                requeue_stale(conn, settings)
                job_id = _next_job(conn)
                if job_id is not None:
                    _execute(job_id, conn, settings, stop)
                    continue
            except Exception:
                # A locked or busy database must not end the worker: log it, give the job
                # back to the queue and try again after the poll interval.
                logger.exception("the job worker hit an error; retrying")
                _release(conn, job_id)
            wake.wait(int(settings.get("jobs.poll_seconds")))
            wake.clear()
    finally:
        conn.close()


def start() -> None:
    """Requeue stale jobs and start the worker thread (once)."""
    global _thread, _stop, _wake
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        conn = db_module.connect()
        try:
            requeue_stale(conn, Settings.load())
        finally:
            conn.close()
        _stop = threading.Event()
        _wake = threading.Event()
        _thread = threading.Thread(target=_loop, args=(_stop, _wake), name="coach-jobs", daemon=True)
        _thread.start()


def stop() -> None:
    """Stop the worker; a job it was running goes back to the queue at its next progress call."""
    global _thread, _stop, _wake
    with _lock:
        thread, stop_event, wake = _thread, _stop, _wake
        _thread = _stop = _wake = None
    if stop_event is not None:
        stop_event.set()
    if wake is not None:
        wake.set()
    if thread is not None:
        thread.join()
