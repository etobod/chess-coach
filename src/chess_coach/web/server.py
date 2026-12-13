"""Running the local site: the port, uvicorn and the browser."""

from __future__ import annotations

import logging
import socket
import threading
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import uvicorn

from chess_coach import instance, paths

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
LAST_PORT = 65535


def pick_port(port: int, host: str = HOST) -> int:
    """`port` when nothing listens on it, else the next free port above it."""
    for candidate in range(port, LAST_PORT + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, candidate))
            except OSError:
                continue
            return candidate
    raise OSError(f"no free port on {host} from {port} to {LAST_PORT}")


class _Server(uvicorn.Server):
    """uvicorn's server with a call once it listens (to open the browser)."""

    def __init__(self, config: uvicorn.Config, on_started: Callable[[], None] | None = None):
        super().__init__(config)
        self.on_started = on_started

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if self.started and self.on_started is not None:
            self.on_started()


@dataclass
class Running:
    """A prepared server: its address, its instance token and how to stop it."""

    server: _Server
    address: str
    port: int
    token: str
    data_dir: Path
    started: threading.Event = field(default_factory=threading.Event)
    stopping: bool = False
    on_stop: list[Callable[[], Any]] = field(default_factory=list)
    # Calls after each POST that succeeded (the app's `after_post`): the tray refreshes its texts.
    after_post: list[Callable[[], Any]] = field(default_factory=list)

    def shutdown(self) -> None:
        """Ask the server to stop, then run every `on_stop` call (the tray adds `icon.stop`)."""
        self.stopping = True
        self.server.should_exit = True
        for call in list(self.on_stop):
            try:
                call()
            except Exception:
                logger.exception("A stop call failed")


def prepare(port: int, open_browser: bool = True, log_config: dict | None = None,
            guarded: bool = False) -> Running:
    """Pick the port and build the app and its server, not yet running.

    Once uvicorn listens, `instance.json` is written with the token, the browser opens
    when asked and `started` is set: the file exists only while the server answers.
    The launcher checks under the start lock before it calls this; with `guarded`
    (`coach serve`), the write itself takes the lock and is skipped while another
    instance answers.
    """
    from chess_coach.web.app import create_app

    actual = pick_port(port)
    address = f"http://{HOST}:{actual}/"
    holder: list[Running] = []

    def shutdown() -> None:
        for running in holder:
            running.shutdown()

    app = create_app(port=actual, shutdown=shutdown)
    token = instance.new_token()
    app.state.instance_token = token
    options: dict[str, Any] = {"log_level": "warning"}
    if log_config is not None:
        options["log_config"] = log_config
    config = uvicorn.Config(app, host=HOST, port=actual, **options)
    data_dir = paths.data_dir()

    def on_started() -> None:
        if guarded:
            _register_guarded(data_dir, actual, token)
        else:
            instance.write(data_dir, actual, token)
        if open_browser:
            webbrowser.open(address)
        running.started.set()

    server = _Server(config, on_started=on_started)
    running = Running(server=server, address=address, port=actual, token=token, data_dir=data_dir)
    app.state.after_post = running.after_post
    holder.append(running)
    return running


def _register_guarded(data_dir: Path, port: int, token: str) -> None:
    """Write `instance.json` under the start lock, unless another instance holds it and answers.

    A launcher holds the lock until its server listens and its file is written, so a
    launcher starting at the same moment is waited for, not overwritten. A launcher
    holds the lock at most about one `app.start_lock_seconds` (its own start wait) and
    a dead one frees it, so the lock is waited for twice; never written without it.
    When both waits run out, or on any other error, the error is logged and the server
    goes on starting, only without `instance.json`.
    """
    from chess_coach.settings import Settings

    try:
        settings = Settings.load()
        timeout = float(settings.get("app.instance_timeout_seconds"))
        wait = float(settings.get("app.start_lock_seconds"))
        try:
            with instance.start_lock(data_dir, wait):
                _write_unless_live(data_dir, port, token, timeout)
        except TimeoutError as error:
            logger.warning("%s; waiting once more", error)
            try:
                with instance.start_lock(data_dir, wait):
                    _write_unless_live(data_dir, port, token, timeout)
            except TimeoutError as again:
                logger.error("%s; this server runs without %s", again, instance.FILE_NAME)
    except Exception:
        logger.exception("Could not register this server in %s; it runs without it", instance.FILE_NAME)


def _write_unless_live(data_dir: Path, port: int, token: str, timeout: float) -> None:
    record = instance.read(data_dir)
    if record is not None and record["token"] != token and instance.alive(record, timeout):
        logger.info("Another instance runs at port %s; not registering this one", record["port"])
        return
    instance.write(data_dir, port, token)


def _update_check() -> None:
    from chess_coach import updates
    from chess_coach.settings import Settings

    try:
        updates.check(Settings.load())
    except Exception:
        logger.exception("The update check failed")


def start_update_check() -> threading.Thread | None:
    """When an update check is due, run it on a daemon thread (the start does not wait for it)."""
    from chess_coach import updates
    from chess_coach.settings import Settings

    try:
        if not updates.due(Settings.load()):
            return None
    except Exception:
        logger.exception("The update check could not be planned")
        return None
    thread = threading.Thread(target=_update_check, name="coach-update-check", daemon=True)
    thread.start()
    return thread


def serve(running: Running) -> None:
    """Run the job worker and the server until it stops; then remove `instance.json`."""
    from chess_coach import jobs

    jobs.start()
    start_update_check()
    try:
        running.server.run()
    finally:
        try:
            jobs.stop()
        finally:
            instance.remove(running.data_dir, running.token)


def run(port: int, open_browser: bool = True, echo: Callable[[str], None] = print) -> None:
    """Serve the site on 127.0.0.1 at `port` or the next free one, until "Quit app" or Ctrl+C.

    While another server of this data folder answers (a launcher's), its `instance.json`
    stays: this one runs without one, so a click on the icon still finds the other.
    """
    running = prepare(port, open_browser=open_browser, guarded=True)
    echo(f"Chess Coach: {running.address}")
    serve(running)
