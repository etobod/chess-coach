"""One polite HTTP client for every game source.

Requests go one at a time (a lock, even across threads), with a minimum gap
between them; `429 Too Many Requests` is waited out and retried; every request
carries a User-Agent with the contact from the settings (D-04). Conditional GET
sends the validators stored in `http_cache`, which are written only when the
caller calls `remember` after it saved what it read.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from typing import Callable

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


class RateLimited(RuntimeError):
    """The source kept answering `429` after every allowed retry."""


class HttpError(RuntimeError):
    """The source answered with an error status (not `429`)."""

    def __init__(self, url: str, status: int):
        super().__init__(f"{url} answered {status}")
        self.url = url
        self.status = status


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
        return max(0.0, float(value))
    except ValueError:
        pass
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
    ):
        self.settings = settings
        self.conn = conn
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._last_request: float | None = None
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

    def _wait_gap(self) -> None:
        gap = float(self.settings.get("import.request_gap_seconds"))
        if self._last_request is not None and gap > 0:
            remaining = gap - (self._clock() - self._last_request)
            if remaining > 0:
                self._sleep(remaining)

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
                self._wait_gap()
                try:
                    response = self._http.get(url, params=params, headers=request_headers)
                finally:
                    self._last_request = self._clock()
                if response.status_code == 429:
                    if attempt >= retries:
                        raise RateLimited(f"{url} answered 429 Too Many Requests {attempt + 1} times")
                    attempt += 1
                    wait = _retry_after(response)
                    if wait is None:
                        wait = float(self.settings.get("import.retry_wait_seconds"))
                    self._sleep(wait)
                    continue
                if response.status_code == 304 and conditional:
                    return NOT_MODIFIED
                if response.status_code >= 400:
                    raise HttpError(url, response.status_code)
                return response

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
