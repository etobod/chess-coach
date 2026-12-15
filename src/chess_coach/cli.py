"""The `coach` command line."""

from __future__ import annotations

import datetime as dt
import enum
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import typer

from chess_coach import __version__, db, exports, i18n, jobs, paths, proc, profiles, repertoire
from chess_coach import sync as sync_module
from chess_coach.engine.evaluate import EngineMissing
from chess_coach.engine.setup import find_engine
from chess_coach.lenses import report as lens_report
from chess_coach.settings import Settings, SettingsError
from chess_coach.sources.common import ContactMissing
from chess_coach.sources.http import HttpError, RateLimited

app = typer.Typer(help="Chess coach.", no_args_is_help=True)
settings_app = typer.Typer(help="Read and change settings.", no_args_is_help=True)
app.add_typer(settings_app, name="settings")
repertoire_app = typer.Typer(help="Your opening repertoire files.", no_args_is_help=True)
app.add_typer(repertoire_app, name="repertoire")


_COLOR_HELP = "white or black"
# Saving this setting also writes or removes the start-at-login entry (plan 050).
AUTOSTART_KEY = "app.start_with_windows"


def _say(text: str, err: bool = False) -> None:
    """A line as UTF-8 bytes: a path or an error quoting the file can hold characters a
    Windows pipe's code page lacks (cp1250/cp1252)."""
    typer.echo(text.encode("utf-8"), err=err)


def _color(value: str) -> str:
    color = value.strip().lower()
    if color not in repertoire.COLORS:
        typer.echo(f"error: --color must be one of {', '.join(repertoire.COLORS)}", err=True)
        raise typer.Exit(1)
    return color


def _queue_lenses() -> None:
    jobs.queue_new("lenses", {})
    typer.echo("mistake categories: recompute queued (runs in the app, or with: coach lenses)")


@repertoire_app.command("set")
def repertoire_set(
    file: Path = typer.Argument(..., help="The PGN file with your repertoire's variations."),
    color: str = typer.Option(..., "--color", help=_COLOR_HELP),
) -> None:
    """Store a repertoire PGN for one colour; a file that cannot be read keeps the old one."""
    color = _color(color)
    settings = _load()
    try:
        data = file.read_bytes()
    except OSError as error:
        _say(f"error: {file} could not be read ({error})", err=True)
        raise typer.Exit(1)
    try:
        index = repertoire.save(color, data, settings)
    except repertoire.RepertoireError as error:
        _say(f"error: {file}: {error}; the previous file is kept", err=True)
        raise typer.Exit(1)
    except OSError as error:
        _say(f"error: the {color} repertoire could not be stored ({error}); the previous file is kept", err=True)
        raise typer.Exit(1)
    typer.echo(f"{color}: {index.lines} lines stored")
    _queue_lenses()


@repertoire_app.command("clear")
def repertoire_clear(color: str = typer.Option(..., "--color", help=_COLOR_HELP)) -> None:
    """Remove the repertoire file of one colour."""
    color = _color(color)
    if not repertoire.clear(color):
        typer.echo(f"{color}: no repertoire file")
        return
    typer.echo(f"{color}: repertoire removed")
    _queue_lenses()


@repertoire_app.command("show")
def repertoire_show() -> None:
    """Per colour: the repertoire's line count and upload date, or none."""
    for color in repertoire.COLORS:
        found = repertoire.info(color)
        if found is None:
            typer.echo(f"{color}: none")
        elif found["lines"] is None:
            _say(f"{color}: unreadable ({found['error']})")
        else:
            typer.echo(f"{color}: {found['lines']} lines, uploaded {found['updated']:%Y-%m-%d %H:%M}")


def _version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(
    version: Optional[bool] = typer.Option(
        None, "--version", callback=_version, is_eager=True, help="Print the version and exit."
    ),
) -> None:
    """Chess coach."""


def _format(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ",".join(map(str, value))
    return str(value)


def _load() -> Settings:
    settings = Settings.load()
    for warning in settings.warnings:
        typer.echo(f"warning: {warning}", err=True)
    return settings


def _fail(error: SettingsError) -> None:
    typer.echo(f"error: {error}", err=True)
    raise typer.Exit(1)


@settings_app.command("list")
def settings_list() -> None:
    """Print every setting with its value and default (secrets are left out)."""
    settings = _load()
    for key, value in settings.as_dict(public=True).items():
        default = settings.field(key).default
        typer.echo(f"{key} = {_format(value)} (default: {_format(default)})")


@settings_app.command("get")
def settings_get(key: str) -> None:
    """Print the value of one setting."""
    settings = _load()
    try:
        field = settings.field(key)
    except SettingsError as error:
        _fail(error)
    value = settings.get(key)
    if field.type == "secret":
        typer.echo("(set)" if value else "(not set)")
    else:
        typer.echo(_format(value))


@settings_app.command("set")
def settings_set(key: str, value: str) -> None:
    """Change one setting and save it."""
    settings = _load()
    try:
        before = jobs.lenses_values(settings)
        explain_before = jobs.explain_values(settings)
        autostart_before = settings.get(AUTOSTART_KEY)
        settings.set_text(key, value)
        if settings.get(AUTOSTART_KEY) != autostart_before:
            from chess_coach.launcher import autostart

            # The login entry first: when it cannot be written, the setting is not saved.
            try:
                autostart.apply(bool(settings.get(AUTOSTART_KEY)))
            except OSError as error:
                _say(f"error: {error}", err=True)
                raise typer.Exit(1)
        settings.save()
    except SettingsError as error:
        _fail(error)
    # A changed threshold or lenses setting recomputes the mistake categories (no engine).
    jobs.queue_lenses_if_changed(before, settings)
    # A new key, a raised budget or a changed budget action starts an AI pass for what is still unwritten.
    jobs.queue_explain_if_changed(explain_before, settings)


def _missing(fields: Any) -> str:
    items = sorted((name, count) for name, count in dict(fields).items() if count)
    return ", ".join(f"{name} {count}" for name, count in items) or "none"


@app.command("sync")
def sync(
    profile: Optional[str] = typer.Option(
        None, "--profile", help="Only this profile, as <source>:<nick>; created after the source confirms it."
    ),
) -> None:
    """Import the new games of every profile (or the named one), one after another."""
    settings = _load()
    conn = db.connect()
    try:
        if profile is None:
            targets = profiles.list_profiles(conn)
            if not targets:
                typer.echo("no profiles; add one with: coach sync --profile <source>:<nick>")
                return
        else:
            source, separator, nick = profile.partition(":")
            source, nick = source.strip().lower(), nick.strip()
            if not separator or source not in profiles.SOURCES or not nick:
                typer.echo(
                    f"error: --profile must be <source>:<nick> with source one of {', '.join(profiles.SOURCES)}",
                    err=True,
                )
                raise typer.Exit(1)
            found = profiles.find_profile(source, nick, conn)
            if found is None:
                if source == "chesscom" and not settings.get("import.contact").strip():
                    typer.echo(f"error: {ContactMissing(source)}", err=True)
                    raise typer.Exit(1)
                try:
                    with sync_module.make_client(settings, conn) as client:
                        name = sync_module.confirm_account(source, nick, client)
                except sync_module.AccountNotFound as error:
                    typer.echo(f"error: {error}", err=True)
                    raise typer.Exit(1)
                except (HttpError, RateLimited, httpx.HTTPError) as error:
                    typer.echo(f"error: {source}:{nick} could not be checked: {error}", err=True)
                    raise typer.Exit(1)
                except ValueError as error:
                    typer.echo(f"error: {source}:{nick} could not be checked: unreadable answer ({error})", err=True)
                    raise typer.Exit(1)
                found = profiles.add_profile(source, name, conn)
            targets = [found]

        failed = False
        for target in targets:
            label = f"{target.source}:{target.username}"
            # Through the job queue, so a sync here never runs alongside one of the server.
            job_id, created = jobs.queue_new("sync", {"profile_id": target.id})
            try:
                job = jobs.run_job(job_id, withdraw_if_busy=created)
            except jobs.JobBusy as error:
                typer.echo(f"{label}: error: {error}", err=True)
                failed = True
                continue
            if job["state"] != "done":
                typer.echo(f"{label}: error: {job['message']}", err=True)
                failed = True
                continue
            stats = job["stats"]
            typer.echo(
                f"{label}: new {stats['new']}, skipped {stats['skipped']}, failed {stats['failed']}, "
                f"missing fields: {_missing(stats['missing_fields'])}"
            )
        if failed:
            raise typer.Exit(1)
    finally:
        conn.close()



def _progress_line(label: str) -> Callable[[int, int, Optional[str]], None]:
    """A progress line on stderr, rewritten in place."""

    def show(done: int, total: int, message: Optional[str] = None) -> None:
        percent = f" {100 * done // total}%" if total else ""
        typer.echo(f"\r{label}: {done}/{total}{percent}", nl=False, err=True)

    return show


def _end_progress_line() -> None:
    typer.echo("", err=True)


@app.command("lenses")
def lenses() -> None:
    """Recompute the mistake categories of every analysed game with the current settings; no engine."""
    job_id, created = jobs.queue_new("lenses", {})
    try:
        job = jobs.run_job(job_id, on_progress=_progress_line("lenses"), withdraw_if_busy=created)
    except jobs.JobBusy as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1)
    finally:
        _end_progress_line()
    if job["state"] != "done":
        typer.echo(f"error: {job['message']}", err=True)
        raise typer.Exit(1)
    stats = job["stats"]
    typer.echo(f"games {stats['games']}, mistakes {stats['mistakes']}")
    if stats.get("failed_games"):
        typer.echo(f"{len(stats['failed_games'])} game(s) could not be categorised and keep their old categories",
                   err=True)


@app.command("report")
def report_command(
    last: Optional[int] = typer.Option(None, "--last", min=1, help="The newest N analysed games (default: lenses.report_games)."),
    out: Optional[Path] = typer.Option(None, "--out", help="Write the Markdown report to this file instead of printing it."),
) -> None:
    """A Markdown report of the current profile's last analysed games."""
    settings = _load()
    t = i18n.translator(settings.get("ui.language"))
    count = last if last is not None else int(settings.get("lenses.report_games"))
    # A settings change only queued a recompute (`coach settings set`); without the app's
    # worker nothing runs it, so the report runs it first rather than show old categories.
    for job_id in jobs.queued_ids("lenses"):
        try:
            job = jobs.run_job(job_id)
        except jobs.JobBusy:
            typer.echo("the mistake categories are being recomputed elsewhere; the report may show old ones",
                       err=True)
            break
        if job["state"] != "done":
            typer.echo(f"the mistake categories could not be recomputed ({job['message']}); "
                       "the report shows old ones", err=True)
        elif job["stats"].get("failed_games"):
            typer.echo(f"{len(job['stats']['failed_games'])} game(s) could not be categorised "
                       "and keep their old categories", err=True)
        break
    conn = db.connect()
    try:
        profile = profiles.current(settings.get("profiles.current"), profiles.list_profiles(conn))
        if profile is None:
            text = f"# {t('report.title')}\n\n{t('report.no_games')}\n"
        else:
            text = lens_report.render(conn, profile.id, settings, count, t)
    finally:
        conn.close()
    if out is None:
        # As UTF-8 bytes: a pipe or file on Windows has a code page without "−" (U+2212),
        # and the console takes UTF-8 bytes too.
        typer.echo(text.encode("utf-8"))
    else:
        out.write_text(text, encoding="utf-8")
        typer.echo(str(out))


@app.command("setup")
def setup() -> None:
    """Install Stockfish into the data folder, or report the engine already there."""
    settings = _load()
    found = find_engine(settings)
    if found is not None:
        typer.echo(f"engine: {found}")
        return
    job_id, created = jobs.queue_new("setup_engine", {})
    try:
        job = jobs.run_job(
            job_id, on_progress=_progress_line("downloading Stockfish"), withdraw_if_busy=created
        )
    except jobs.JobBusy as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1)
    finally:
        _end_progress_line()
    if job["state"] != "done":
        typer.echo(f"error: Stockfish was not installed: {job['message']}", err=True)
        raise typer.Exit(1)
    typer.echo(f"engine installed: {job['stats']['path']}")


@app.command("analyze")
def analyze(
    last: Optional[int] = typer.Option(None, "--last", min=1, help="Only the newest N pending games of each profile."),
    profile: Optional[str] = typer.Option(None, "--profile", help="Only this profile, as <source>:<nick>."),
) -> None:
    """Analyse the pending games with the engine, newest first, and print the move qualities."""
    settings = _load()
    if find_engine(settings) is None:
        typer.echo(f"error: {EngineMissing()}", err=True)
        raise typer.Exit(1)
    conn = db.connect()
    try:
        if profile is None:
            targets = profiles.list_profiles(conn)
            if not targets:
                typer.echo("no profiles; add one with: coach sync --profile <source>:<nick>")
                return
        else:
            source, separator, nick = profile.partition(":")
            found = profiles.find_profile(source.strip().lower(), nick.strip(), conn) if separator else None
            if found is None:
                typer.echo(f"error: no profile {profile}; add it with: coach sync --profile <source>:<nick>", err=True)
                raise typer.Exit(1)
            targets = [found]
    finally:
        conn.close()

    failed = False
    for target in targets:
        label = f"{target.source}:{target.username}"
        job_id, created = jobs.queue_new("analyze", {"profile_id": target.id, "last": last})
        try:
            job = jobs.run_job(job_id, on_progress=_progress_line(label), withdraw_if_busy=created)
        except jobs.JobBusy as error:
            typer.echo(f"{label}: error: {error}", err=True)
            failed = True
            continue
        finally:
            _end_progress_line()
        if job["state"] != "done":
            typer.echo(f"{label}: error: {job['message']}", err=True)
            failed = True
            continue
        stats = job["stats"]
        seconds = stats["seconds_per_position"]
        timing = "n/a" if seconds is None else f"{seconds:.2f}"
        typer.echo(
            f"{label}: games analysed {stats['games']}, blunders {stats['blunders']}, "
            f"mistakes {stats['mistakes']}, inaccuracies {stats['inaccuracies']}, "
            f"seconds per position {timing}"
        )
        if stats["failed_games"]:
            typer.echo(f"{label}: {len(stats['failed_games'])} could not be analysed and stay pending", err=True)
            failed = True
    if failed:
        raise typer.Exit(1)


# The kinds of `coach export`, a choice Typer checks (an unknown kind exits 2).
ExportKind = enum.Enum("ExportKind", {kind: kind for kind in exports.KINDS}, type=str)


@app.command("backup")
def backup_command(
    out: Optional[Path] = typer.Option(None, "--out", help="The zip to write (default: chess-coach-backup-<date>.zip here)."),
) -> None:
    """Write a backup zip of games, analyses, notes, drills, settings (without the API key) and repertoire files."""
    from chess_coach import backup

    target = out if out is not None else Path(f"chess-coach-backup-{dt.date.today().isoformat()}.zip")
    try:
        backup.write_backup(target)
    except (OSError, sqlite3.Error) as error:
        _say(f"error: the backup could not be written ({error})", err=True)
        raise typer.Exit(1)
    _say(str(target))


# Why `coach restore` refused a backup: one phrase per `RestoreRefused.reason`.
RESTORE_REASONS = {
    "not_backup": "the file is not a backup of this app",
    "newer": "the backup was made by a newer version of the app",
    "damaged": "the backup's database is damaged",
    "too_large": "the backup is larger than app.restore_max_mb",
    "jobs": "an import or analysis job is queued or running",
    "busy": "a backup, a reset or another restore is running",
    "settings": "the local settings.json could not be read",
}


@app.command("restore")
def restore_command(
    zip_file: Path = typer.Argument(..., metavar="ZIP", help="The backup zip written by coach backup or the settings page."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Restore without asking."),
) -> None:
    """Replace all current data with a backup zip. The API key, the engine path, start with Windows, the port and
    this month's AI spend stay; so does the update source, unless you take the backup's when asked."""
    from chess_coach import backup

    if not zip_file.exists():
        _say(f"error: {zip_file} does not exist", err=True)
        raise typer.Exit(1)
    if not yes and not typer.confirm(
        f"Replace all current data (games, analyses, notes, drills, settings, repertoire files) with {zip_file}?"
    ):
        raise typer.Exit(1)
    take_update_repo = False
    try:
        if not yes:
            sources = backup.update_sources(zip_file)
            if sources is not None:
                local, theirs = sources
                take_update_repo = typer.confirm(
                    f"The backup updates the app from {theirs}, this computer from {local}. "
                    "Take the backup's update source?",
                    default=False,
                )
        left = backup.restore(zip_file, take_update_repo=take_update_repo)
    except backup.RestoreRefused as error:
        reason = RESTORE_REASONS.get(error.reason, error.reason)
        _say(f"error: the backup could not be restored ({reason})", err=True)
        raise typer.Exit(1)
    except (OSError, sqlite3.Error) as error:
        _say(f"error: the backup could not be restored ({error})", err=True)
        raise typer.Exit(1)
    _say(f"restored {zip_file}")
    if left:
        _say(f"error: could not write: {', '.join(left.files)}", err=True)
        raise typer.Exit(1)


@app.command("export")
def export_command(
    kind: ExportKind = typer.Argument(..., help="anki, pgn, csv or json."),
    out: Optional[Path] = typer.Option(None, "--out", help="The file to write (default: the export's name here)."),
    profile: Optional[str] = typer.Option(None, "--profile", help="Another account, as <source>:<nick>."),
) -> None:
    """Export the current account's mistakes or games: an Anki deck, a PGN with arrows, a CSV or a JSON file."""
    settings = _load()
    conn = db.connect()
    try:
        if profile is None:
            target = profiles.current(settings.get("profiles.current"), profiles.list_profiles(conn))
            if target is None:
                typer.echo("error: no account; add one with: coach sync --profile <source>:<nick>", err=True)
                raise typer.Exit(1)
        else:
            source, separator, nick = profile.partition(":")
            target = profiles.find_profile(source.strip().lower(), nick.strip(), conn) if separator else None
            if target is None:
                _say(f"error: no profile {profile}; add it with: coach sync --profile <source>:<nick>", err=True)
                raise typer.Exit(1)
        text = exports.KINDS[kind.value].render(conn, target.id, settings)
    finally:
        conn.close()
    path = out if out is not None else Path(exports.file_name(kind.value, target, dt.date.today()))
    try:
        # Bytes, so the CSV keeps its byte-order mark and no line ending is changed.
        path.write_bytes(text.encode("utf-8"))
    except OSError as error:
        _say(f"error: {path} could not be written ({error})", err=True)
        raise typer.Exit(1)
    _say(str(path))


@app.command("shortcut")
def shortcut() -> None:
    """Put a Chess Coach icon on the desktop and in the Start menu (a second run replaces them)."""
    from chess_coach.launcher import shortcut as shortcut_module

    try:
        made = shortcut_module.create()
    except (shortcut_module.ShortcutError, OSError) as error:
        _say(f"error: {error}", err=True)
        raise typer.Exit(1)
    for path in made:
        _say(str(path))


def _doctor_checks(settings: Settings | None) -> list[tuple[str, bool, str]]:
    """The `coach doctor` checks after the settings line: `(name, passed, detail)` each."""
    import sys
    import tempfile

    import chess.engine

    found: list[tuple[str, bool, str]] = []
    folder = paths.data_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle, probe = tempfile.mkstemp(prefix="doctor-", dir=folder)
        os.close(handle)
        os.remove(probe)
        found.append(("data", True, str(folder)))
    except OSError as error:
        found.append(("data", False, f"{folder}: {error}"))
    newest = db.newest_version()
    try:
        conn = db.connect()
        try:
            level = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        found.append(("database", level == newest, f"{level}/{newest}"))
    except (sqlite3.Error, OSError) as error:
        found.append(("database", False, str(error)))
    settings = settings if settings is not None else Settings()
    engine = find_engine(settings)
    if engine is None:
        found.append(("engine", False, ""))
    else:
        try:
            process = chess.engine.SimpleEngine.popen_uci(
                str(engine), timeout=float(settings.get("app.doctor_engine_seconds")), **proc.hidden())
            process.quit()
            found.append(("engine", True, str(engine)))
        except (chess.engine.EngineError, OSError, TimeoutError) as error:
            found.append(("engine", False, f"{engine}: {error or type(error).__name__}"))
    return [("version", True, __version__), ("python", True, sys.version.split()[0])] + found


@app.command("doctor")
def doctor() -> None:
    """Check this install: version, Python, data folder, settings, database and Stockfish."""
    settings: Settings | None
    try:
        settings = Settings.load()
        settings_ok, settings_detail = not settings.warnings, "; ".join(settings.warnings) or str(settings.path)
    except (OSError, SettingsError) as error:
        settings, settings_ok, settings_detail = None, False, str(error)
    language = str(settings.get("ui.language")) if settings is not None else Settings().get("ui.language")
    t = i18n.translator(str(language))
    checks = _doctor_checks(settings)
    checks.insert(3, ("settings", settings_ok, settings_detail))
    for name, passed, detail in checks:
        if name == "engine" and not passed and not detail:
            detail = t("doctor.engine_missing")
        mark = t("doctor.ok") if passed else t("doctor.failed")
        line = f"{mark}  {t('doctor.check.' + name)}"
        _say(f"{line}: {detail}" if detail else line)
    failed = sum(1 for _, passed, _ in checks if not passed)
    _say(t("doctor.summary_ok") if not failed else t("doctor.summary_failed", count=failed))
    if failed:
        raise typer.Exit(1)


@app.command("serve")
def serve(
    port: Optional[int] = typer.Option(None, "--port", min=1024, max=65535, help="Port on 127.0.0.1 (default: ui.port)."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not open the browser."),
    data: Optional[Path] = typer.Option(None, "--data", help="Use this data folder instead of the user's."),
) -> None:
    """Start the local website on 127.0.0.1 and open it in the browser."""
    from chess_coach.web import server

    if data is not None:
        os.environ[paths.ENV_VAR] = str(data.resolve())
    settings = _load()
    wanted = port if port is not None else int(settings.get("ui.port"))
    server.run(wanted, open_browser=not no_browser, echo=typer.echo)
