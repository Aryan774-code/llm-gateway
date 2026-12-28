"""Error mapping checked against the real ``anthropic`` SDK exception classes.

Needs the optional extra (``pip install -e ".[dev,anthropic]"``) and is skipped
without it. CI runs it in a job that sets ``LLM_GATEWAY_REQUIRE_ANTHROPIC=1``,
which turns a missing SDK into a failure, so the job cannot pass by skipping.
Nothing here opens a connection: the exceptions are built by hand.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from llm_gateway.config import Settings
from llm_gateway.providers import ProviderError, ProviderMessage, ProviderRequest, build_provider
from llm_gateway.providers.anthropic import AnthropicProvider, _translate_error

try:
    import anthropic
except ImportError:  # pragma: no cover - depends on the environment
    if os.environ.get("LLM_GATEWAY_REQUIRE_ANTHROPIC"):
        raise
    pytest.skip("the anthropic extra is not installed", allow_module_level=True)

# The SDK's HTTP library: httpx2 from SDK 1.0 on, httpx before that.
_http: Any
try:
    import httpx2 as _http
except ImportError:  # pragma: no cover - depends on the SDK version
    import httpx as _http  # type: ignore[no-redef]
_REQUEST = _http.Request("POST", "https://api.anthropic.com/v1/messages")


def _status_error(cls: type, status: int, headers: dict[str, str] | None = None) -> Exception:
    response = _http.Response(status, headers=headers or {}, request=_REQUEST)
    error: Exception = cls("secret upstream detail", response=response, body=None)
    return error


CASES: list[tuple[str, int, dict[str, str] | None, int, float | None]] = [
    ("BadRequestError", 400, None, 400, None),
    ("AuthenticationError", 401, None, 502, None),
    ("PermissionDeniedError", 403, None, 502, None),
    ("NotFoundError", 404, None, 502, None),
    ("UnprocessableEntityError", 422, None, 400, None),
    ("RateLimitError", 429, {"retry-after": "9"}, 429, 9.0),
    ("RateLimitError", 429, None, 429, None),
    ("InternalServerError", 500, None, 502, None),
    ("APIStatusError", 413, None, 413, None),
    ("APIStatusError", 529, {"retry-after": "2"}, 503, 2.0),
    ("APIStatusError", 503, None, 503, None),
    ("APIStatusError", 504, None, 504, None),
]


@pytest.mark.parametrize(("name", "upstream", "headers", "status", "retry_after"), CASES)
def test_status_errors(
    name: str, upstream: int, headers: dict[str, str] | None, status: int, retry_after: float | None
) -> None:
    translated = _translate_error(_status_error(getattr(anthropic, name), upstream, headers))
    assert isinstance(translated, ProviderError)
    assert (translated.status_code, translated.retry_after) == (status, retry_after)
    assert "secret upstream detail" not in translated.message


def test_timeout_is_a_504_and_connection_failure_a_503() -> None:
    # APITimeoutError is a kind of APIConnectionError, so the order of checks matters.
    assert issubclass(anthropic.APITimeoutError, anthropic.APIConnectionError)
    assert _translate_error(anthropic.APITimeoutError(request=_REQUEST)).status_code == 504
    assert _translate_error(anthropic.APIConnectionError(request=_REQUEST)).status_code == 503


def test_real_exceptions_are_translated_inside_complete() -> None:
    class Messages:
        def create(self, **_: Any) -> Any:
            raise _status_error(anthropic.RateLimitError, 429, {"retry-after": "4"})

    class Client:
        messages = Messages()

    request = ProviderRequest((ProviderMessage("user", "hi"),), max_tokens=5)
    with pytest.raises(ProviderError) as excinfo:
        AnthropicProvider(client=Client()).complete(request)
    assert (excinfo.value.status_code, excinfo.value.retry_after) == (429, 4.0)


def test_timeout_and_retries_reach_a_real_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder-not-a-real-key")
    settings = Settings(provider="anthropic", upstream_timeout_seconds=7.5, upstream_max_retries=0)
    client = build_provider(settings)._client  # type: ignore[attr-defined]
    assert isinstance(client, anthropic.Anthropic)
    assert client.timeout == 7.5
    assert client.max_retries == 0
