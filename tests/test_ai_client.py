"""Plan 025 M1: the Claude client, tested with a fake SDK object (no network)."""

import json
from types import SimpleNamespace

import anthropic
import httpx
import httpx2
import pytest

from chess_coach.ai.client import AiError, ClaudeClient
from chess_coach.settings import Settings

# API assumptions kept in one place (the plan names the fields, not their
# attribute names): the parsed JSON is `Answer.data`, the token counts are
# `Answer.usage.input_tokens / output_tokens / cache_read_tokens /
# cache_write_tokens`, the cost is `Answer.cost_usd`, and the cause of an
# `AiError` is its `cause` attribute.
def _data(answer):
    return answer.data


def _usage(answer):
    usage = answer.usage
    return {
        "input": usage.input_tokens,
        "output": usage.output_tokens,
        "cache_read": usage.cache_read_tokens,
        "cache_write": usage.cache_write_tokens,
    }


def _cost(answer):
    return answer.cost_usd


SCHEMA = {
    "type": "object",
    "properties": {"category": {"type": "string"}, "explanation": {"type": "string"}},
    "required": ["category", "explanation"],
    "additionalProperties": False,
}


def _response(stop_reason="end_turn", text="{}", usage=(10, 20, 0, 0)):
    """A hand-made stand-in for an SDK `Message`."""
    input_tokens, output_tokens, cache_read, cache_write = usage
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
        ),
    )


class FakeSdk:
    """Records every `messages.stream` call; its stream gives a response or the call raises an error."""

    def __init__(self, response=None, error=None):
        self.calls = []
        self._response = response
        self._error = error
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return _FakeStream(self._response)


class _FakeStream:
    """A stand-in for the SDK's stream manager: a context manager whose stream returns the whole message."""

    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._response


def _settings(api_key="sk-test", model="claude-haiku-5-5", max_tokens=2000):
    settings = Settings.load()
    if api_key:
        settings.set("ai.api_key", api_key)
    settings.set("ai.model", model)
    settings.set("ai.max_tokens", max_tokens)
    return settings


def _request():
    return httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def test_ask_structured(data_dir):
    payload = {"category": "hanging_piece", "explanation": "The knight on f3 was left undefended."}
    sdk = FakeSdk(response=_response(text=json.dumps(payload), usage=(1000, 2000, 3000, 4000)))
    client = ClaudeClient(_settings(model="claude-haiku-5-5", max_tokens=2000), sdk=sdk)

    answer = client.ask("system text", "user text", SCHEMA)

    assert len(sdk.calls) == 1
    sent = sdk.calls[0]
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["max_tokens"] == 2000
    assert sent["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}

    assert _data(answer) == payload
    assert _usage(answer) == {"input": 1000, "output": 2000, "cache_read": 3000, "cache_write": 4000}
    # Haiku: $0.10 input and $0.50 output per million tokens; cache read and
    # write tokens are billed at the input price.
    expected = (1000 + 3000 + 4000) * 0.10 / 1_000_000 + 2000 * 0.50 / 1_000_000
    assert _cost(answer) == pytest.approx(expected)


def test_stop_reasons(data_dir):
    # The text is not JSON: a client that parsed it before checking the stop
    # reason would fail.
    refused_sdk = FakeSdk(response=_response(stop_reason="refusal", text="I can't help with that."))
    refused = ClaudeClient(_settings(), sdk=refused_sdk).ask("system", "user", SCHEMA)
    assert refused.status == "refused"

    truncated_sdk = FakeSdk(response=_response(stop_reason="max_tokens", text='{"category": "hang'))
    truncated = ClaudeClient(_settings(), sdk=truncated_sdk).ask("system", "user", SCHEMA)
    assert truncated.status == "truncated"


def test_errors_and_no_key(data_dir):
    errors = {
        "auth": anthropic.AuthenticationError(
            "invalid x-api-key",
            response=httpx.Response(401, request=_request()),
            body=None,
        ),
        "rate_limit": anthropic.RateLimitError(
            "rate limited",
            response=httpx.Response(429, request=_request()),
            body=None,
        ),
        "network": anthropic.APIConnectionError(request=_request()),
    }
    for cause, error in errors.items():
        sdk = FakeSdk(error=error)
        client = ClaudeClient(_settings(), sdk=sdk)
        with pytest.raises(AiError) as caught:
            client.ask("system", "user", SCHEMA)
        assert caught.value.cause == cause, cause
        assert len(sdk.calls) == 1, cause

    # No API key: refused before the SDK is called at all.
    sdk = FakeSdk(response=_response(text="{}"))
    client = ClaudeClient(_settings(api_key=""), sdk=sdk)
    with pytest.raises(AiError) as caught:
        client.ask("system", "user", SCHEMA)
    assert caught.value.cause == "no_key"
    assert sdk.calls == []



def test_long_answer_is_streamed(data_dir):
    """M1 code-review fix: the largest allowed `ai.max_tokens` reaches the API.

    The real SDK refuses a non-streaming call it expects to last over ten
    minutes with a plain ValueError; aimed at a closed local port with no
    retries, the call must get past that check and fail as a connection error.
    """
    settings = _settings(max_tokens=64000)
    real = anthropic.Anthropic(api_key="sk-test", base_url="http://127.0.0.1:9", max_retries=0)
    with pytest.raises(AiError) as caught:
        ClaudeClient(settings, sdk=real).ask("system", "user", SCHEMA)
    assert caught.value.cause == "network"


class _BrokenStream(_FakeStream):
    """A stream whose connection breaks while the answer is read."""

    def get_final_message(self):
        raise httpx2.ReadError("connection reset while reading the stream")


def test_stream_broken_mid_answer(data_dir):
    """M1 stuck point, fixed in M3: a transport error raised mid-stream is a `network` AiError.

    The SDK maps transport errors to `APIConnectionError` only while it opens the
    request; once the stream is open, the HTTP library's own error comes through.
    """
    sdk = FakeSdk(_response())
    sdk.messages = SimpleNamespace(stream=lambda **kwargs: _BrokenStream(None))
    try:
        ClaudeClient(_settings(), sdk=sdk).ask("system", "user", SCHEMA)
    except Exception as error:  # noqa: BLE001 - the type is what is checked
        assert isinstance(error, AiError), f"{type(error).__name__} escaped the client"
        assert error.cause == "network"
    else:
        raise AssertionError("a broken stream gave an answer")


def _stream_error(error_type):
    """The SDK's error for an `event: error` inside an open stream: built from the stream's 200 response."""
    sdk = anthropic.Anthropic(api_key="sk-test")
    response = httpx2.Response(200, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    body = {"type": "error", "error": {"type": error_type, "message": "mid-stream"}}
    return sdk._make_status_error(json.dumps(body), body=body, response=response)


class _ErrorStream(_FakeStream):
    def __init__(self, error):
        super().__init__(None)
        self._error = error

    def get_final_message(self):
        raise self._error


def test_stream_error_event_cause(data_dir):
    """M3 code-review fix: an error event inside an open stream keeps its cause, though its HTTP status is 200."""
    for error_type, cause in (("overloaded_error", "network"), ("api_error", "network"),
                              ("rate_limit_error", "rate_limit"), ("authentication_error", "auth"),
                              ("invalid_request_error", "bad_request")):
        error = _stream_error(error_type)
        assert error.status_code == 200
        sdk = FakeSdk(_response())
        sdk.messages = SimpleNamespace(stream=lambda error=error, **kwargs: _ErrorStream(error))
        with pytest.raises(AiError) as caught:
            ClaudeClient(_settings(), sdk=sdk).ask("system", "user", SCHEMA)
        assert caught.value.cause == cause, error_type
