"""Regression tests for billing, concurrency, start-up and request-handling fixes."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.cache import KeyedLocks
from llm_gateway.config import ConfigError, Settings
from llm_gateway.providers import MockProvider, ProviderError, ProviderRequest, ProviderResult
from llm_gateway.ratelimit import TokenBucketLimiter
from llm_gateway.usage import UsageStore

from .conftest import ALICE, BOB, FakeClock, chat_body

WRONG = {"Authorization": "Bearer not-a-key"}


# --- usage is recorded before an answer can be cached ------------------------------------


def test_failed_usage_write_leaves_nothing_in_the_cache(
    make_app: Callable[..., FastAPI], provider: MockProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_record = UsageStore.record
    failing = True

    def record(self: UsageStore, **kwargs: object) -> None:
        if failing:
            raise sqlite3.OperationalError("database or disk is full")
        real_record(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(UsageStore, "record", record)
    with TestClient(make_app(), raise_server_exceptions=False) as client:
        assert client.post("/v1/chat", json=chat_body(), headers=ALICE).status_code == 500
        failing = False
        # Nothing was cached by the failed request, so this is a billed miss, not a free hit.
        again = client.post("/v1/chat", json=chat_body(), headers=ALICE)
        assert (again.status_code, again.headers["X-Cache"]) == (200, "MISS")
        assert provider.calls == 2
        usage = client.get("/v1/usage", headers=ALICE).json()
        assert (usage["requests"], usage["cache_hits"]) == (1, 0)


# --- identical concurrent requests share one provider call -------------------------------


class SlowProvider:
    """Counts calls and holds each one long enough for the others to pile up."""

    name = "mock"
    model = "mock-1"

    def __init__(self, finish_reason: str = "end_turn") -> None:
        self.calls = 0
        self.finish_reason = finish_reason
        self._lock = threading.Lock()

    def complete(self, request: ProviderRequest) -> ProviderResult:
        with self._lock:
            self.calls += 1
        time.sleep(0.05)
        return ProviderResult("ok", self.model, self.finish_reason, 3, 1)


def _fire(client: TestClient, bodies: list[dict[str, object]]) -> list[tuple[int, str]]:
    """Send all ``bodies`` at the same moment and return (status, X-Cache) for each."""
    start = threading.Barrier(len(bodies))
    results: list[tuple[int, str]] = []

    def send(body: dict[str, object]) -> None:
        start.wait(timeout=10)
        response = client.post("/v1/chat", json=body, headers=ALICE)
        results.append((response.status_code, response.headers.get("X-Cache", "")))

    threads = [threading.Thread(target=send, args=(body,)) for body in bodies]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def test_concurrent_identical_requests_make_one_provider_call(
    make_app: Callable[..., FastAPI],
) -> None:
    slow = SlowProvider()
    with TestClient(make_app(provider=slow)) as client:
        results = _fire(client, [chat_body("same question")] * 8)
        assert sorted(results) == [(200, "HIT")] * 7 + [(200, "MISS")]
        assert slow.calls == 1
        usage = client.get("/v1/usage", headers=ALICE).json()
        # Seven callers were served from the cache and only one was billed.
        assert (usage["requests"], usage["cache_hits"], usage["input_tokens"]) == (8, 7, 3)


def test_concurrent_different_or_uncached_requests_are_not_merged(
    make_app: Callable[..., FastAPI],
) -> None:
    slow = SlowProvider()
    with TestClient(make_app(provider=slow)) as client:
        _fire(client, [chat_body(f"question {n}") for n in range(4)])
        assert slow.calls == 4
        _fire(client, [chat_body("opted out", cache=False)] * 3)
        assert slow.calls == 7


class NotCacheable(SlowProvider):
    """After the first call, no call returns before all ``others`` are in the provider."""

    def __init__(self, others: int, finish_reason: str, error: ProviderError | None = None) -> None:
        super().__init__(finish_reason)
        self.error = error
        self.together = threading.Barrier(others)

    def complete(self, request: ProviderRequest) -> ProviderResult:
        result = super().complete(request)
        if self.calls > 1:
            self.together.wait(timeout=5)
            return result
        time.sleep(0.5)  # the others queue up behind this one
        if self.error is not None:
            raise self.error
        return result


@pytest.mark.parametrize("finish_reason", ["tool_use", "max_tokens", "failed"])
def test_identical_requests_go_on_together_when_the_first_answer_is_not_cached(
    make_app: Callable[..., FastAPI], finish_reason: str
) -> None:
    error = ProviderError("Timed out.", status_code=504) if finish_reason == "failed" else None
    provider = NotCacheable(5, finish_reason, error)
    if error is not None:
        provider.finish_reason = "max_tokens"
    with TestClient(make_app(provider=provider)) as client:
        results = _fire(client, [chat_body("same question")] * 6)
    statuses = sorted(status for status, _ in results)
    assert statuses == [200] * 5 + [504 if error else 200]
    assert provider.calls == 6  # one call after the other would have broken the barrier


def test_keyed_locks_are_dropped_when_unused() -> None:
    locks = KeyedLocks()
    with locks.holding("a"), locks.holding("b"):
        assert len(locks) == 2
    assert len(locks) == 0
    with pytest.raises(RuntimeError), locks.holding("a"):
        raise RuntimeError("boom")
    assert len(locks) == 0


# --- the API description is closed by default --------------------------------------------


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_are_closed_unless_enabled(make_app: Callable[..., FastAPI], path: str) -> None:
    with TestClient(make_app()) as client:
        assert client.get(path).status_code == 404
        assert client.get(path, headers=ALICE).status_code == 404
    with TestClient(make_app(docs_enabled=True)) as client:
        assert client.get(path).status_code == 200


def test_openapi_still_describes_the_chat_body(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(docs_enabled=True)) as client:
        schema = client.get("/openapi.json").json()
    body = schema["paths"]["/v1/chat"]["post"]["requestBody"]
    assert "messages" in body["content"]["application/json"]["schema"]["properties"]


def test_gateway_docs_setting() -> None:
    assert Settings.from_env({}).docs_enabled is False
    assert Settings.from_env({"GATEWAY_DOCS": "1"}).docs_enabled is True
    with pytest.raises(ConfigError, match="GATEWAY_DOCS"):
        Settings.from_env({"GATEWAY_DOCS": "maybe"})


# --- the key is checked before the body is read ------------------------------------------


def test_unauthenticated_bad_json_is_a_401(client: TestClient) -> None:
    headers = {"Content-Type": "application/json"}
    for raw in (b"{not json", b"", b'{"messages": []}'):
        response = client.post("/v1/chat", content=raw, headers=headers)
        assert response.status_code == 401
    # With a key the same bodies are validation errors.
    response = client.post("/v1/chat", content=b"{not json", headers={**headers, **ALICE})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][0] == "body"


def test_validation_errors_do_not_echo_the_input(client: TestClient) -> None:
    marker = "PRIVATE-PROMPT-" + "x" * 5000
    body = {"messages": [{"role": "robot", "content": marker}], "max_tokens": "lots " + marker}
    response = client.post("/v1/chat", json=body, headers=ALICE)
    assert response.status_code == 422
    assert "PRIVATE-PROMPT" not in response.text
    assert len(response.content) < 1000
    for error in response.json()["detail"]:
        assert set(error) == {"type", "loc", "msg"}
    locations = [error["loc"] for error in response.json()["detail"]]
    assert ["body", "messages", 0, "role"] in locations

    bad_query = client.get("/v1/usage", params={"since": "y" * 100}, headers=ALICE)
    assert bad_query.status_code == 422
    assert "yyyy" not in bad_query.text


def test_deeply_nested_json_is_a_422(client: TestClient) -> None:
    headers = {**ALICE, "Content-Type": "application/json"}
    response = client.post("/v1/chat", content=b"[" * 100_000, headers=headers)
    assert response.status_code == 422


def test_declared_oversized_body_is_refused_before_authentication(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    with TestClient(make_app(max_body_bytes=200)) as client:
        big = chat_body("x" * 500)
        for headers in ({}, ALICE):
            response = client.post("/v1/chat", json=big, headers=headers)
            assert response.status_code == 413
            assert response.json() == {"detail": "Request body is larger than 200 bytes"}
            assert response.headers["X-Request-ID"]
        assert provider.calls == 0
        assert client.post("/v1/chat", json=chat_body("small"), headers=ALICE).status_code == 200


def test_chunked_oversized_body_is_refused(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    def chunks() -> Iterator[bytes]:
        yield b'{"messages": [{"role": "user", "content": "'
        yield b"x" * 500
        yield b'"}]}'

    with TestClient(make_app(max_body_bytes=200)) as client:
        headers = {**ALICE, "Content-Type": "application/json"}
        response = client.post("/v1/chat", content=chunks(), headers=headers)
        assert "content-length" not in response.request.headers
        assert response.status_code == 413
        assert provider.calls == 0
        # No key: refused for the key, without the body being read at all.
        anonymous = client.post("/v1/chat", content=chunks())
        assert anonymous.status_code == 401


def test_max_body_bytes_setting() -> None:
    assert Settings.from_env({}).max_body_bytes == 1_048_576
    assert Settings.from_env({"GATEWAY_MAX_BODY_BYTES": "5000"}).max_body_bytes == 5000
    for bad in ("0", "-1", "1.5", "big"):
        with pytest.raises(ConfigError, match="GATEWAY_MAX_BODY_BYTES"):
            Settings.from_env({"GATEWAY_MAX_BODY_BYTES": bad})


# --- settings are validated at start-up --------------------------------------------------


@pytest.mark.parametrize(
    "env",
    [
        {"GATEWAY_LOG_LEVEL": "LOUD"},
        {"GATEWAY_LOG_LEVEL": "10"},
        {"GATEWAY_EFFORT": "extreme"},
        {"GATEWAY_REFUSAL_FALLBACK": "maybe"},
        {"GATEWAY_REFUSAL_FALLBACK": "2"},
        {"GATEWAY_PROVIDER": "anthropic"},
        {"GATEWAY_PROVIDER": "openai"},
        {"GATEWAY_UPSTREAM_TIMEOUT_SECONDS": "0"},
        {"GATEWAY_UPSTREAM_TIMEOUT_SECONDS": "inf"},
        {"GATEWAY_UPSTREAM_MAX_RETRIES": "-1"},
        {"GATEWAY_UPSTREAM_MAX_RETRIES": "1.5"},
        {"GATEWAY_AUTH_FAILURE_LIMIT": "-1"},
        {"GATEWAY_USAGE_RETENTION_DAYS": "0"},
        {"GATEWAY_PRICES": "mock-1"},
        {"GATEWAY_PRICES": "mock-1:1"},
        {"GATEWAY_PRICES": "mock-1:1|nan"},
        {"GATEWAY_PRICES": "mock-1:-1|2"},
        {"GATEWAY_PRICES": "mock-1:1|2,mock-1:3|4"},
    ],
)
def test_bad_settings_stop_start_up(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_good_settings_are_accepted() -> None:
    settings = Settings.from_env(
        {
            "GATEWAY_LOG_LEVEL": "debug",
            "GATEWAY_EFFORT": "XHIGH",
            "GATEWAY_REFUSAL_FALLBACK": "Yes",
            "GATEWAY_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": "placeholder",
        }
    )
    assert (settings.log_level, settings.effort, settings.refusal_fallback) == (
        "DEBUG",
        "xhigh",
        True,
    )
    assert Settings.from_env({"GATEWAY_EFFORT": ""}).effort == ""
    assert Settings.from_env({"GATEWAY_REFUSAL_FALLBACK": "off"}).refusal_fallback is False


def test_settings_built_in_code_are_validated_too() -> None:
    with pytest.raises(ConfigError, match="GATEWAY_LOG_LEVEL"):
        Settings(log_level="LOUD")
    with pytest.raises(ConfigError, match="GATEWAY_EFFORT"):
        Settings(effort="extreme")
    with pytest.raises(ConfigError, match="GATEWAY_REFUSAL_FALLBACK"):
        Settings(refusal_fallback="yes")  # type: ignore[arg-type]


# --- one application can be started more than once ---------------------------------------


def test_app_survives_a_second_start_up(make_app: Callable[..., FastAPI], tmp_path) -> None:  # type: ignore[no-untyped-def]
    app = make_app(db_path=str(tmp_path / "usage.db"))
    with TestClient(app) as first:
        assert first.post("/v1/chat", json=chat_body("one"), headers=ALICE).status_code == 200
    with TestClient(app) as second:
        assert second.post("/v1/chat", json=chat_body("two"), headers=ALICE).status_code == 200
        # Usage from before the restart is still there.
        assert second.get("/v1/usage", headers=ALICE).json()["requests"] == 2


def test_usage_store_reopens_after_close(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = UsageStore(str(tmp_path / "usage.db"))
    store.close()
    store.close()
    store.record(
        request_id="r", client="alice", provider="mock", model="mock-1",
        input_tokens=1, output_tokens=2, cached=False,
    )
    assert store.totals("alice")[0].requests == 1
    store.close()


# --- upstream errors keep their meaning --------------------------------------------------


class FailingProvider:
    name = "mock"
    model = "mock-1"

    def __init__(self, error: ProviderError) -> None:
        self.error = error

    def complete(self, request: ProviderRequest) -> ProviderResult:
        raise self.error


@pytest.mark.parametrize(
    ("error", "status", "retry_after"),
    [
        (ProviderError("slow down", status_code=429, retry_after=7.2), 429, "8"),
        (ProviderError("slow down", status_code=429), 429, None),
        (ProviderError("too slow", status_code=504), 504, None),
        (ProviderError("bad request", status_code=400), 400, None),
        (ProviderError("busy", status_code=503, retry_after=0), 503, "1"),
    ],
)
def test_provider_errors_reach_the_caller_with_their_status(
    make_app: Callable[..., FastAPI], error: ProviderError, status: int, retry_after: str | None
) -> None:
    with TestClient(make_app(provider=FailingProvider(error))) as client:
        response = client.post("/v1/chat", json=chat_body(), headers=ALICE)
        assert response.status_code == status
        assert response.json() == {"detail": error.message}
        assert response.headers.get("Retry-After") == retry_after
        # A failed call is not billed.
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 0


# --- failed logins are rate limited per source -------------------------------------------


def test_bad_keys_are_locked_out_after_the_limit(
    make_app: Callable[..., FastAPI], clock: FakeClock
) -> None:
    app = make_app(auth_failure_limit=3, auth_failure_window_seconds=30)
    with TestClient(app) as client:
        for _ in range(3):
            assert client.post("/v1/chat", json=chat_body(), headers=WRONG).status_code == 401
        blocked = client.post("/v1/chat", json=chat_body(), headers=WRONG)
        assert blocked.status_code == 429
        assert blocked.json() == {"detail": "Too many failed authentication attempts"}
        assert blocked.headers["Retry-After"] == "10"
        # While locked out the key is not looked at, so guessing right does not help.
        assert client.get("/v1/usage", headers=ALICE).status_code == 429
        assert client.get("/metrics", headers=WRONG).status_code == 429
        assert client.get("/healthz").status_code == 200

        clock.advance(10)
        assert client.get("/v1/usage", headers=ALICE).status_code == 200
        # One token came back: one more guess, then locked out again.
        assert client.get("/v1/usage", headers=WRONG).status_code == 401
        assert client.get("/v1/usage", headers=WRONG).status_code == 429


def test_valid_keys_do_not_use_up_the_failure_allowance(
    make_app: Callable[..., FastAPI],
) -> None:
    with TestClient(make_app(auth_failure_limit=2)) as client:
        for _ in range(10):
            assert client.get("/v1/usage", headers=BOB).status_code == 200
        assert client.get("/v1/usage", headers=WRONG).status_code == 401


def test_metrics_token_guesses_are_limited_too(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(auth_failure_limit=2, metrics_token="scrape-secret")) as client:
        assert client.get("/metrics", headers=WRONG).status_code == 401
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers=WRONG).status_code == 429


def test_failure_limit_can_be_turned_off(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(auth_failure_limit=0)) as client:
        for _ in range(30):
            assert client.get("/v1/usage", headers=WRONG).status_code == 401


def test_auth_failures_are_counted_in_metrics(make_app: Callable[..., FastAPI]) -> None:
    token = {"Authorization": "Bearer scrape-secret"}
    with TestClient(make_app(auth_failure_limit=1, metrics_token="scrape-secret")) as client:
        client.get("/v1/usage", headers=WRONG)
        client.get("/v1/usage", headers=WRONG)
        # The scraper shares the test client's address, so it is locked out as well.
        assert client.get("/metrics", headers=token).status_code == 429
    with TestClient(make_app(auth_failure_limit=5, metrics_token="scrape-secret")) as client:
        client.get("/v1/usage", headers=WRONG)
        text = client.get("/metrics", headers=token).text
        assert 'gateway_auth_failures_total{result="invalid_key"} 1' in text
        assert 'gateway_auth_failures_total{result="locked_out"} 0' in text


def test_limiter_bucket_table_is_bounded() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(1, 0.0, clock=clock, max_buckets=3)
    for source in ("a", "b", "c"):
        assert limiter.check(source).allowed
    assert not limiter.peek("a").allowed
    # Looking at "a" made it the most recently used, so "b" is the one dropped.
    assert limiter.check("d").allowed
    assert len(limiter) == 3
    assert not limiter.peek("a").allowed
    assert limiter.peek("b").allowed
    # Peeking at an unknown source does not create a bucket for it.
    assert limiter.peek("never-seen").allowed
    assert len(limiter) == 3
    with pytest.raises(ValueError):
        TokenBucketLimiter(1, 1.0, max_buckets=0)
