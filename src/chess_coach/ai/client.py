"""One structured question to the Claude API, with its token usage and cost.

The key comes only from the `ai.api_key` setting in the data folder (CLAUDE.md
Limits). The SDK object is injectable, so tests pass a fake and never reach the network.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import anthropic
import httpx2

from chess_coach.ai import models
from chess_coach.settings import Settings

CAUSES = ("no_key", "auth", "rate_limit", "bad_request", "network", "other")


class AiError(Exception):
    """A failed call; `cause` is one of `CAUSES`."""

    def __init__(self, cause: str, message: str = ""):
        super().__init__(f"{cause}: {message}" if message else cause)
        self.cause = cause


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class Answer:
    """`status` is `ok` (with `data`), `refused`, `truncated` or `invalid` (not a JSON object).

    Usage and cost are always set: every answer is paid for.
    """

    status: str
    model: str
    usage: Usage
    cost_usd: float
    data: dict[str, Any] | None = None
    text: str = ""


# The error types of the API's error body. An error inside an open answer stream comes with the
# stream's own HTTP 200, so only its type tells what happened.
_CAUSE_OF_TYPE = {
    "authentication_error": "auth", "permission_error": "auth", "billing_error": "auth",
    "rate_limit_error": "rate_limit",
    "invalid_request_error": "bad_request", "not_found_error": "bad_request",
    "overloaded_error": "network", "api_error": "network", "timeout_error": "network",
}


def _cause(error: Exception) -> str:
    if isinstance(error, anthropic.APIStatusError) and error.status_code < 400:
        return _CAUSE_OF_TYPE.get(getattr(error, "type", None) or "", "other")
    if isinstance(error, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "auth"
    if isinstance(error, anthropic.RateLimitError):
        return "rate_limit"
    if isinstance(error, (anthropic.BadRequestError, anthropic.NotFoundError, anthropic.UnprocessableEntityError,
                          anthropic.RequestTooLargeError)):
        return "bad_request"
    if isinstance(error, anthropic.APIConnectionError):  # includes timeouts
        return "network"
    if isinstance(error, anthropic.APIStatusError) and error.status_code >= 500:
        # Overloaded or down: a passing condition, like a lost connection.
        return "network"
    return "other"


def _usage(raw: Any) -> Usage:
    def count(name: str) -> int:
        return int(getattr(raw, name, 0) or 0)

    return Usage(input_tokens=count("input_tokens"), output_tokens=count("output_tokens"),
                 cache_read_tokens=count("cache_read_input_tokens"),
                 cache_write_tokens=count("cache_creation_input_tokens"))


class ClaudeClient:
    def __init__(self, settings: Settings, sdk: Any = None):
        self.settings = settings
        self._sdk = sdk

    def _client(self, key: str) -> Any:
        if self._sdk is None:
            self._sdk = anthropic.Anthropic(api_key=key)
        return self._sdk

    @property
    def model(self) -> str:
        return self.settings.get("ai.model")

    def ask(self, system: str, user: str | list[dict[str, Any]], schema: dict[str, Any]) -> Answer:
        """Ask one question whose answer must follow the JSON `schema`.

        `user` is the user message, or a whole message list for a follow-up.
        """
        key = self.settings.get("ai.api_key")
        if not key:
            raise AiError("no_key", "no Claude API key in the settings")
        model = self.model
        messages = [{"role": "user", "content": user}] if isinstance(user, str) else user
        try:
            # Streamed and read whole: the SDK refuses a non-streaming call whose `max_tokens` could take
            # over ten minutes, and keeps its own timeouts (a short connect) for a stream.
            with self._client(key).messages.stream(
                model=model,
                max_tokens=self.settings.get("ai.max_tokens"),
                system=system,
                messages=messages,
                output_config={"format": {"type": "json_schema", "schema": schema}},
            ) as stream:
                response = stream.get_final_message()
        except anthropic.AnthropicError as error:
            raise AiError(_cause(error), str(error)) from error
        except httpx2.TransportError as error:
            # Once the stream is open, a broken connection comes from the HTTP library itself.
            raise AiError("network", str(error)) from error

        usage = _usage(response.usage)
        cost = models.cost_usd(model, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                               usage.cache_write_tokens)
        text = next((block.text for block in response.content if getattr(block, "type", None) == "text"), "")
        if response.stop_reason == "refusal":
            return Answer(status="refused", model=model, usage=usage, cost_usd=cost, text=text)
        if response.stop_reason == "max_tokens":
            return Answer(status="truncated", model=model, usage=usage, cost_usd=cost, text=text)
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # Paid for but unusable: kept as an answer, so its spend is still recorded.
            return Answer(status="invalid", model=model, usage=usage, cost_usd=cost, text=text)
        return Answer(status="ok", model=model, usage=usage, cost_usd=cost, data=data, text=text)
