"""Per-key model allow-lists, monthly token budgets and cache scope."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.config import ConfigError, Settings
from llm_gateway.providers import MockProvider
from llm_gateway.usage import UsageStore, month_bounds

from .conftest import ALICE, BOB, FakeClock, chat_body


def _utc(*parts: int) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()  # type: ignore[misc,arg-type]


# --- configuration ----------------------------------------------------------


def test_limits_are_read_from_the_environment() -> None:
    settings = Settings.from_env(
        {
            "GATEWAY_API_KEYS": "a:1,b:2",
            "GATEWAY_KEY_MODELS": "a: m1 | vendor.m2:0 ,",
            "GATEWAY_KEY_MONTHLY_TOKENS": "a:1000, b:5",
            "GATEWAY_CACHE_SCOPE": "Shared",
        }
    )
    assert settings.key_models == {"a": {"m1", "vendor.m2:0"}}
    assert settings.key_monthly_tokens == {"a": 1000, "b": 5}
    assert settings.cache_scope == "shared"


def test_defaults_leave_keys_unrestricted_and_the_cache_isolated() -> None:
    settings = Settings.from_env({"GATEWAY_API_KEYS": "a:1"})
    assert settings.key_models == {}
    assert settings.key_monthly_tokens == {}
    assert settings.cache_scope == "client"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GATEWAY_KEY_MODELS", "a"),
        ("GATEWAY_KEY_MODELS", "a:"),
        ("GATEWAY_KEY_MODELS", "a:|"),
        ("GATEWAY_KEY_MODELS", "a:m1,a:m2"),
        ("GATEWAY_KEY_MODELS", "typo:m1"),
        ("GATEWAY_KEY_MONTHLY_TOKENS", "a:lots"),
        ("GATEWAY_KEY_MONTHLY_TOKENS", "a:1.5"),
        ("GATEWAY_KEY_MONTHLY_TOKENS", "a:0"),
        ("GATEWAY_KEY_MONTHLY_TOKENS", "a:-1"),
        ("GATEWAY_KEY_MONTHLY_TOKENS", "typo:5"),
        ("GATEWAY_CACHE_SCOPE", "global"),
    ],
)
def test_malformed_limits_fail_at_startup(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({"GATEWAY_API_KEYS": "a:1", name: value})


# --- model allow-list -------------------------------------------------------


def test_model_allow_list_is_enforced_per_key(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    app = make_app(key_models={"alice": frozenset({"other"}), "bob": frozenset({"mock-1"})})
    with TestClient(app) as client:
        denied = client.post("/v1/chat", json=chat_body(), headers=ALICE)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "API key is not allowed to use model 'mock-1'"}
        assert provider.calls == 0
        assert client.get("/v1/usage", headers=ALICE).json()["requests"] == 0
        assert client.post("/v1/chat", json=chat_body(), headers=BOB).status_code == 200


def test_model_allow_list_also_covers_cached_answers(make_app: Callable[..., FastAPI]) -> None:
    app = make_app(key_models={"alice": frozenset({"other"})}, cache_scope="shared")
    with TestClient(app) as client:
        assert client.post("/v1/chat", json=chat_body(), headers=BOB).status_code == 200
        assert client.post("/v1/chat", json=chat_body(), headers=ALICE).status_code == 403


# --- monthly budget ---------------------------------------------------------


def test_month_bounds_are_utc_calendar_months() -> None:
    december = (_utc(2026, 12, 1), _utc(2027, 1, 1))
    assert month_bounds(_utc(2026, 12, 1)) == december
    assert month_bounds(_utc(2027, 1, 1) - 0.001) == december
    assert month_bounds(_utc(2027, 1, 1))[0] == december[1]
    assert month_bounds(_utc(2028, 2, 29)) == (_utc(2028, 2, 1), _utc(2028, 3, 1))


def test_budget_blocks_spending_until_the_next_month(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    wall = FakeClock()
    wall.now = _utc(2026, 12, 31, 23, 59, 0)
    # "hello there" costs 2 + 5 = 7 mock tokens.
    app = make_app(key_monthly_tokens={"alice": 8}, wall_clock=wall)
    with TestClient(app) as client:

        def ask(text: str, headers: dict[str, str] = ALICE):  # type: ignore[no-untyped-def]
            return client.post("/v1/chat", json=chat_body(text), headers=headers)

        assert ask("hello there").status_code == 200
        # 7 of 8 used: still under, so this runs and overshoots to 14.
        assert ask("hello again").status_code == 200
        denied = ask("one more")
        assert denied.status_code == 429
        assert denied.json() == {"detail": "Monthly token budget exceeded"}
        assert denied.headers["Retry-After"] == "60"
        assert provider.calls == 2

        budget = client.get("/v1/usage", headers=ALICE).json()["budget"]
        assert budget == {
            "monthly_tokens": 8,
            "used_tokens": 14,
            "resets_at": "2027-01-01T00:00:00+00:00",
        }

        # Cached answers are free, so they are still served.
        hit = ask("hello there")
        assert (hit.status_code, hit.headers["X-Cache"]) == (200, "HIT")

        # Bob has no budget, and his usage response has no budget field.
        assert ask("one more", BOB).status_code == 200
        assert "budget" not in client.get("/v1/usage", headers=BOB).json()

        wall.advance(60)
        assert ask("one more").status_code == 200
        used = client.get("/v1/usage", headers=ALICE).json()["budget"]["used_tokens"]
        assert used == 7


def test_budget_survives_a_restart(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = str(tmp_path / "usage.db")
    for expected in (0, 10):
        store = UsageStore(path, clock=lambda: 50.0)
        assert store.tokens_between("alice", 0, 100) == expected
        assert store.tokens_between("alice", 50.5, 100) == 0
        store.record(
            request_id="r", client="alice", provider="p", model="m",
            input_tokens=3, output_tokens=7, cached=False,
        )
        store.close()


# --- cache scope ------------------------------------------------------------


def test_cached_answers_are_not_shared_between_clients_by_default(
    client: TestClient, provider: MockProvider
) -> None:
    for headers, expected in ((ALICE, "MISS"), (BOB, "MISS"), (ALICE, "HIT"), (BOB, "HIT")):
        response = client.post("/v1/chat", json=chat_body(), headers=headers)
        assert response.headers["X-Cache"] == expected
    assert provider.calls == 2


def test_cache_can_be_shared_between_clients(
    make_app: Callable[..., FastAPI], provider: MockProvider
) -> None:
    with TestClient(make_app(cache_scope="shared")) as client:
        client.post("/v1/chat", json=chat_body(), headers=ALICE)
        shared = client.post("/v1/chat", json=chat_body(), headers=BOB)
    assert shared.headers["X-Cache"] == "HIT"
    assert provider.calls == 1
