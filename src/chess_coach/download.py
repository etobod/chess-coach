"""Streaming a file to disk with progress, shared by the engine setup and the app update."""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Callable

import httpx


def stream_to_file(
    open_stream: Callable[[str], AbstractContextManager[httpx.Response]],
    url: str,
    target: Path,
    progress: Callable[[int, int], Any],
    error: type[Exception],
    what: str,
    size: int = 0,
    failures: tuple[type[BaseException], ...] = (),
) -> None:
    """Write the body at `url` to `target`, calling `progress(done, total)`.

    `open_stream(url)` gives the streamed response. A failure of the request (an
    `httpx.HTTPError` or one of `failures`) or a body shorter than the announced size
    raises `error` with a message naming `what`.
    """
    total = size
    done = 0
    try:
        with open_stream(url) as response, open(target, "wb") as handle:
            total = size or int(response.headers.get("Content-Length") or 0)
            progress(done, total)
            for chunk in response.iter_bytes():
                handle.write(chunk)
                done += len(chunk)
                progress(done, max(total, done))
    except (httpx.HTTPError, *failures) as failure:
        raise error(f"the {what} download failed: {failure}; try again") from None
    if total and done != total:
        raise error(f"the {what} download stopped at {done} of {total} bytes; try again")
