"""The `coach` command line. Later plans add `serve`, `analyze` and `setup`."""

from __future__ import annotations

from typing import Any, Optional

import httpx
import typer

from chess_coach import __version__, db, profiles
from chess_coach import sync as sync_module
from chess_coach.settings import Settings, SettingsError
from chess_coach.sources.common import ContactMissing
from chess_coach.sources.http import HttpError, RateLimited

app = typer.Typer(help="Chess coach.", no_args_is_help=True)
settings_app = typer.Typer(help="Read and change settings.", no_args_is_help=True)
app.add_typer(settings_app, name="settings")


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
        settings.set_text(key, value)
        settings.save()
    except SettingsError as error:
        _fail(error)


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
            try:
                result = sync_module.sync_profile(target.id, conn, settings=settings)
            except ContactMissing as error:
                typer.echo(f"{label}: error: {error}", err=True)
                failed = True
                continue
            except (HttpError, RateLimited, httpx.HTTPError) as error:
                typer.echo(f"{label}: error: {error}", err=True)
                failed = True
                continue
            except ValueError as error:
                # A body that is not the expected JSON, e.g. a maintenance page.
                typer.echo(f"{label}: error: unreadable answer ({error})", err=True)
                failed = True
                continue
            typer.echo(
                f"{label}: new {result.new}, skipped {result.skipped}, failed {result.failed}, "
                f"missing fields: {_missing(result.missing_fields)}"
            )
        if failed:
            raise typer.Exit(1)
    finally:
        conn.close()
