"""Running the local site: the port, uvicorn and the browser."""

from __future__ import annotations

import socket
import webbrowser
from typing import Callable

import uvicorn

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


def run(port: int, open_browser: bool = True, echo: Callable[[str], None] = print) -> None:
    """Serve the site on 127.0.0.1 at `port` or the next free one, until "Quit app" or Ctrl+C."""
    from chess_coach import jobs
    from chess_coach.web.app import create_app

    actual = pick_port(port)
    address = f"http://{HOST}:{actual}/"
    holder: list[_Server] = []

    def shutdown() -> None:
        for server in holder:
            server.should_exit = True

    app = create_app(port=actual, shutdown=shutdown)
    config = uvicorn.Config(app, host=HOST, port=actual, log_level="warning")
    server = _Server(config, on_started=(lambda: webbrowser.open(address)) if open_browser else None)
    holder.append(server)
    echo(f"Chess Coach: {address}")
    jobs.start()
    try:
        server.run()
    finally:
        jobs.stop()
