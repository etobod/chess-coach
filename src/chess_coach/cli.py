"""The `coach` command line. Later plans add `serve`, `sync`, `analyze` and `setup`."""

from __future__ import annotations

from typing import Any, Optional

import typer

from chess_coach import __version__
from chess_coach.settings import Settings, SettingsError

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
    except SettingsError as error:
        _fail(error)
    settings.save()
