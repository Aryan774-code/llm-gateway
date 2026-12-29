"""End-to-end tests of the HTTP API through FastAPI's TestClient."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.logging_setup import LOGGER_NAME, JsonFormatter
from llm_gateway.providers import MockProvider, ProviderError, ProviderRequest, ProviderResult

from .conftest import ALICE, BOB, FakeClock, chat_body


def test_healthz_needs_no_key(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["provider"] == "mock"


def test_chat_returns_deterministic_mock_reply(client: TestClient) -> None:
    response = client.post("/v1/chat", json=chat_body("hello there"), headers=ALICE)
    assert response.status_code == 200
    body = response.json()
    assert body["content"] == "[mock] You said: hello there"
    assert body["provider"] == "mock"
    assert body["finish_reason"] == "end_turn"
    assert body["usage"] == {"input_tokens": 2, "output_tokens": 5}
    assert body["cached"] is False
    assert body["id"] == response.headers["X-Request-ID"]


def test_chat_rejects_missing_and_wrong_keys(client: TestClient) -> None:
    assert client.post("/v1/chat", json=chat_body()).status_code == 401
    wrong = client.post(
        "/v1/chat", json=chat_body(), headers={"Authorization": "Bearer nope"}
    )
    assert wrong.status_code == 401
    assert wrong.headers["WWW-Authenticate"] == "Bearer"
    assert client.get("/v1/usage").status_code == 401


def test_x_api_key_header_is_accepted(client: TestClient) -> None:
    response = client.post("/v1/chat", json=chat_body(), headers={"X-API-Key": "bob-secret"})
    assert response.status_code == 200


def test_no_configured_keys_rejects_everything(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(api_keys={})) as client:
        assert client.post("/v1/chat", json=chat_body(), headers=ALICE).status_code == 401
        assert client.get("/healthz").status_code == 200


def test_invalid_bodies_are_rejected(client: TestClient) -> None:
    assert client.post("/v1/chat", json={"messages": []}, headers=ALICE).status_code == 422
    bad_role = {"messages": [{"role": "robot", "content": "hi"}]}
    assert client.post("/v1/chat", json=bad_role, headers=ALICE).status_code == 422
    unknown_field = chat_body(temperature=0.2)
    assert client.post("/v1/chat", json=unknown_field, headers=ALICE).status_code == 422


@pytest.mark.parametrize(
    "raw",
    [
        b'{"messages": [{"role": "user", "content": "\\ud800"}]}',
        b'{"messages": [{"role": "user", "content": "x"}], "\\ud800": 1}',
        b'{"messages": [{"role": "user", "content": "x"}], "max_tokens": NaN}',
        b'{"messages": [{"role": "user", "content": "x"}], "max_tokens": 1e999}',
    ],
)
def test_unserialisable_input_is_a_422_not_a_500(client: TestClient, raw: bytes) -> None:
    headers = {**ALICE, "Content-Type": "application/json"}
    response = client.post("/v1/chat", content=raw, headers=headers)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][0] == "body"


def test_identical_request_is_served_from_cache(
    client: TestClient, provider: MockProvider
) -> None:
    first = client.post("/v1/chat", json=chat_body("cache me"), headers=ALICE)
    second = client.post("/v1/chat", json=chat_body("cache me"), headers=ALICE)
    assert first.headers["X-Cache"] == "MISS"
    assert second.headers["X-Cache"] == "HIT"
    assert second.json()["cached"] is True
    assert second.json()["content"] == first.json()["content"]
    assert provider.calls == 1


def test_cache_entry_expires_after_ttl(
    client: TestClient, provider: MockProvider, clock: FakeClock
) -> None:
    client.post("/v1/chat", json=chat_body("expire"), headers=ALICE)
    clock.advance(61)
    again = client.post("/v1/chat", json=chat_body("expire"), headers=ALICE)
    assert again.headers["X-Cache"] == "MISS"
    assert provider.calls == 2


def test_cache_can_be_bypassed_per_request(client: TestClient, provider: MockProvider) -> None:
    for _ in range(2):
        response = client.post("/v1/chat", json=chat_body("fresh", cache=False), headers=ALICE)
        assert response.headers["X-Cache"] == "MISS"
    assert provider.calls == 2


def test_truncated_replies_are_not_cached(client: TestClient, provider: MockProvider) -> None:
    body = chat_body("one two three four five", max_tokens=3)
    first = client.post("/v1/chat", json=body, headers=ALICE)
    assert first.json()["finish_reason"] == "max_tokens"
    assert client.post("/v1/chat", json=body, headers=ALICE).headers["X-Cache"] == "MISS"
    assert provider.calls == 2


def test_rate_limit_is_enforced_per_key(
    make_app: Callable[..., FastAPI], clock: FakeClock
) -> None:
    app = make_app(rate_limit_capacity=2, rate_limit_refill_per_sec=0.5)
    with TestClient(app) as client:
        for i in range(2):
            ok = client.post("/v1/chat", json=chat_body(f"msg {i}"), headers=ALICE)
            assert ok.status_code == 200
        limited = client.post("/v1/chat", json=chat_body("msg 3"), headers=ALICE)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "2"

        # Bob has his own bucket.
        assert client.post("/v1/chat", json=chat_body("hi"), headers=BOB).status_code == 200

        # Two seconds at 0.5 tokens/sec refills exactly one token for Alice.
        clock.advance(2)
        assert client.post("/v1/chat", json=chat_body("msg 4"), headers=ALICE).status_code == 200
        assert client.post("/v1/chat", json=chat_body("msg 5"), headers=ALICE).status_code == 429


def test_usage_is_tracked_per_key(client: TestClient) -> None:
    client.post("/v1/chat", json=chat_body("hello there"), headers=ALICE)
    client.post("/v1/chat", json=chat_body("hello there"), headers=ALICE)  # cache hit
    client.post("/v1/chat", json=chat_body("something else entirely"), headers=BOB)

    alice = client.get("/v1/usage", headers=ALICE).json()
    assert alice == {
        "client": "alice",
        "requests": 2,
        "cache_hits": 1,
        "input_tokens": 2,
        "output_tokens": 5,
        "by_model": [
            {
                "provider": "mock",
                "model": "mock-1",
                "requests": 2,
                "cache_hits": 1,
                "input_tokens": 2,
                "output_tokens": 5,
            }
        ],
        "schema_version": 1,
    }
    bob = client.get("/v1/usage", headers=BOB).json()
    assert bob["requests"] == 1
    assert bob["cache_hits"] == 0


def test_usage_is_empty_for_a_key_with_no_requests(client: TestClient) -> None:
    body = client.get("/v1/usage", headers=ALICE).json()
    assert body["requests"] == 0
    assert body["by_model"] == []


def test_request_id_is_generated_or_echoed(client: TestClient) -> None:
    generated = client.get("/healthz").headers["X-Request-ID"]
    assert len(generated) == 32

    echoed = client.get("/healthz", headers={"X-Request-ID": "trace-123"})
    assert echoed.headers["X-Request-ID"] == "trace-123"

    unsafe = client.get("/healthz", headers={"X-Request-ID": "bad id with spaces"})
    assert unsafe.headers["X-Request-ID"] != "bad id with spaces"


class FailingProvider:
    """A provider whose upstream is always unavailable."""

    name = "failing"
    model = "none"

    def complete(self, request: ProviderRequest) -> ProviderResult:
        raise ProviderError("Could not reach the upstream provider.", status_code=503)


def test_provider_errors_become_http_errors(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(provider=FailingProvider())) as client:
        response = client.post("/v1/chat", json=chat_body(), headers=ALICE)
        assert response.status_code == 503
        assert response.json()["detail"] == "Could not reach the upstream provider."
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 0


class CrashingProvider:
    """A provider with a bug: it raises something the gateway does not expect."""

    name = "crashing"
    model = "none"

    def complete(self, request: ProviderRequest) -> ProviderResult:
        raise RuntimeError("boom")


def test_unexpected_errors_return_500_with_request_id(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(provider=CrashingProvider())) as client:
        response = client.post("/v1/chat", json=chat_body(), headers=ALICE)
        assert response.status_code == 500
        assert response.json()["request_id"] == response.headers["X-Request-ID"]
        assert "boom" not in response.text


def test_structured_logs_carry_request_id_and_never_the_key(client: TestClient) -> None:
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(JsonFormatter().format(record))

    handler = Capture()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(handler)
    try:
        response = client.post(
            "/v1/chat", json=chat_body(), headers={**ALICE, "X-Request-ID": "log-test-1"}
        )
    finally:
        logger.removeHandler(handler)

    assert response.status_code == 200
    events = [json.loads(line) for line in records]
    by_name = {event["event"]: event for event in events}
    assert by_name["chat.completed"]["request_id"] == "log-test-1"
    assert by_name["chat.completed"]["client"] == "alice"
    assert by_name["chat.completed"]["output_tokens"] == 5
    access = by_name["request.completed"]
    assert (access["method"], access["path"], access["status"]) == ("POST", "/v1/chat", 200)
    assert access["client"] == "alice"
    assert "alice-secret" not in "\n".join(records)
