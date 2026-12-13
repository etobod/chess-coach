"""The desktop launcher `coach-app`: the site with no console, a tray icon and one instance.

A click on the desktop icon runs `main`. When a server of this data folder
already answers, it only opens the browser at it. Otherwise it starts the
server and the job worker on a thread, opens the browser (not with
`--background`, the start-at-login mode) and runs the tray icon on the main
thread until Quit, in the tray or in the page.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

from chess_coach import instance, paths

logger = logging.getLogger("chess_coach.launcher")

LOG_DIR = "logs"
LOG_FILE = "app.log"
FAILURE_LOG_FILE = "launcher.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
WAIT_STEP_SECONDS = 0.1


def _port(text: str) -> int:
    value = int(text)
    if not 1024 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"{value} is not in the range 1024-65535")
    return value


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="coach-app", description="Start Chess Coach with a tray icon.")
    parser.add_argument("--port", type=_port, default=None, help="Port on 127.0.0.1 (default: ui.port).")
    parser.add_argument("--data", type=Path, default=None, help="Use this data folder instead of the user's.")
    parser.add_argument("--background", action="store_true",
                        help="Start in the tray without opening the browser (start at login).")
    parser.add_argument("--version", action="store_true", help="Print the version and exit.")
    return parser.parse_args(argv)


def _ensure_streams() -> None:
    """A windowed process has no console: give `print` and logging somewhere to write."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


class _Log:
    """This run's log: kept in memory until the launcher starts a server, then `<data>/logs/app.log`.

    A launcher that only opens the browser at a running server leaves the running
    server's `app.log` as it is. When it fails before starting a server, its records
    go to `<data>/logs/launcher.log` instead, so the failure leaves a trace.
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.records: list[logging.LogRecord] = []
        self.pending = _Pending(self.records)
        self.file: logging.Handler | None = None
        root = logging.getLogger()
        root.addHandler(self.pending)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)

    def _open(self, name: str) -> logging.Handler:
        folder = self.data_dir / LOG_DIR
        folder.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(folder / name, mode="w", encoding="utf-8")
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        return handler

    def start_file(self) -> None:
        """Open `app.log`, new at each server start, with the records so far."""
        handler = self._open(LOG_FILE)
        root = logging.getLogger()
        root.removeHandler(self.pending)
        for record in self.records:
            handler.handle(record)
        self.records.clear()
        root.addHandler(handler)
        self.file = handler

    def close(self) -> None:
        root = logging.getLogger()
        root.removeHandler(self.pending)
        if self.file is None and any(record.levelno >= logging.WARNING for record in self.records):
            try:
                handler = self._open(FAILURE_LOG_FILE)
            except OSError:
                return
            for record in self.records:
                handler.handle(record)
            handler.close()
        if self.file is not None:
            root.removeHandler(self.file)
            self.file.close()


class _Pending(logging.Handler):
    def __init__(self, records: list[logging.LogRecord]) -> None:
        super().__init__()
        self.records = records

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def uvicorn_log_config() -> dict:
    """uvicorn's loggers passing their records to the root logger, so they reach `app.log`.

    Incremental: a full dictConfig would close every handler, `app.log`'s included.
    """
    names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    return {
        "version": 1,
        "incremental": True,
        "loggers": {name: {"propagate": True} for name in names},
    }


def _serve(running) -> None:
    from chess_coach.web import server

    try:
        server.serve(running)
    except BaseException:  # uvicorn exits with SystemExit when it cannot listen
        logger.exception("The server stopped with an error")
    finally:
        # However the server ends, the tray goes too and the launcher process ends.
        running.shutdown()


def _wait_started(running, thread: threading.Thread, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not running.started.is_set():
        if not thread.is_alive() or time.monotonic() >= deadline:
            return running.started.is_set()
        running.started.wait(WAIT_STEP_SECONDS)
    return True


def _write_version() -> None:
    """Print `__version__` from a process that may have no console (the windowed `Chess Coach.exe`).

    A console or a pipe given as standard output gets the line; a windowed process
    started from a console attaches to that console. Never the devnull of `_ensure_streams`.
    """
    from chess_coach import __version__

    line = f"{__version__}\n"
    if sys.stdout is not None:
        sys.stdout.write(line)
        sys.stdout.flush()
        return
    try:
        os.fstat(1)
    except OSError:
        if sys.platform != "win32":
            return
        import ctypes

        if not ctypes.windll.kernel32.AttachConsole(-1):
            return
        with open("CONOUT$", "w", encoding="utf-8") as console:
            console.write(line)
        return
    os.write(1, line.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    """Run the launcher; 0 after a normal stop, 1 after an error."""
    if "--version" in (sys.argv[1:] if argv is None else argv):
        _write_version()
        return 0
    _ensure_streams()
    args = _parse(argv)
    if args.data is not None:
        os.environ[paths.ENV_VAR] = str(args.data.resolve())
    data_dir = paths.data_dir()
    log = _Log(data_dir)
    try:
        return _run(args, data_dir, log)
    except Exception:
        logger.exception("The launcher failed")
        return 1
    finally:
        log.close()


def _run(args: argparse.Namespace, data_dir: Path, log: _Log) -> int:
    from chess_coach.launcher import tray
    from chess_coach.settings import Settings
    from chess_coach.web import server

    settings = Settings.load()
    port = args.port if args.port is not None else int(settings.get("ui.port"))
    lock_seconds = float(settings.get("app.start_lock_seconds"))
    timeout = float(settings.get("app.instance_timeout_seconds"))
    logger.info("Chess Coach launcher, data folder %s", data_dir)

    try:
        with instance.start_lock(data_dir, lock_seconds):
            record = instance.read(data_dir)
            if record is not None and instance.alive(record, timeout):
                # A click means "show it", also with --background.
                address = f"http://{instance.HOST}:{record['port']}/"
                logger.info("Already running at %s; opening the browser", address)
                webbrowser.open(address)
                return 0
            if record is not None or (data_dir / instance.FILE_NAME).exists():
                logger.info("Removing a stale %s", instance.FILE_NAME)
                instance.remove(data_dir, record["token"] if record else None)
            log.start_file()
            running = server.prepare(port, open_browser=not args.background, log_config=uvicorn_log_config())
            thread = threading.Thread(target=_serve, args=(running,), name="coach-server", daemon=False)
            thread.start()
            if not _wait_started(running, thread, lock_seconds):
                logger.error("The server did not start within %g s", lock_seconds)
                running.shutdown()
                thread.join()
                return 1
    except TimeoutError as error:
        logger.error("%s", error)
        return 1
    logger.info("Serving at %s", running.address)

    def on_open() -> None:
        webbrowser.open(running.address)

    def on_quit() -> None:
        running.shutdown()

    code = 0
    try:
        tray.run(running, on_open, on_quit)
    except Exception:
        logger.exception("The tray icon failed")
        code = 1
    finally:
        running.shutdown()
        thread.join()
    logger.info("Stopped")
    return code
