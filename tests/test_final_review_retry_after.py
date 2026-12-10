"""Regressions from final-review rounds 4–6 of plan 006: unusable `Retry-After` values."""

import httpx
import pytest

from chess_coach.settings import Settings
from chess_coach.sources import http

URL = "https://example.org/archive"


def _client(retry_after, slept, checkpoint=False):
    """A client whose server always answers 429 with the given `Retry-After`."""
    settings = Settings.load()
    settings.set("import.contact", "player@example.org")

    def handler(request):
        return httpx.Response(429, headers={"Retry-After": retry_after})

    client = http.PoliteClient(settings, None, transport=httpx.MockTransport(handler), sleep=slept.append)
    if checkpoint:
        client.checkpoint = lambda: None
        client.checkpoint_seconds = 1.0
    return client, settings


@pytest.mark.parametrize("checkpoint", [False, True])
def test_infinite_retry_after_falls_back_to_the_configured_wait(data_dir, checkpoint):
    slept = []
    client, settings = _client("inf", slept, checkpoint)
    with pytest.raises(http.RateLimited):
        client.get(URL)
    client.close()
    # Each retry waits the configured time, never forever.
    assert slept
    assert max(slept) <= float(settings.get("import.retry_wait_seconds"))


@pytest.mark.parametrize("value", ["1e12", "Fri, 31 Dec 9999 23:59:59 GMT"])
def test_huge_retry_after_fails_the_request_without_waiting(data_dir, value):
    slept = []
    client, settings = _client(value, slept)
    with pytest.raises(http.RateLimited):
        client.get(URL)
    client.close()
    assert sum(slept) <= float(settings.get("import.request_gap_seconds"))


def test_huge_retry_after_fails_a_download_without_waiting(data_dir):
    slept = []
    client, settings = _client("1e12", slept)
    with pytest.raises(http.RateLimited):
        with client.stream(URL):
            pass
    client.close()
    assert sum(slept) <= float(settings.get("import.request_gap_seconds"))
