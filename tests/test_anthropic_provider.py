"""Tests for the Anthropic adapter.

These never touch the network: the adapter is handed a stub client that
records the keyword arguments it would have sent to the Messages API.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from llm_gateway.config import Settings
from llm_gateway.providers import ProviderError, ProviderMessage, ProviderRequest, build_provider
from llm_gateway.providers.anthropic import FALLBACK_BETA, AnthropicProvider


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
    with pytest.raises(ProviderError) as excinfo:
        build_provider(Settings(provider="anthropic"))
    assert "ANTHROPIC_API_KEY" in excinfo.value.message
