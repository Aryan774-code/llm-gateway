"""``POST /v1/messages``: the Anthropic Messages API served by the gateway.

The official ``anthropic`` SDK is pointed at the application in-process, so
these tests exercise the same client code a real caller runs. Nothing leaves
the machine: the provider is the mock, or a scripted one defined here.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import anthropic
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.logging_setup import LOGGER_NAME, JsonFormatter
from llm_gateway.messages_api import (
    StreamAccumulator,
    encode_event,
    message_body,
    passthrough_params,
    replay_events,
)
from llm_gateway.providers import (
    MockProvider,
    ProviderError,
    ProviderRequest,
    ProviderResult,
    StreamEvent,
)

BASE_URL = "http://gateway.test"
HELLO = [{"role": "user", "content": "hello there friend"}]


def sdk(http: TestClient, key: str = "alice-secret", **options: Any) -> anthropic.Anthropic:
    """The official client, sending its requests into the application."""
    return anthropic.Anthropic(
        api_key=key, base_url=BASE_URL, http_client=http, max_retries=0, **options
    )


@pytest.fixture
def http(make_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    with TestClient(make_app(), base_url=BASE_URL) as test_client:
        yield test_client


def usage_of(http: TestClient, key: str = "alice-secret") -> dict[str, Any]:
    return http.get("/v1/usage", headers={"x-api-key": key}).json()


def sse_events(text: str) -> list[dict[str, Any]]:
    """Parse a server-sent event body, checking each event name matches its data."""
    events = []
    for chunk in text.split("\n\n"):
        if not chunk.strip():
            continue
        name_line, data_line = chunk.split("\n")
        assert name_line.startswith("event: ") and data_line.startswith("data: ")
        data = json.loads(data_line[len("data: ") :])
        assert data["type"] == name_line[len("event: ") :]
        events.append(data)
    return events


def raw_stream(http: TestClient, body: dict[str, Any], **headers: str) -> Any:
    return http.post(
        "/v1/messages",
        json={"model": "mock-1", "max_tokens": 100, "stream": True, **body},
        headers={"x-api-key": "alice-secret", **headers},
    )


# --- plain requests ---------------------------------------------------------


def test_the_sdk_gets_a_message_in_the_documented_shape(http: TestClient) -> None:
    message = sdk(http).messages.create(model="mock-1", max_tokens=50, messages=HELLO)
    assert message.type == "message" and message.role == "assistant"
    assert message.model == "mock-1"
    assert [(b.type, b.text) for b in message.content] == [
        ("text", "[mock] You said: hello there friend")
    ]
    assert message.stop_reason == "end_turn" and message.stop_sequence is None
    assert (message.usage.input_tokens, message.usage.output_tokens) == (3, 6)
    # The message ID is the gateway's request ID, which the SDK also reads
    # from the ``request-id`` header.
    assert message.id == f"msg_{message._request_id}"


def test_raw_body_has_exactly_the_message_fields(http: TestClient) -> None:
    response = http.post(
        "/v1/messages",
        json={"model": "mock-1", "max_tokens": 50, "messages": HELLO},
        headers={"x-api-key": "alice-secret"},
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "id", "type", "role", "model", "content", "stop_reason", "stop_sequence", "usage"
    }  # fmt: skip
    assert response.headers["request-id"] == response.headers["x-request-id"]
    assert response.headers["x-cache"] == "MISS"
    assert response.headers["x-ratelimit-remaining"] == "99"


@pytest.mark.parametrize(
    "headers",
    [{"x-api-key": "alice-secret"}, {"Authorization": "Bearer alice-secret"}],
    ids=["x-api-key", "bearer"],
)
def test_both_ways_of_sending_the_key_work(http: TestClient, headers: dict[str, str]) -> None:
    response = http.post(
        "/v1/messages",
        json={"model": "mock-1", "max_tokens": 5, "messages": HELLO},
        headers=headers,
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"x-api-key": "wrong-key"},
        {"Authorization": "Bearer wrong-key"},
        {"Authorization": "Bearer wrong-key", "x-api-key": "also-wrong"},
        {},
    ],
    ids=["x-api-key", "bearer", "both", "none"],
)
def test_a_wrong_or_missing_key_in_either_header_is_401(
    http: TestClient, provider: MockProvider, headers: dict[str, str]
) -> None:
    response = http.post(
        "/v1/messages",
        json={"model": "mock-1", "max_tokens": 5, "messages": HELLO},
        headers=headers,
    )
    assert response.status_code == 401
    assert response.json()["error"] == {
        "type": "authentication_error",
        "message": "Missing or invalid API key",
    }
    assert "wrong" not in response.text
    assert provider.calls == 0


def test_the_header_the_installed_sdk_really_sends_is_accepted(http: TestClient) -> None:
    """Pins down what the official client does, whichever header that is.

    SDK 2.25.0 was seen to send the key as ``Authorization: Bearer``; the
    Messages API documentation shows ``x-api-key``. The gateway takes both, so
    this passes with either, and fails if an SDK sends the key somewhere else.
    """
    seen: list[dict[str, str]] = []
    original = http.send

    def spy(request: Any, **options: Any) -> Any:
        seen.append({name.lower(): value for name, value in request.headers.items()})
        return original(request, **options)

    http.send = spy  # type: ignore[method-assign]
    message = sdk(http).messages.create(model="mock-1", max_tokens=5, messages=HELLO)
    assert message.type == "message"
    sent = seen[-1]
    carriers = [
        name
        for name, value in sent.items()
        if value in ("alice-secret", "Bearer alice-secret")
    ]
    assert carriers and set(carriers) <= {"authorization", "x-api-key"}, sorted(sent)


def test_system_and_text_blocks_are_read(http: TestClient, provider: MockProvider) -> None:
    seen: list[ProviderRequest] = []
    original = provider.complete
    provider.complete = lambda request: seen.append(request) or original(request)  # type: ignore[method-assign,func-returns-value]
    message = sdk(http).messages.create(
        model="mock-1",
        max_tokens=50,
        system=[{"type": "text", "text": "Be brief."}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "two words"}]}],
        metadata={"user_id": "u1"},
    )
    assert message.content[0].text == "[mock] You said: two words"
    request = seen[0]
    assert [(m.role, m.content) for m in request.messages] == [
        ("system", "Be brief."),
        ("user", "two words"),
    ]
    # Everything the caller sent is handed to the provider untouched.
    assert request.params is not None
    assert request.params["metadata"] == {"user_id": "u1"}
    assert request.params["system"] == [{"type": "text", "text": "Be brief."}]
    assert not {"model", "max_tokens", "stream"} & set(request.params)


def test_usage_cache_and_bypass_work_as_on_chat(http: TestClient, provider: MockProvider) -> None:
    client = sdk(http)
    first = client.messages.with_raw_response.create(model="mock-1", max_tokens=50, messages=HELLO)
    second = client.messages.with_raw_response.create(model="mock-1", max_tokens=50, messages=HELLO)
    assert (first.headers["x-cache"], second.headers["x-cache"]) == ("MISS", "HIT")
    assert second.parse().content == first.parse().content
    assert provider.calls == 1
    usage = usage_of(http)
    assert (usage["requests"], usage["cache_hits"]) == (2, 1)
    assert (usage["input_tokens"], usage["output_tokens"]) == (3, 6)
    bypass = client.messages.with_raw_response.create(
        model="mock-1", max_tokens=50, messages=HELLO, extra_headers={"X-Gateway-Cache": "bypass"}
    )
    assert bypass.headers["x-cache"] == "MISS" and provider.calls == 2
    assert usage_of(http)["input_tokens"] == 6


def test_every_passed_on_field_is_part_of_the_cache_key(
    http: TestClient, provider: MockProvider
) -> None:
    client = sdk(http)
    client.messages.create(model="mock-1", max_tokens=50, messages=HELLO)
    client.messages.create(model="mock-1", max_tokens=50, messages=HELLO, system="Other rules.")
    client.messages.create(
        model="mock-1",
        max_tokens=50,
        messages=HELLO,
        tools=[{"name": "t", "description": "d", "input_schema": {"type": "object"}}],
    )
    assert provider.calls == 3


def test_a_cached_answer_is_not_shared_with_another_client(
    http: TestClient, provider: MockProvider
) -> None:
    sdk(http).messages.create(model="mock-1", max_tokens=50, messages=HELLO)
    sdk(http, "bob-secret").messages.create(model="mock-1", max_tokens=50, messages=HELLO)
    assert provider.calls == 2


# --- errors -----------------------------------------------------------------


def test_bad_key_is_an_authentication_error(http: TestClient) -> None:
    with pytest.raises(anthropic.AuthenticationError) as caught:
        sdk(http, "wrong").messages.create(model="mock-1", max_tokens=5, messages=HELLO)
    error = caught.value
    assert error.status_code == 401
    assert error.body == {
        "type": "error",
        "error": {"type": "authentication_error", "message": "Missing or invalid API key"},
        "request_id": error.response.headers["request-id"],
    }
    assert "wrong" not in error.response.text


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"model": "mock-1", "messages": HELLO}, "max_tokens: Field required"),
        ({"max_tokens": 5, "messages": HELLO}, "model: Field required"),
        ({"model": "mock-1", "max_tokens": 5, "messages": []}, "messages:"),
        ({"model": "mock-1", "max_tokens": 0, "messages": HELLO}, "max_tokens:"),
        (
            {"model": "mock-1", "max_tokens": 5, "messages": [{"role": "tool", "content": "x"}]},
            "messages.0.role:",
        ),
    ],
)
def test_invalid_bodies_are_400_invalid_request(
    http: TestClient, body: dict[str, Any], fragment: str
) -> None:
    response = http.post("/v1/messages", json=body, headers={"x-api-key": "alice-secret"})
    assert response.status_code == 400
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "invalid_request_error"
    assert fragment in payload["error"]["message"]
    assert payload["request_id"] == response.headers["request-id"]


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b"not json",
        b'{"model":"mock-1","max_tokens":5,"temperature":NaN,"messages":[{"role":"user","content":"x"}]}',
        b'{"model":"mock-1","max_tokens":5,"temperature":1e999,"messages":[{"role":"user","content":"x"}]}',
        b'{"model":"mock-1","max_tokens":5,"metadata":{"a":[-1E400]},"messages":[{"role":"user","content":"x"}]}',
        b'{"model":"mock-1","max_tokens":5,"messages":[{"role":"user","content":"\\ud800"}]}',
    ],
)
def test_unusable_json_is_400_never_500(http: TestClient, raw: bytes) -> None:
    response = http.post("/v1/messages", content=raw, headers={"x-api-key": "alice-secret"})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "invalid_request_error"
    # Where and why, never what was sent.
    assert len(response.content) < 600


def test_ordinary_numbers_are_passed_on_as_they_are() -> None:
    raw = b'{"model":"m","max_tokens":5,"temperature":0.5,"a":1e3,"b":1e-999,"c":12345678901234567890}'
    assert passthrough_params(raw) == {"temperature": 0.5, "a": 1000.0, "b": 0.0, "c": 12345678901234567890}


def test_an_unknown_cache_header_value_is_refused(http: TestClient) -> None:
    response = http.post(
        "/v1/messages",
        json={"model": "mock-1", "max_tokens": 5, "messages": HELLO},
        headers={"x-api-key": "alice-secret", "X-Gateway-Cache": "nope"},
    )
    assert response.status_code == 400
    assert "X-Gateway-Cache" in response.json()["error"]["message"]


def test_model_rules_are_a_permission_error(http: TestClient) -> None:
    with pytest.raises(anthropic.PermissionDeniedError) as caught:
        sdk(http).messages.create(model="claude-opus-5-6", max_tokens=5, messages=HELLO)
    assert caught.value.body["error"]["type"] == "permission_error"  # type: ignore[index]


def test_rate_limit_is_429_with_retry_after(make_app: Callable[..., FastAPI]) -> None:
    app = make_app(rate_limit_capacity=1, rate_limit_refill_per_sec=0.5)
    with TestClient(app, base_url=BASE_URL) as http:
        client = sdk(http)
        client.messages.create(model="mock-1", max_tokens=5, messages=HELLO)
        with pytest.raises(anthropic.RateLimitError) as caught:
            client.messages.create(model="mock-1", max_tokens=5, messages=HELLO)
    error = caught.value
    assert error.status_code == 429
    assert error.body["error"] == {  # type: ignore[index]
        "type": "rate_limit_error",
        "message": "Rate limit exceeded",
    }
    assert error.response.headers["retry-after"] == "2"
    # A short wait helps here, so the SDK is left free to retry.
    assert "x-should-retry" not in error.response.headers


def test_spent_budget_is_429_and_tells_the_sdk_not_to_retry(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC).timestamp()
    app = make_app(key_monthly_tokens={"alice": 5}, wall_clock=lambda: now)
    with TestClient(app, base_url=BASE_URL) as http:
        # Retries left on: without the header the SDK would wait and try again.
        client = anthropic.Anthropic(
            api_key="alice-secret", base_url=BASE_URL, http_client=http, max_retries=2
        )
        client.messages.create(model="mock-1", max_tokens=50, messages=HELLO)
        with pytest.raises(anthropic.RateLimitError) as caught:
            client.messages.create(
                model="mock-1", max_tokens=50, messages=[{"role": "user", "content": "other"}]
            )
        assert caught.value.body["error"]["message"] == "Monthly token budget exceeded"  # type: ignore[index]
        assert caught.value.response.headers["x-should-retry"] == "false"
        assert int(caught.value.response.headers["retry-after"]) > 3600
        assert provider.calls == 1
        # A stream is refused the same way, before any event is sent.
        refused = raw_stream(http, {"messages": [{"role": "user", "content": "third"}]})
        assert refused.status_code == 429
        assert refused.headers["content-type"] == "application/json"
        assert refused.json()["error"]["type"] == "rate_limit_error"


def test_too_large_a_body_is_413_in_the_messages_shape(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(max_body_bytes=200), base_url=BASE_URL) as http:
        response = http.post(
            "/v1/messages",
            json={"model": "mock-1", "max_tokens": 5, "messages": [{"role": "user", "content": "x" * 500}]},
            headers={"x-api-key": "alice-secret"},
        )
        assert response.status_code == 413
        assert response.json()["error"]["type"] == "request_too_large"
        assert response.json()["request_id"] == response.headers["request-id"]
        chunked = http.post(  # no declared length: refused while it is being read
            "/v1/messages",
            content=iter([b"x" * 150, b"x" * 150]),
            headers={"x-api-key": "alice-secret", "X-Request-ID": "mine-1"},
        )
        assert chunked.status_code == 413 and chunked.json()["request_id"] == "mine-1"
        # The other endpoint keeps its own shape.
        chat = http.post("/v1/chat", content=b"x" * 500, headers={"x-api-key": "alice-secret"})
        assert chat.status_code == 413 and set(chat.json()) == {"detail"}


class FailingProvider(MockProvider):
    """Fails every call with the given error."""

    def __init__(self, error: ProviderError) -> None:
        super().__init__()
        self.error = error

    def complete(self, request: ProviderRequest) -> ProviderResult:
        raise self.error

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        raise self.error
        yield {}  # pragma: no cover - makes this an async generator


@pytest.mark.parametrize(
    ("status", "error_class", "kind"),
    [
        (502, anthropic.InternalServerError, "api_error"),
        (503, anthropic.InternalServerError, "overloaded_error"),
        (504, anthropic.InternalServerError, "timeout_error"),
        (400, anthropic.BadRequestError, "invalid_request_error"),
        (429, anthropic.RateLimitError, "rate_limit_error"),
    ],
)
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_upstream_failures_keep_their_status_and_type(
    make_app: Callable[..., FastAPI],
    status: int,
    error_class: type[Exception],
    kind: str,
    stream: bool,
) -> None:
    failing = FailingProvider(ProviderError("upstream said no", status_code=status, retry_after=7))
    with TestClient(make_app(provider=failing), base_url=BASE_URL) as http:
        with pytest.raises(error_class) as caught:
            sdk(http).messages.create(model="mock-1", max_tokens=5, messages=HELLO, stream=stream)
        error: Any = caught.value
        assert error.status_code == status
        assert error.body["error"] == {"type": kind, "message": "upstream said no"}
        assert error.response.headers["retry-after"] == "7"
        assert usage_of(http)["requests"] == 0


def test_a_gateway_fault_is_500_api_error(make_app: Callable[..., FastAPI]) -> None:
    class Broken(MockProvider):
        def complete(self, request: ProviderRequest) -> ProviderResult:
            raise RuntimeError("secret internal detail")

    with TestClient(
        make_app(provider=Broken()), base_url=BASE_URL, raise_server_exceptions=False
    ) as http, pytest.raises(anthropic.InternalServerError) as caught:
        sdk(http).messages.create(model="mock-1", max_tokens=5, messages=HELLO)
    error: Any = caught.value
    assert error.status_code == 500
    assert error.body["error"] == {"type": "api_error", "message": "Internal server error"}
    assert "secret internal detail" not in error.response.text


def test_chat_errors_keep_their_old_shape(http: TestClient) -> None:
    assert http.post("/v1/chat", json={}).json() == {"detail": "Missing or invalid API key"}
    invalid = http.post("/v1/chat", json={}, headers={"x-api-key": "alice-secret"})
    assert invalid.status_code == 422 and isinstance(invalid.json()["detail"], list)
    assert http.get("/nowhere").json() == {"detail": "Not Found"}


# --- streaming --------------------------------------------------------------


def test_stream_events_arrive_in_the_documented_order(http: TestClient) -> None:
    response = raw_stream(http, {"messages": HELLO})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-cache"] == "MISS"
    events = sse_events(response.text)
    kinds = [event["type"] for event in events]
    assert kinds == [
        "message_start",
        "content_block_start",
        *["content_block_delta"] * 6,
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    start = events[0]["message"]
    assert start["id"] == f"msg_{response.headers['request-id']}"
    assert start["content"] == [] and start["stop_reason"] is None
    assert start["usage"] == {"input_tokens": 3, "output_tokens": 0}
    assert events[1] == {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    }
    text = "".join(event["delta"]["text"] for event in events if event["type"] == "content_block_delta")
    assert text == "[mock] You said: hello there friend"
    assert events[-2] == {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 6},
    }


def test_the_sdk_stream_helper_builds_the_same_message(http: TestClient) -> None:
    client = sdk(http)
    plain = client.messages.create(
        model="mock-1", max_tokens=50, messages=HELLO, extra_headers={"X-Gateway-Cache": "bypass"}
    )
    with client.messages.stream(
        model="mock-1", max_tokens=50, messages=HELLO, extra_headers={"X-Gateway-Cache": "bypass"}
    ) as stream:
        pieces = list(stream.text_stream)
        final = stream.get_final_message()
    assert "".join(pieces) == plain.content[0].text
    assert len(pieces) == 6
    assert final.content[0].text == plain.content[0].text
    assert final.stop_reason == plain.stop_reason == "end_turn"
    assert final.usage.input_tokens == plain.usage.input_tokens == 3
    assert final.usage.output_tokens == plain.usage.output_tokens == 6


def test_a_stream_is_billed_from_its_final_usage_event(http: TestClient) -> None:
    raw_stream(http, {"messages": HELLO})
    usage = usage_of(http)
    assert (usage["requests"], usage["cache_hits"]) == (1, 0)
    assert (usage["input_tokens"], usage["output_tokens"]) == (3, 6)
    metrics = http.app.state.metrics.render()  # type: ignore[attr-defined]
    assert 'gateway_streams_total{outcome="completed"} 1' in metrics
    assert 'gateway_tokens_total{provider="mock",model="mock-1",type="output"} 6' in metrics


def test_a_truncated_stream_reports_max_tokens_and_is_not_cached(
    http: TestClient, provider: MockProvider
) -> None:
    for _ in range(2):
        events = sse_events(raw_stream(http, {"messages": HELLO, "max_tokens": 2}).text)
        assert events[-2]["delta"]["stop_reason"] == "max_tokens"
    assert provider.calls == 2


def test_a_cache_hit_is_replayed_as_a_well_formed_stream(
    http: TestClient, provider: MockProvider
) -> None:
    client = sdk(http)
    with client.messages.stream(model="mock-1", max_tokens=50, messages=HELLO) as stream:
        live = stream.get_final_message()
    replayed = raw_stream(http, {"messages": HELLO, "max_tokens": 50})
    assert replayed.headers["x-cache"] == "HIT"
    assert provider.calls == 1
    events = sse_events(replayed.text)
    assert [event["type"] for event in events] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert events[0]["message"]["id"] == f"msg_{replayed.headers['request-id']}"
    assert events[0]["message"]["usage"] == {"input_tokens": 3, "output_tokens": 0}
    assert events[2]["delta"] == {"type": "text_delta", "text": live.content[0].text}
    assert events[4]["usage"] == {"output_tokens": 6}
    # The SDK reads the replay exactly as it reads a live stream.
    with client.messages.stream(model="mock-1", max_tokens=50, messages=HELLO) as stream:
        again = stream.get_final_message()
    assert again.content == live.content and again.usage == live.usage
    assert again.id != live.id
    # Hits are free: one billed call, two recorded hits.
    usage = usage_of(http)
    assert (usage["requests"], usage["cache_hits"]) == (3, 2)
    assert (usage["input_tokens"], usage["output_tokens"]) == (3, 6)
    assert 'gateway_streams_total{outcome="replayed"} 2' in http.app.state.metrics.render()  # type: ignore[attr-defined]


def test_streamed_and_plain_requests_share_cache_entries(
    http: TestClient, provider: MockProvider
) -> None:
    client = sdk(http)
    with client.messages.stream(model="mock-1", max_tokens=50, messages=HELLO) as stream:
        streamed = stream.get_final_message()
    plain = client.messages.with_raw_response.create(model="mock-1", max_tokens=50, messages=HELLO)
    assert plain.headers["x-cache"] == "HIT" and provider.calls == 1
    assert plain.parse().content[0].text == streamed.content[0].text
    other = [{"role": "user", "content": "the other way round"}]
    client.messages.create(model="mock-1", max_tokens=50, messages=other)
    assert raw_stream(http, {"messages": other, "max_tokens": 50}).headers["x-cache"] == "HIT"
    assert provider.calls == 2


def test_a_stream_can_bypass_the_cache(http: TestClient, provider: MockProvider) -> None:
    for _ in range(2):
        response = raw_stream(http, {"messages": HELLO}, **{"X-Gateway-Cache": "bypass"})
        assert response.headers["x-cache"] == "MISS"
    assert provider.calls == 2


def test_budget_reached_mid_stream_finishes_the_stream_then_refuses(
    make_app: Callable[..., FastAPI],
) -> None:
    """The budget is counted from the final usage event, so a stream is never cut."""
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC).timestamp()
    app = make_app(key_monthly_tokens={"alice": 5}, wall_clock=lambda: now)
    with TestClient(app, base_url=BASE_URL) as http:
        first = raw_stream(http, {"messages": HELLO})
        events = sse_events(first.text)
        # Nine tokens against a budget of five: the reply still arrives whole.
        assert events[-1] == {"type": "message_stop"}
        assert events[-2]["delta"]["stop_reason"] == "end_turn"
        budget = usage_of(http)["budget"]
        assert (budget["monthly_tokens"], budget["used_tokens"]) == (5, 9)
        second = raw_stream(http, {"messages": [{"role": "user", "content": "more"}]})
        assert second.status_code == 429
        assert second.json()["error"]["message"] == "Monthly token budget exceeded"
        # What is already cached is still served, as on /v1/chat.
        assert raw_stream(http, {"messages": HELLO}).headers["x-cache"] == "HIT"


class ScriptedProvider(MockProvider):
    """Streams a fixed list of events; an exception in the list is raised in place."""

    def __init__(self, script: list[Any]) -> None:
        super().__init__()
        self.script = script
        self.streams = 0

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        self.streams += 1
        for item in self.script:
            if isinstance(item, Exception):
                raise item
            yield item


def _start(input_tokens: int = 11, output_tokens: int = 1) -> StreamEvent:
    return {
        "type": "message_start",
        "message": {
            "id": "msg_upstream",
            "type": "message",
            "role": "assistant",
            "model": "mock-1",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    }


TEXT_START: StreamEvent = {
    "type": "content_block_start",
    "index": 0,
    "content_block": {"type": "text", "text": ""},
}


def _text(text: str, index: int = 0) -> StreamEvent:
    return {
        "type": "content_block_delta",
        "index": index,
        "delta": {"type": "text_delta", "text": text},
    }


def test_an_upstream_error_mid_stream_reaches_the_client_as_an_error_event(
    make_app: Callable[..., FastAPI],
) -> None:
    script = [
        _start(),
        TEXT_START,
        _text("Half an"),
        ProviderError("The upstream provider is overloaded.", status_code=503),
    ]
    scripted = ScriptedProvider(script)
    with TestClient(make_app(provider=scripted), base_url=BASE_URL) as http:
        response = raw_stream(http, {"messages": HELLO})
        # The status was sent before the failure, so it is still 200.
        assert response.status_code == 200
        events = sse_events(response.text)
        assert [event["type"] for event in events] == [
            "message_start",
            "content_block_start",
            "content_block_delta",
            "error",
        ]
        assert events[-1] == {
            "type": "error",
            "error": {
                "type": "overloaded_error",
                "message": "The upstream provider is overloaded.",
            },
        }
        # The SDK turns that event into an exception, not a hung read.
        with (
            pytest.raises(anthropic.APIStatusError) as caught,
            sdk(http).messages.stream(model="mock-1", max_tokens=5, messages=HELLO) as stream,
        ):
            stream.get_final_message()
        assert caught.value.body["error"]["type"] == "overloaded_error"  # type: ignore[index]
        # Billed for what the upstream had reported, and never cached.
        usage = usage_of(http)
        assert (usage["requests"], usage["input_tokens"], usage["output_tokens"]) == (2, 22, 2)
        assert scripted.streams == 2
        assert 'gateway_streams_total{outcome="upstream_error"} 2' in http.app.state.metrics.render()  # type: ignore[attr-defined]


def test_a_stream_that_just_stops_is_reported_not_left_hanging(
    make_app: Callable[..., FastAPI],
) -> None:
    scripted = ScriptedProvider([_start(), TEXT_START, _text("cut")])
    with TestClient(make_app(provider=scripted), base_url=BASE_URL) as http:
        events = sse_events(raw_stream(http, {"messages": HELLO}).text)
        assert events[-1]["type"] == "error"
        assert events[-1]["error"]["type"] == "api_error"
        assert "ended the stream early" in events[-1]["error"]["message"]
        assert raw_stream(http, {"messages": HELLO}).headers["x-cache"] == "MISS"


def test_an_empty_upstream_stream_is_a_502(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(provider=ScriptedProvider([])), base_url=BASE_URL) as http:
        response = raw_stream(http, {"messages": HELLO})
        assert response.status_code == 502
        assert response.json()["error"]["type"] == "api_error"


def test_a_failed_usage_write_ends_the_stream_with_an_error_and_caches_nothing(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    app = make_app()
    with TestClient(app, base_url=BASE_URL) as http:
        store = app.state.usage_store
        original = store.record

        def refuse(**row: Any) -> None:
            raise RuntimeError("disk full")

        store.record = refuse
        events = sse_events(raw_stream(http, {"messages": HELLO}).text)
        assert events[-1] == {
            "type": "error",
            "error": {"type": "api_error", "message": "Internal server error"},
        }
        assert "message_stop" not in [event["type"] for event in events]
        store.record = original
        # Nothing unbilled was left behind to be replayed for free.
        assert raw_stream(http, {"messages": HELLO}).headers["x-cache"] == "MISS"
        assert provider.calls == 2


TOOL_SCRIPT: list[StreamEvent] = [
    _start(input_tokens=40),
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    },
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Hm."}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "c2ln"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "ping"},
    _text("Looking", 1),
    _text(" it up.", 1),
    {"type": "content_block_stop", "index": 1},
    {
        "type": "content_block_start",
        "index": 2,
        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {}},
    },
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ""}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"city": "Par'}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'is"}'}},
    {"type": "content_block_stop", "index": 2},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 30},
    },
    {"type": "message_stop"},
]


def test_thinking_and_tool_blocks_pass_through_and_replay(
    make_app: Callable[..., FastAPI],
) -> None:
    scripted = ScriptedProvider(TOOL_SCRIPT)
    with TestClient(make_app(provider=scripted), base_url=BASE_URL) as http:
        client = sdk(http)
        tools = [{"name": "lookup", "description": "d", "input_schema": {"type": "object"}}]
        messages = []
        for _ in range(2):
            with client.messages.stream(
                model="mock-1", max_tokens=50, messages=HELLO, tools=tools
            ) as stream:
                messages.append(stream.get_final_message())
        live, replayed = messages
        assert scripted.streams == 1
        assert [block.type for block in live.content] == ["thinking", "text", "tool_use"]
        assert live.content[0].thinking == "Hm." and live.content[0].signature == "c2ln"
        assert live.content[1].text == "Looking it up."
        assert live.content[2].input == {"city": "Paris"} and live.content[2].id == "toolu_1"
        assert replayed.content == live.content
        assert (replayed.usage.input_tokens, replayed.usage.output_tokens) == (40, 30)
        # The same stored answer also serves a plain request.
        plain = client.messages.create(model="mock-1", max_tokens=50, messages=HELLO, tools=tools)
        assert [b.model_dump() for b in plain.content] == [b.model_dump() for b in live.content]
        assert scripted.streams == 1


@pytest.mark.parametrize("kind", ["tool_use", "server_tool_use", "mcp_tool_use"])
def test_the_input_of_every_kind_of_tool_call_is_replayed_as_it_was_streamed(
    make_app: Callable[..., FastAPI], kind: str
) -> None:
    extra = {"server_name": "files"} if kind == "mcp_tool_use" else {}
    block = {"type": kind, "id": "srvtoolu_1", "name": "web_search", "input": {}, **extra}
    script = [
        _start(),
        {"type": "content_block_start", "index": 0, "content_block": block},
        *(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": part},
            }
            for part in ('{"query": ', '"caf\\u00e9"}')
        ),
        {"type": "content_block_stop", "index": 0},
        *TOOL_SCRIPT[-2:],
    ]
    scripted = ScriptedProvider(script)
    with TestClient(make_app(provider=scripted), base_url=BASE_URL) as http:
        for cache in ("MISS", "HIT"):
            answer = raw_stream(http, {"messages": HELLO, "max_tokens": 50})
            assert answer.headers["x-cache"] == cache
            events = sse_events(answer.text)
            start = next(e for e in events if e["type"] == "content_block_start")
            assert start["content_block"] == block
            written = [
                e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta"
            ]
            assert json.loads("".join(written)) == {"query": "caf\u00e9"}
        assert scripted.streams == 1


def test_the_sdk_gets_the_same_input_deltas_from_a_cached_server_tool_call(
    make_app: Callable[..., FastAPI],
) -> None:
    block = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}}
    partial = {"type": "input_json_delta", "partial_json": '{"query": "weather"}'}
    script = [
        _start(),
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": partial},
        {"type": "content_block_stop", "index": 0},
        *TOOL_SCRIPT[-2:],
    ]
    with TestClient(make_app(provider=ScriptedProvider(script)), base_url=BASE_URL) as http:
        seen = []
        for _ in range(2):
            with sdk(http).messages.stream(
                model="mock-1", max_tokens=50, messages=HELLO
            ) as stream:
                pieces = "".join(e.partial_json for e in stream if e.type == "input_json")
                seen.append((pieces, stream.get_final_message().content[0].input))
    assert seen == [('{"query": "weather"}', {"query": "weather"})] * 2


def test_an_answer_with_citations_is_replayed_with_its_text_events(
    make_app: Callable[..., FastAPI],
) -> None:
    citations = [
        {
            "type": "char_location",
            "cited_text": text,
            "document_index": 0,
            "document_title": None,
            "start_char_index": 0,
            "end_char_index": len(text),
        }
        for text in ("blue", "sky")
    ]
    cited = [
        {"type": "content_block_delta", "index": 0, "delta": {"type": "citations_delta", "citation": c}}
        for c in citations
    ]
    # An upstream may announce the block with a null or an empty list.
    for announced in ({"citations": []}, {"citations": None}, {}):
        block = {"type": "text", "text": "", **announced}
        start = {"type": "content_block_start", "index": 0, "content_block": block}
        stop = {"type": "content_block_stop", "index": 0}
        script = [_start(), start, _text("The sky"), _text(" is blue."), *cited, stop]
        scripted = ScriptedProvider([*script, *TOOL_SCRIPT[-2:]])
        with TestClient(make_app(provider=scripted), base_url=BASE_URL) as http:
            shown, messages = [], []
            for _ in range(2):
                with sdk(http).messages.stream(
                    model="mock-1", max_tokens=50, messages=HELLO
                ) as stream:
                    shown.append("".join(stream.text_stream))
                    messages.append(stream.get_final_message())
            assert scripted.streams == 1
            assert shown == ["The sky is blue."] * 2
            assert messages[1].content == messages[0].content
            assert [c.cited_text for c in messages[1].content[0].citations] == ["blue", "sky"]
            replayed = sse_events(raw_stream(http, {"messages": HELLO, "max_tokens": 50}).text)
            deltas = [e["delta"]["type"] for e in replayed if e["type"] == "content_block_delta"]
            assert deltas == ["text_delta", "citations_delta", "citations_delta"]


def test_a_stream_with_an_event_the_gateway_does_not_know_is_passed_on_but_not_cached(
    make_app: Callable[..., FastAPI],
) -> None:
    odd = {"type": "content_block_delta", "index": 0, "delta": {"type": "future_delta", "x": 1}}
    script = [_start(), TEXT_START, _text("ok"), odd, *TOOL_SCRIPT[-4:-2], *TOOL_SCRIPT[-2:]]
    script[4] = {"type": "content_block_stop", "index": 0}
    scripted = ScriptedProvider(script[:5] + script[-2:])
    with TestClient(make_app(provider=scripted), base_url=BASE_URL) as http:
        for _ in range(2):
            response = raw_stream(http, {"messages": HELLO})
            assert odd in sse_events(response.text)
            assert response.headers["x-cache"] == "MISS"
        assert scripted.streams == 2


def test_prompt_cache_tokens_are_billed_as_input(make_app: Callable[..., FastAPI]) -> None:
    start = _start()
    start["message"]["usage"] = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 1000,
        "output_tokens": 1,
    }
    script = [start, TEXT_START, _text("hi"), {"type": "content_block_stop", "index": 0}, *TOOL_SCRIPT[-2:]]
    with TestClient(make_app(provider=ScriptedProvider(script)), base_url=BASE_URL) as http:
        events = sse_events(raw_stream(http, {"messages": HELLO}).text)
        # The caller sees the upstream's own figures...
        assert events[0]["message"]["usage"]["cache_read_input_tokens"] == 1000
        # ...and the budget counts all of them.
        usage = usage_of(http)
        assert (usage["input_tokens"], usage["output_tokens"]) == (1110, 30)


class WholeAnswersOnly:
    """A provider with no ``stream`` method, like one written for 0.3.0."""

    name = "whole"
    model = "whole-1"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: ProviderRequest) -> ProviderResult:
        self.calls += 1
        return ProviderResult("All at once.", self.model, "end_turn", 4, 3)


def test_a_provider_that_cannot_stream_answers_in_one_burst(
    make_app: Callable[..., FastAPI],
) -> None:
    whole = WholeAnswersOnly()
    with TestClient(make_app(provider=whole), base_url=BASE_URL) as http:
        with sdk(http).messages.stream(model="whole-1", max_tokens=50, messages=HELLO) as stream:
            message = stream.get_final_message()
        assert message.content[0].text == "All at once."
        assert (message.usage.input_tokens, message.usage.output_tokens) == (4, 3)
        second = http.post(
            "/v1/messages",
            json={"model": "whole-1", "max_tokens": 50, "stream": True, "messages": HELLO},
            headers={"x-api-key": "alice-secret"},
        )
        assert second.headers["x-cache"] == "HIT" and whole.calls == 1
        usage = usage_of(http)
        assert (usage["requests"], usage["cache_hits"], usage["input_tokens"]) == (2, 1, 4)


def test_the_key_never_reaches_the_log(http: TestClient) -> None:
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(JsonFormatter().format(record))

    handler = Collect()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(handler)
    try:
        raw_stream(http, {"messages": HELLO})
        sdk(http).messages.create(model="mock-1", max_tokens=5, messages=HELLO)
        with pytest.raises(anthropic.AuthenticationError):
            sdk(http, "not-a-real-key-9f2").messages.create(
                model="mock-1", max_tokens=5, messages=HELLO
            )
    finally:
        logger.removeHandler(handler)
    logged = "\n".join(lines)
    assert logged.count('"event": "chat.completed"') == 2
    assert '"stream": true' in logged and '"outcome": "completed"' in logged
    assert "alice-secret" not in logged and "not-a-real-key-9f2" not in logged
    assert "hello there friend" not in logged


# --- the event helpers on their own -----------------------------------------


def _collect(events: list[StreamEvent]) -> StreamAccumulator:
    collected = StreamAccumulator("fallback-model")
    for event in events:
        collected.feed(event)
    return collected


def test_accumulator_rebuilds_the_blocks_of_a_stream() -> None:
    collected = _collect(TOOL_SCRIPT)
    assert collected.complete and collected.replayable
    result = collected.result()
    assert result.blocks == (
        {"type": "thinking", "thinking": "Hm.", "signature": "c2ln"},
        {"type": "text", "text": "Looking it up."},
        {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"city": "Paris"}},
    )
    assert (result.content, result.finish_reason) == ("Looking it up.", "end_turn")
    assert (result.input_tokens, result.output_tokens) == (40, 30)


@pytest.mark.parametrize(
    "result",
    [
        ProviderResult("Plain text.", "m", "end_turn", 5, 2),
        ProviderResult("", "m", "end_turn", 5, 0),
        ProviderResult("x", "m", "stop_sequence", 5, 1, stop_sequence="END"),
        _collect(TOOL_SCRIPT).result(),
        ProviderResult(
            "Cited.Not cited.",
            "m",
            "end_turn",
            1,
            1,
            blocks=(
                {"type": "text", "text": "Cited.", "citations": [{"type": "char_location"}]},
                {"type": "redacted_thinking", "data": "abc"},
                {"type": "text", "text": "Not cited.", "citations": None},
                {"type": "text", "text": "", "citations": []},
            ),
        ),
    ],
)
def test_a_replayed_stream_collects_back_into_the_same_result(result: ProviderResult) -> None:
    events = list(replay_events(result, "abc123"))
    assert events[0]["message"]["id"] == "msg_abc123"
    assert events[-1] == {"type": "message_stop"}
    collected = _collect(events)
    assert collected.complete and collected.replayable
    rebuilt = collected.result()
    expected_blocks = result.blocks or ({"type": "text", "text": result.content},)
    assert rebuilt.blocks == tuple(expected_blocks)
    assert (rebuilt.content, rebuilt.model) == (result.content, result.model)
    assert (rebuilt.finish_reason, rebuilt.stop_sequence) == (
        result.finish_reason,
        result.stop_sequence,
    )
    assert (rebuilt.input_tokens, rebuilt.output_tokens) == (
        result.input_tokens,
        result.output_tokens,
    )


STOP_DETAILS = {"type": "refusal", "category": "cyber", "explanation": "No."}
CONTAINER = {"id": "container_1", "expires_at": "2027-01-02T10:00:00Z"}
EXTRA = {
    "stop_details": STOP_DETAILS,
    "container": CONTAINER,
    "context_management": {"applied_edits": []},
    "something_new": [1, 2],
    "diagnostics": None,
}


def test_other_fields_of_a_message_are_kept_but_never_one_of_the_gateways_own() -> None:
    own = {"id": "msg_upstream", "usage": {"input_tokens": 9}, "role": "user", "content": "x"}
    result = ProviderResult("Hi.", "m", "end_turn", 5, 2, extra={**EXTRA, **own})
    body = message_body(result, "abc")
    assert {name: body[name] for name in EXTRA} == EXTRA
    assert (body["id"], body["role"]) == ("msg_abc", "assistant")
    assert body["usage"] == {"input_tokens": 5, "output_tokens": 2}
    assert body["content"] == [{"type": "text", "text": "Hi."}]


def test_other_fields_are_replayed_where_a_live_stream_has_them() -> None:
    result = ProviderResult("Hi.", "m", "refusal", 5, 2, extra={**EXTRA, "id": "msg_upstream"})
    events = list(replay_events(result, "abc"))
    message = events[0]["message"]
    assert message["id"] == "msg_abc"
    assert (message["something_new"], message["diagnostics"]) == ([1, 2], None)
    assert not {"stop_details", "container", "context_management"} & set(message)
    assert events[-2]["delta"] == {
        "stop_reason": "refusal",
        "stop_sequence": None,
        "stop_details": STOP_DETAILS,
        "container": CONTAINER,
    }
    assert events[-2]["context_management"] == {"applied_edits": []}
    collected = _collect(events)
    assert collected.replayable and collected.result().extra == EXTRA


def test_a_message_without_other_fields_is_replayed_as_before() -> None:
    events = list(replay_events(ProviderResult("Hi.", "m", "end_turn", 5, 2), "abc"))
    assert set(events[0]["message"]) == {
        "id", "type", "role", "model", "content", "stop_reason", "stop_sequence", "usage"
    }  # fmt: skip
    assert events[-2] == {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 2},
    }


def test_events_are_encoded_as_ascii_server_sent_events() -> None:
    encoded = encode_event(_text("caf\u00e9 \u2603\nnext"))
    assert encoded.endswith(b"\n\n") and encoded.count(b"\n") == 3
    assert encoded.isascii()
    name, data = encoded.decode().strip().split("\n")
    assert name == "event: content_block_delta"
    assert json.loads(data[len("data: ") :])["delta"]["text"] == "caf\u00e9 \u2603\nnext"


@pytest.mark.parametrize(
    "event",
    [
        {"type": "content_block_start", "index": "zero", "content_block": {"type": "text"}},
        {"type": "content_block_start", "index": 0},
        {"type": "content_block_delta", "index": 7, "delta": {"type": "text_delta", "text": "x"}},
        {"type": "content_block_delta", "index": 0, "delta": "text"},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": 5}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "something_new": {"id": "c"}}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "something_new": [1]},
        {"type": "something_new"},
    ],
    ids=["index", "no-block", "unknown-block", "delta-not-object", "text-not-string",
         "unknown-delta-field", "unknown-field-beside-delta", "unknown-event"],
)
def test_an_event_the_accumulator_cannot_fold_makes_the_reply_uncacheable(
    event: dict[str, Any],
) -> None:
    accumulator = StreamAccumulator("m")
    accumulator.feed({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    assert accumulator.replayable
    accumulator.feed(event)
    assert not accumulator.replayable


def test_tool_input_that_is_not_json_makes_the_reply_uncacheable() -> None:
    accumulator = StreamAccumulator("m")
    start = {"type": "tool_use", "id": "t", "name": "n", "input": {}}
    accumulator.feed({"type": "content_block_start", "index": 0, "content_block": start})
    delta = {"type": "input_json_delta", "partial_json": '{"city": "Par'}
    accumulator.feed({"type": "content_block_delta", "index": 0, "delta": delta})
    accumulator.feed({"type": "content_block_stop", "index": 0})
    assert not accumulator.replayable


def test_citations_and_a_stop_sequence_are_collected() -> None:
    accumulator = StreamAccumulator("m")
    accumulator.feed({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    citation = {"type": "char_location", "cited_text": "x"}
    for delta in ({"type": "text_delta", "text": "cited"}, {"type": "citations_delta", "citation": citation}):
        accumulator.feed({"type": "content_block_delta", "index": 0, "delta": delta})
    accumulator.feed({"type": "content_block_stop", "index": 0})
    accumulator.feed(
        {
            "type": "message_delta",
            "delta": {"stop_reason": "stop_sequence", "stop_sequence": "END"},
            "usage": {"output_tokens": 2, "input_tokens": None},
        }
    )
    accumulator.feed({"type": "ping"})
    accumulator.feed({"type": "message_stop"})
    result = accumulator.result()
    assert accumulator.replayable and accumulator.complete
    assert (result.finish_reason, result.stop_sequence, result.output_tokens) == ("stop_sequence", "END", 2)
    assert [dict(block) for block in result.blocks or ()] == [
        {"type": "text", "text": "cited", "citations": [citation]}
    ]
