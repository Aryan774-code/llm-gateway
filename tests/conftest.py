"""Shared fixtures. Everything here runs offline against the mock provider."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.app import create_app
from llm_gateway.config import Settings
from llm_gateway.providers import MockProvider

ALICE = {"Authorization": "Bearer alice-secret"}
BOB = {"Authorization": "Bearer bob-secret"}


class FakeClock:
    """A monotonic clock that only moves when a test advances it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def provider() -> MockProvider:
    return MockProvider()


@pytest.fixture
def make_app(clock: FakeClock, provider: MockProvider) -> Callable[..., FastAPI]:
    """Build an app with test defaults; keyword arguments override settings."""

    def _make(**overrides: object) -> FastAPI:
        values: dict[str, object] = {
            "api_keys": {"alice": "alice-secret", "bob": "bob-secret"},
            "db_path": ":memory:",
            "rate_limit_capacity": 100,
            "rate_limit_refill_per_sec": 1.0,
            "cache_ttl_seconds": 60,
        }
        backend = overrides.pop("provider", provider)
        wall_clock = overrides.pop("wall_clock", time.time)
        values.update(overrides)
        return create_app(
            Settings(**values),  # type: ignore[arg-type]
            provider=backend,  # type: ignore[arg-type]
            clock=clock,
            wall_clock=wall_clock,  # type: ignore[arg-type]
        )

    return _make


@pytest.fixture
def client(make_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    with TestClient(make_app()) as test_client:
        yield test_client


def chat_body(text: str = "hello there", **extra: object) -> dict[str, object]:
    """A minimal valid ``POST /v1/chat`` body."""
    return {"messages": [{"role": "user", "content": text}], **extra}
