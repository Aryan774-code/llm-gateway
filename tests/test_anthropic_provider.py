"""Tests for the Anthropic adapter.

These never touch the network: the adapter is handed a stub client that
records the keyword arguments it would have sent to the Messages API.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from llm_gateway.config import ConfigError, Settings
from llm_gateway.providers import ProviderError, ProviderMessage, ProviderRequest, build_provider
from llm_gateway.providers.anthropic import FALLBACK_BETA, AnthropicProvider, _translate_error


class StubMessages:
    """Stands in for ``client.messages``; returns a canned response."""

    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._response = response
        self._error = error

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


class StubClient:
    """Stands in for ``anthropic.Anthropic``."""

    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.messages = StubMessages(response, error)
        self.beta = SimpleNamespace(messages=StubMessages(response, error))


def _response(stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        model="claude-sonnet-5-6",
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text="Paris."),
        ],
        usage=SimpleNamespace(input_tokens=12, output_tokens=3),
    )


def _request() -> ProviderRequest:
    return ProviderRequest(
        (
            ProviderMessage("system", "Be brief."),
            ProviderMessage("user", "Capital of France?"),
        ),
        max_tokens=256,
    )


def test_builds_messages_api_params_and_parses_response() -> None:
    stub = StubClient(_response())
    provider = AnthropicProvider(client=stub)

    result = provider.complete(_request())

    assert stub.messages.calls == [
        {
            "model": "claude-sonnet-5-6",
            "max_tokens": 256,
            "system": "Be brief.",
            "messages": [{"role": "user", "content": "Capital of France?"}],
            "output_config": {"effort": "medium"},
        }
    ]
    assert stub.beta.messages.calls == []
    assert result.content == "Paris."
    assert result.finish_reason == "end_turn"
    assert (result.input_tokens, result.output_tokens) == (12, 3)


def test_model_and_effort_are_configurable() -> None:
    stub = StubClient(_response())
    AnthropicProvider(model="another-model", client=stub, effort="").complete(_request())
    (call,) = stub.messages.calls
    assert call["model"] == "another-model"
    assert "output_config" not in call


def test_refusal_is_reported_as_a_finish_reason() -> None:
    refusal = _response(stop_reason="refusal")
    refusal.content = []
    result = AnthropicProvider(client=StubClient(refusal)).complete(_request())
    assert result.finish_reason == "refusal"
    assert result.content == ""


def test_refusal_fallback_uses_the_beta_endpoint() -> None:
    stub = StubClient(_response())
    AnthropicProvider(client=stub, refusal_fallback=True).complete(_request())
    assert stub.messages.calls == []
    (call,) = stub.beta.messages.calls
    assert call["betas"] == [FALLBACK_BETA]
    assert call["fallbacks"] == "default"


def test_system_only_conversation_is_rejected_before_any_call() -> None:
    stub = StubClient(_response())
    request = ProviderRequest((ProviderMessage("system", "Be brief."),), max_tokens=10)
    with pytest.raises(ProviderError) as excinfo:
        AnthropicProvider(client=stub).complete(request)
    assert excinfo.value.status_code == 422
    assert stub.messages.calls == []


def test_upstream_failures_are_wrapped_without_leaking_details() -> None:
    stub = StubClient(error=RuntimeError("secret upstream detail"))
    with pytest.raises(ProviderError) as excinfo:
        AnthropicProvider(client=stub).complete(_request())
    assert excinfo.value.status_code == 502
    assert "secret upstream detail" not in excinfo.value.message


def test_missing_api_key_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no key the provider must refuse to start, before any client exists.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        build_provider(Settings(provider="anthropic"))
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        Settings.from_env({"GATEWAY_PROVIDER": "anthropic"})
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        Settings.from_env({"GATEWAY_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "  "})


def test_requested_model_overrides_the_configured_one() -> None:
    stub = StubClient(_response())
    request = ProviderRequest(
        (ProviderMessage("user", "Capital of France?"),), max_tokens=10, model="other-model"
    )
    AnthropicProvider(client=stub).complete(request)
    assert stub.messages.calls[0]["model"] == "other-model"


def _fake_sdk() -> ModuleType:
    """A stand-in ``anthropic`` module with the SDK's exception hierarchy.

    The real classes are exercised in ``test_anthropic_sdk_errors.py``, which
    needs the optional extra. This keeps the mapping covered without it.
    """
    sdk = ModuleType("anthropic")

    class APIError(Exception):
        pass

    class APIConnectionError(APIError):
        pass

    class APITimeoutError(APIConnectionError):
        pass

    class APIStatusError(APIError):
        def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
            super().__init__(f"upstream said {status_code}: secret upstream detail")
            self.status_code = status_code
            self.response = SimpleNamespace(headers=headers or {})

    class Anthropic:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    sdk.APIError = APIError  # type: ignore[attr-defined]
    sdk.APIConnectionError = APIConnectionError  # type: ignore[attr-defined]
    sdk.APITimeoutError = APITimeoutError  # type: ignore[attr-defined]
    sdk.APIStatusError = APIStatusError  # type: ignore[attr-defined]
    sdk.Anthropic = Anthropic  # type: ignore[attr-defined]
    sdk.AsyncAnthropic = type("AsyncAnthropic", (Anthropic,), {})  # type: ignore[attr-defined]
    for name in (
        "RateLimitError",
        "AuthenticationError",
        "PermissionDeniedError",
        "NotFoundError",
        "BadRequestError",
    ):
        setattr(sdk, name, type(name, (APIStatusError,), {}))
    return sdk


@pytest.fixture
def fake_sdk(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    sdk = _fake_sdk()
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    return sdk


def test_timeout_and_retries_reach_the_sdk_client(
    fake_sdk: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    settings = Settings.from_env(
        {
            "GATEWAY_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": "placeholder",
            "GATEWAY_UPSTREAM_TIMEOUT_SECONDS": "7.5",
            "GATEWAY_UPSTREAM_MAX_RETRIES": "0",
        }
    )
    provider = build_provider(settings)
    assert provider._client.kwargs == {  # type: ignore[attr-defined]
        "api_key": "placeholder",
        "timeout": 7.5,
        "max_retries": 0,
    }
    # The streaming client is built with the same key and limits.
    assert type(provider._async_client).__name__ == "AsyncAnthropic"  # type: ignore[attr-defined]
    assert provider._async_client.kwargs == provider._client.kwargs  # type: ignore[attr-defined]
    defaults = build_provider(Settings(provider="anthropic"))
    assert defaults._client.kwargs["timeout"] == 120.0  # type: ignore[attr-defined]
    assert defaults._client.kwargs["max_retries"] == 2  # type: ignore[attr-defined]


def test_sdk_errors_map_to_statuses_that_keep_their_meaning(fake_sdk: ModuleType) -> None:
    def translate(name: str, *args: Any) -> tuple[int, float | None]:
        error = _translate_error(getattr(fake_sdk, name)(*args))
        assert "secret upstream detail" not in error.message
        return error.status_code, error.retry_after

    assert translate("APITimeoutError") == (504, None)
    assert translate("APIConnectionError") == (503, None)
    assert translate("RateLimitError", 429, {"retry-after": "12"}) == (429, 12.0)
    assert translate("RateLimitError", 429) == (429, None)
    assert translate("RateLimitError", 429, {"retry-after": "soon"}) == (429, None)
    assert translate("RateLimitError", 429, {"retry-after": "-5"}) == (429, None)
    assert translate("RateLimitError", 429, {"retry-after": "999999"}) == (429, 3600.0)
    assert translate("BadRequestError", 400) == (400, None)
    assert translate("APIStatusError", 422) == (400, None)
    assert translate("APIStatusError", 413) == (413, None)
    assert translate("APIStatusError", 408) == (504, None)
    assert translate("APIStatusError", 529, {"retry-after": "3"}) == (503, 3.0)
    assert translate("APIStatusError", 500) == (502, None)
    # The gateway's own credentials or model name: not something the caller can fix.
    assert translate("AuthenticationError", 401) == (502, None)
    assert translate("PermissionDeniedError", 403) == (502, None)
    assert translate("NotFoundError", 404) == (502, None)
    assert _translate_error(RuntimeError("x")).status_code == 502


def test_translated_errors_come_out_of_complete(fake_sdk: ModuleType) -> None:
    stub = StubClient(error=fake_sdk.APITimeoutError())
    with pytest.raises(ProviderError) as excinfo:
        AnthropicProvider(client=stub).complete(_request())
    assert excinfo.value.status_code == 504
