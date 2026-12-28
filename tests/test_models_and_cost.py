"""Tests for per-request models, cost estimates, the usage window and retention."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.config import ConfigError, Settings, parse_models, parse_prices
from llm_gateway.providers import MockProvider
from llm_gateway.usage import UsageStore

from .conftest import ALICE, BOB, FakeClock, chat_body


def _utc(*parts: int) -> float:
    return datetime(*parts, tzinfo=UTC).timestamp()  # type: ignore[misc]


# --- per-request model -------------------------------------------------------------------


def test_request_can_name_a_model_the_operator_offers(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    with TestClient(make_app(models=frozenset({"mock-2"}))) as client:
        default = client.post("/v1/chat", json=chat_body(), headers=ALICE)
        assert default.json()["model"] == "mock-1"
        chosen = client.post("/v1/chat", json=chat_body(model="mock-2"), headers=ALICE)
        assert chosen.status_code == 200
        assert chosen.json()["model"] == "mock-2"
        # A different model is a different cache entry.
        assert chosen.headers["X-Cache"] == "MISS"
        again = client.post("/v1/chat", json=chat_body(model="mock-2"), headers=ALICE)
        assert again.headers["X-Cache"] == "HIT"
        # Naming the default model is the same request as not naming one.
        named = client.post("/v1/chat", json=chat_body(model="mock-1"), headers=ALICE)
        assert (named.status_code, named.headers["X-Cache"]) == (200, "HIT")
        assert provider.calls == 2

        models = {m["model"]: m for m in client.get("/v1/usage", headers=ALICE).json()["by_model"]}
        assert set(models) == {"mock-1", "mock-2"}


def test_model_the_operator_does_not_offer_is_a_403(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    with TestClient(make_app(models=frozenset({"mock-2"}))) as client:
        response = client.post("/v1/chat", json=chat_body(model="mock-9"), headers=ALICE)
        assert response.status_code == 403
        assert response.json() == {"detail": "Model 'mock-9' is not offered by this gateway"}
    with TestClient(make_app()) as client:
        # With no operator list only the configured model is available.
        assert client.post(
            "/v1/chat", json=chat_body(model="mock-2"), headers=ALICE
        ).status_code == 403
    assert provider.calls == 0


def test_requested_model_is_checked_against_the_key_allow_list(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    app = make_app(
        models=frozenset({"mock-2", "mock-3"}),
        key_models={"alice": frozenset({"mock-1", "mock-2"}), "bob": frozenset({"mock-3"})},
    )
    with TestClient(app) as client:
        assert client.post(
            "/v1/chat", json=chat_body(model="mock-2"), headers=ALICE
        ).status_code == 200
        denied = client.post("/v1/chat", json=chat_body(model="mock-3"), headers=ALICE)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "API key is not allowed to use model 'mock-3'"}
        # Bob may not use the default model, but may ask for the one on his list.
        assert client.post("/v1/chat", json=chat_body(), headers=BOB).status_code == 403
        assert client.post(
            "/v1/chat", json=chat_body(model="mock-3"), headers=BOB
        ).status_code == 200
    assert provider.calls == 2


@pytest.mark.parametrize("model", ["", "has space", "x" * 129, 7, "-leading-dash", "a\nb"])
def test_malformed_model_names_are_a_422(client: TestClient, model: object) -> None:
    response = client.post("/v1/chat", json=chat_body(model=model), headers=ALICE)
    assert response.status_code == 422


def test_parse_models() -> None:
    assert parse_models("") == frozenset()
    assert parse_models(" a , b|c ,, ") == frozenset({"a", "b", "c"})
    assert Settings.from_env({"GATEWAY_MODELS": "m1,m2"}).models == frozenset({"m1", "m2"})


# --- cost estimates ----------------------------------------------------------------------


def test_parse_prices() -> None:
    assert parse_prices("") == {}
    assert parse_prices("mock-1:2|10, other : 0.5 | 0") == {
        "mock-1": (2.0, 10.0),
        "other": (0.5, 0.0),
    }
    # The model name is everything before the last colon.
    assert parse_prices("vendor.model-v1:0:3|15") == {"vendor.model-v1:0": (3.0, 15.0)}
    with pytest.raises(ConfigError, match="model:input|output"):
        parse_prices("mock-1:1|2|3")


def test_usage_reports_estimated_cost_when_prices_are_set(
    make_app: Callable[..., FastAPI],
) -> None:
    app = make_app(models=frozenset({"mock-2"}), prices={"mock-1": (1_000_000.0, 500_000.0)})
    with TestClient(app) as client:
        # "hello there": 2 input and 5 output mock tokens.
        client.post("/v1/chat", json=chat_body(), headers=ALICE)
        client.post("/v1/chat", json=chat_body(), headers=ALICE)  # cache hit, free
        usage = client.get("/v1/usage", headers=ALICE).json()
        assert usage["estimated_cost"] == 4.5
        assert usage["by_model"][0]["estimated_cost"] == 4.5
        assert "unpriced_models" not in usage

        client.post("/v1/chat", json=chat_body(model="mock-2"), headers=ALICE)
        usage = client.get("/v1/usage", headers=ALICE).json()
        assert usage["estimated_cost"] == 4.5
        assert usage["unpriced_models"] == ["mock-2"]
        unpriced = next(m for m in usage["by_model"] if m["model"] == "mock-2")
        assert "estimated_cost" not in unpriced

        # A key with no usage costs nothing.
        assert client.get("/v1/usage", headers=BOB).json()["estimated_cost"] == 0


def test_usage_has_no_cost_fields_without_prices(client: TestClient) -> None:
    client.post("/v1/chat", json=chat_body(), headers=ALICE)
    usage = client.get("/v1/usage", headers=ALICE).json()
    assert "estimated_cost" not in usage
    assert "estimated_cost" not in usage["by_model"][0]
    assert "since" not in usage


def test_small_costs_are_not_rounded_away(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(prices={"mock-1": (2.0, 10.0)})) as client:
        client.post("/v1/chat", json=chat_body(), headers=ALICE)
        # (2 * 2 + 5 * 10) / 1,000,000
        assert client.get("/v1/usage", headers=ALICE).json()["estimated_cost"] == 0.000054


# --- usage window ------------------------------------------------------------------------


def test_usage_since_limits_the_window(make_app: Callable[..., FastAPI]) -> None:
    wall = FakeClock()
    wall.now = _utc(2026, 11, 30, 12, 0, 0)
    with TestClient(make_app(wall_clock=wall, prices={"mock-1": (1.0, 1.0)})) as client:
        client.post("/v1/chat", json=chat_body("in november"), headers=ALICE)
        wall.now = _utc(2026, 12, 2, 8, 0, 0)
        client.post("/v1/chat", json=chat_body("in december"), headers=ALICE)

        def usage(since: str | None) -> dict[str, object]:
            params = {} if since is None else {"since": since}
            response = client.get("/v1/usage", params=params, headers=ALICE)
            assert response.status_code == 200, response.text
            return response.json()  # type: ignore[no-any-return]

        assert usage(None)["requests"] == 2
        december = usage("2026-12-01")
        assert december["requests"] == 1
        assert december["since"] == "2026-12-01T00:00:00+00:00"
        assert december["estimated_cost"] == usage(None)["by_model"][0]["estimated_cost"] / 2  # type: ignore[index]
        assert usage("2026-12-02T08:00:00Z")["requests"] == 1  # inclusive
        assert usage("2026-12-02T08:00:01Z")["requests"] == 0
        # An offset is honoured: 09:00 at +02:00 is 07:00 UTC.
        assert usage("2026-12-02T09:00:00+02:00")["requests"] == 1
        assert usage("2026-11-01T00:00:00")["requests"] == 2
        assert usage("2027-01-01")["by_model"] == []
        # Dates before 1970 are fine too (a negative timestamp).
        assert usage("1900-01-01")["since"] == "1900-01-01T00:00:00+00:00"
        assert usage("0001-01-01")["requests"] == 2


@pytest.mark.parametrize("since", ["yesterday", "", "2026-13-01", "1767225600", "2026-12-01T25:00", "0001-01-01T00:00:00+05:00"])
def test_usage_since_rejects_what_it_cannot_read(client: TestClient, since: str) -> None:
    response = client.get("/v1/usage", params={"since": since}, headers=ALICE)
    assert response.status_code == 422
    assert "ISO 8601" in response.json()["detail"]


# --- retention ---------------------------------------------------------------------------


def test_old_usage_is_pruned_at_start_up_and_while_running(
    make_app: Callable[..., FastAPI], tmp_path
) -> None:  # type: ignore[no-untyped-def]
    wall = FakeClock()
    wall.now = _utc(2026, 6, 1)
    app = make_app(db_path=str(tmp_path / "usage.db"), wall_clock=wall, usage_retention_days=40)
    with TestClient(app) as client:
        client.post("/v1/chat", json=chat_body("old"), headers=ALICE)
        wall.now = _utc(2026, 7, 1)
        client.post("/v1/chat", json=chat_body("recent"), headers=ALICE)
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 2

        # 45 days after the first row and more than an hour after the last check.
        wall.now = _utc(2026, 7, 16)
        client.post("/v1/chat", json=chat_body("now"), headers=ALICE)
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 2

    wall.now = _utc(2026, 8, 20)
    with TestClient(app) as client:
        # Start-up removed the 1 July row; the 16 July row is 35 days old and stays.
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 1


def test_usage_is_kept_forever_by_default(make_app: Callable[..., FastAPI]) -> None:
    wall = FakeClock()
    wall.now = _utc(2020, 1, 1)
    with TestClient(make_app(wall_clock=wall)) as client:
        client.post("/v1/chat", json=chat_body(), headers=ALICE)
        wall.now = _utc(2026, 1, 1)
        client.post("/v1/chat", json=chat_body("later"), headers=ALICE)
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 2


def test_retention_settings() -> None:
    assert Settings.from_env({}).usage_retention_days is None
    assert Settings.from_env({"GATEWAY_USAGE_RETENTION_DAYS": "90"}).usage_retention_days == 90
    budgets = {"GATEWAY_API_KEYS": "a:s", "GATEWAY_KEY_MONTHLY_TOKENS": "a:100"}
    assert Settings.from_env({**budgets, "GATEWAY_USAGE_RETENTION_DAYS": "31"})
    # Budgets are counted from stored rows, so a month of them has to be kept.
    with pytest.raises(ConfigError, match="at least 31"):
        Settings.from_env({**budgets, "GATEWAY_USAGE_RETENTION_DAYS": "7"})
    assert Settings.from_env({"GATEWAY_USAGE_RETENTION_DAYS": "7"}).usage_retention_days == 7


def test_store_prune_reports_how_many_rows_went() -> None:
    clock = FakeClock()
    store = UsageStore(clock=clock)
    for _ in range(3):
        store.record(
            request_id="r", client="a", provider="mock", model="m",
            input_tokens=1, output_tokens=1, cached=False,
        )
        clock.advance(10)
    assert store.prune(clock.now - 25) == 1
    assert store.totals("a")[0].requests == 2
    assert store.totals("a", since=clock.now - 10)[0].requests == 1
