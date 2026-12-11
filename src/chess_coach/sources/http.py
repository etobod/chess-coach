"""One polite HTTP client for every game source.

Requests go one at a time (a lock per host, shared by every client of the process),
with a minimum gap between them; `429 Too Many Requests` is waited out and retried, and
no other client of the process sends to that host before the wait is over; every request
carries a User-Agent with the contact from the settings (D-04). Conditional GET
sends the validators stored in `http_cache`, which are written only when the
caller calls `remember` after it saved what it read.
"""

from __future__ import annotations

import contextlib
import math
import sqlite3
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from typing import Callable, Iterator

import httpx

from chess_coach import __version__
from chess_coach.settings import Settings

PROJECT_URL = "https://github.com/etobod/chess-coach"
# Printable ASCII kept as it is in the User-Agent contact.
_HEADER_SAFE = "".join(chr(code) for code in range(0x20, 0x7F) if chr(code) != "%")


class NotModified:
    """The answer to a conditional GET whose resource did not change (`304`)."""

    def __repr__(self) -> str:
        return "NOT_MODIFIED"


NOT_MODIFIED = NotModified()

# One lock per host for the whole process: two clients (the job worker's and a web
# request's account check) never send requests to the same source at once.
_HOST_LOCKS: dict[str, threading.Lock] = {}
_HOST_LOCKS_GUARD = threading.Lock()
# After a `429`: per host, the `time.monotonic()` moment before which no other client of the
# process sends to it, and the token of the client that got the answer (it waits on its own).
_HOST_NOT_BEFORE: dict[str, tuple[float, object]] = {}


def _host(url: str) -> str:
    return httpx.URL(url).host.lower()


def _host_lock(url: str) -> threading.Lock:
    with _HOST_LOCKS_GUARD:
        return _HOST_LOCKS.setdefault(_host(url), threading.Lock())


class RateLimited(RuntimeError):
    """The source kept answering `429` after every allowed retry."""


class SourceBusy(RuntimeError):
    """The source's host is busy or rate-limited for longer than this client waits (`host_wait`)."""


class HttpError(RuntimeError):
    """The source answered with an error status (not `429`)."""

    def __init__(self, url: str, status: int, headers: httpx.Headers | None = None):
        super().__init__(f"{url} answered {status}")
        self.url = url
        self.status = status
        self.headers = headers if headers is not None else httpx.Headers()


def user_agent(contact: str) -> str:
    """`chess-coach/<version> (+<project url>; contact: <contact>)`, without the contact part when empty."""
    # Header values are ASCII: other letters are percent-encoded, control characters dropped.
    contact = "".join(ch for ch in contact if ch.isprintable()).strip()
    contact = quote(contact, safe=_HEADER_SAFE)
    details = f"+{PROJECT_URL}; contact: {contact}" if contact else f"+{PROJECT_URL}"
    return f"chess-coach/{__version__} ({details})"


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds from a `Retry-After` header (a number or an HTTP date), or None."""
    value = response.headers.get("Retry-After")
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        # "inf" and "nan" parse as floats but are no usable wait.
        return max(0.0, seconds) if math.isfinite(seconds) else None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, moment.timestamp() - time.time())


class PoliteClient:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection | None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        host_wait: float | None = None,
    ):
        self.settings = settings
        self.conn = conn
        # Longest wait for a host another client is using; None waits as long as it takes.
        self.host_wait = host_wait
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._token = object()
        self._last_request: float | None = None
        # Called before each request attempt and, every `checkpoint_seconds`, during a wait;
        # it may raise to interrupt the caller's work (a cancelled or stopping job).
        self.checkpoint: Callable[[], None] | None = None
        self.checkpoint_seconds: float | None = None
        self._http = httpx.Client(
            transport=transport,
            headers={"User-Agent": user_agent(settings.get("import.contact"))},
            timeout=float(settings.get("import.request_timeout_seconds")),
            follow_redirects=True,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "PoliteClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextlib.contextmanager
    def _hold_host(self, url: str) -> Iterator[None]:
        """The host's lock for one request; `SourceBusy` when `host_wait` runs out first."""
        lock = _host_lock(url)
        timeout = -1 if self.host_wait is None else max(0.0, float(self.host_wait))
        if not lock.acquire(timeout=timeout):
            raise SourceBusy(f"{httpx.URL(url).host} is busy with another request")
        try:
            self._wait_host_window(url)
            yield
        finally:
            lock.release()

    def _wait_host_window(self, url: str) -> None:
        """Wait out a `429` another client of the process got from the host; `SourceBusy` past `host_wait`."""
        with _HOST_LOCKS_GUARD:
            entry = _HOST_NOT_BEFORE.get(_host(url))
        if entry is None or entry[1] is self._token:
            return
        remaining = entry[0] - time.monotonic()
        if remaining <= 0:
            return
        if self.host_wait is not None and remaining > float(self.host_wait):
            raise SourceBusy(f"{_host(url)} asked to wait {remaining:.0f} s (Too Many Requests)")
        self._pause(remaining)

    def _rate_limited(self, url: str, wait: float) -> float:
        """Record the host's `429` wait for the other clients; `SourceBusy` when it is over `host_wait`."""
        with _HOST_LOCKS_GUARD:
            _HOST_NOT_BEFORE[_host(url)] = (time.monotonic() + wait, self._token)
        if self.host_wait is not None and wait > float(self.host_wait):
            raise SourceBusy(f"{_host(url)} asked to wait {wait:.0f} s (Too Many Requests)")
        return wait

    def _answered(self, url: str) -> None:
        """The host answered without `429`: drop the wait this client recorded."""
        host = _host(url)
        with _HOST_LOCKS_GUARD:
            entry = _HOST_NOT_BEFORE.get(host)
            if entry is not None and entry[1] is self._token:
                del _HOST_NOT_BEFORE[host]

    def _validators(self, url: str) -> dict[str, str]:
        if self.conn is None:
            return {}
        row = self.conn.execute("SELECT etag, last_modified FROM http_cache WHERE url = ?", (url,)).fetchone()
        if row is None:
            return {}
        headers = {}
        if row[0]:
            headers["If-None-Match"] = row[0]
        if row[1]:
            headers["If-Modified-Since"] = row[1]
        return headers

    def _check(self) -> None:
        if self.checkpoint is not None:
            self.checkpoint()

    def _pause(self, seconds: float) -> None:
        """Sleep, calling the checkpoint every `checkpoint_seconds`, so a long 429 wait can be interrupted."""
        step = self.checkpoint_seconds
        if self.checkpoint is None or not step or step <= 0:
            self._sleep(seconds)
            return
        remaining = seconds
        while remaining > 0:
            self._sleep(min(step, remaining))
            remaining -= step
            self._check()

    def _retry_wait(self, url: str, response: httpx.Response) -> float:
        """The wait before retrying a `429`; `RateLimited` when the source asks for more than the configured maximum."""
        wait = _retry_after(response)
        if wait is None:
            return float(self.settings.get("import.retry_wait_seconds"))
        limit = float(self.settings.get("import.max_retry_after_seconds"))
        if wait > limit:
            raise RateLimited(f"{url} answered 429 Too Many Requests with Retry-After {wait:.0f} s, over {limit:.0f} s")
        return wait

    def _wait_gap(self) -> None:
        self._check()
        gap = float(self.settings.get("import.request_gap_seconds"))
        if self._last_request is not None and gap > 0:
            remaining = gap - (self._clock() - self._last_request)
            if remaining > 0:
                self._pause(remaining)
                self._check()

    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        conditional: bool = False,
    ) -> httpx.Response | NotModified:
        """GET the URL; a `304` to a conditional GET gives `NOT_MODIFIED`.

        Raises `RateLimited` after `import.max_retries` retries of `429`, and
        `HttpError` for any other error status.
        """
        request_headers = dict(headers or {})
        if conditional:
            request_headers.update(self._validators(url))
        retries = int(self.settings.get("import.max_retries"))
        with self._lock:
            attempt = 0
            while True:
                with self._hold_host(url):
                    self._wait_gap()
                    try:
                        response = self._http.get(url, params=params, headers=request_headers)
                    finally:
                        self._last_request = self._clock()
                if response.status_code == 429:
                    if attempt >= retries:
                        raise RateLimited(f"{url} answered 429 Too Many Requests {attempt + 1} times")
                    attempt += 1
                    # Waited out without the host lock; the other clients wait for the same moment.
                    self._pause(self._rate_limited(url, self._retry_wait(url, response)))
                    continue
                self._answered(url)
                if response.status_code == 304 and conditional:
                    return NOT_MODIFIED
                if response.status_code >= 400:
                    raise HttpError(url, response.status_code, response.headers)
                return response

    @contextlib.contextmanager
    def stream(self, url: str) -> Iterator[httpx.Response]:
        """A streaming GET: `with client.stream(url) as response: for chunk in response.iter_bytes(): ...`.

        The host lock is held until the block ends, so no other request to the
        source runs during a download. `429` is waited out as in `get`; any other error status
        raises `HttpError` before the block runs.
        """
        retries = int(self.settings.get("import.max_retries"))
        with self._lock:
            attempt = 0
            while True:
                with self._hold_host(url):
                    self._wait_gap()
                    try:
                        with self._http.stream("GET", url) as response:
                            if response.status_code == 429:
                                if attempt >= retries:
                                    raise RateLimited(f"{url} answered 429 Too Many Requests {attempt + 1} times")
                                wait = self._rate_limited(url, self._retry_wait(url, response))
                            else:
                                self._answered(url)
                                if response.status_code >= 400:
                                    raise HttpError(url, response.status_code, response.headers)
                                yield response
                                return
                    finally:
                        self._last_request = self._clock()
                attempt += 1
                self._pause(wait)

    def remember(self, url: str, response: httpx.Response) -> None:
        """Store the response's `ETag` / `Last-Modified`, after the caller saved what it read."""
        if self.conn is None:
            return
        etag = response.headers.get("ETag")
        last_modified = response.headers.get("Last-Modified")
        if not etag and not last_modified:
            self.conn.execute("DELETE FROM http_cache WHERE url = ?", (url,))
        else:
            self.conn.execute(
                "INSERT INTO http_cache (url, etag, last_modified) VALUES (?, ?, ?) "
                "ON CONFLICT (url) DO UPDATE SET etag = excluded.etag, last_modified = excluded.last_modified, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
                (url, etag, last_modified),
            )
        self.conn.commit()

    def forget(self, url: str) -> None:
        """Drop the validators of the URL, so the next conditional GET is a plain one."""
        if self.conn is None:
            return
        self.conn.execute("DELETE FROM http_cache WHERE url = ?", (url,))
        self.conn.commit()
