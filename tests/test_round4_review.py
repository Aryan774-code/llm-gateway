"""Regression tests for what the round 4 review of 0.3.0 found."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from .conftest import ALICE


@pytest.mark.parametrize(
    ("since", "expected"),
    [
        # Typed as the reference shows it. An unescaped ``+`` in a query string
        # arrives as a space, and 0.3.0 answered 422 to its own example.
        ("2026-12-01T09:30:00+02:00", "2026-12-01T07:30:00+00:00"),
        ("2026-12-01T09:30+02:00", "2026-12-01T07:30:00+00:00"),
        ("2026-12-01T09:30:00.250+0200", "2026-12-01T07:30:00.250000+00:00"),
        ("2026-12-01T09:30:00%2B02:00", "2026-12-01T07:30:00+00:00"),
        ("2026-12-01T09:30:00-05:00", "2026-12-01T14:30:00+00:00"),
        # Forms that already worked, and must not be read as an offset.
        ("2026-12-01 09:30", "2026-12-01T09:30:00+00:00"),
        ("2026-12-01T09:30:00Z", "2026-12-01T09:30:00+00:00"),
        ("2026-12-01", "2026-12-01T00:00:00+00:00"),
    ],
)
def test_since_accepts_an_offset_typed_with_a_plain_plus(
    client: TestClient, since: str, expected: str
) -> None:
    response = client.get(f"/v1/usage?since={since}", headers=ALICE)
    assert response.status_code == 200, response.text
    assert response.json()["since"] == expected


@pytest.mark.parametrize("since", ["2026-12-01T09:30:00 banana", "yesterday", "2026-12-01T09 99"])
def test_since_still_refuses_nonsense(client: TestClient, since: str) -> None:
    assert client.get("/v1/usage", params={"since": since}, headers=ALICE).status_code == 422


def test_a_spent_budget_tells_sdk_clients_not_to_sleep_until_next_month(
    make_app,  # type: ignore[no-untyped-def]
) -> None:
    """Found while pointing the Anthropic SDK at the gateway.

    The SDK waits for whatever ``Retry-After`` says before retrying a 429.
    For a spent budget that is the rest of the month, so the refusal now
    carries ``x-should-retry: false``, which the SDK obeys.
    """
    with TestClient(make_app(key_monthly_tokens={"alice": 1})) as http:
        body = {"messages": [{"role": "user", "content": "hello there"}], "cache": False}
        assert http.post("/v1/chat", json=body, headers=ALICE).status_code == 200
        refused = http.post("/v1/chat", json=body, headers=ALICE)
        assert refused.status_code == 429
        assert refused.headers["x-should-retry"] == "false"
        assert int(refused.headers["retry-after"]) >= 1
