"""The Prometheus endpoint and the metric types behind it."""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.metrics import CONTENT_TYPE, Counter, Histogram

from .conftest import ALICE, BOB, chat_body

SCRAPE = {"Authorization": "Bearer scrape-secret"}
_SAMPLE = re.compile(
    r'[a-z_]+(\{[a-z]+="(?:[^"\\\n]|\\["\\n])*"(,[a-z]+="(?:[^"\\\n]|\\["\\n])*")*\})? [0-9.e+-]+'
)


@pytest.fixture
def metered(make_app: Callable[..., FastAPI]) -> TestClient:
    app = make_app(metrics_token="scrape-secret", rate_limit_capacity=3)
    return TestClient(app, raise_server_exceptions=False)


def _scrape(client: TestClient) -> list[str]:
    response = client.get("/metrics", headers=SCRAPE)
    assert response.status_code == 200
    return response.text.splitlines()


def test_metrics_need_their_own_token(metered: TestClient, client: TestClient) -> None:
    for headers in ({}, ALICE, {"X-API-Key": "scrape-secret"}):
        denied = metered.get("/metrics", headers=headers)
        assert denied.status_code == 401
        assert denied.json() == {"detail": "Missing or invalid metrics token"}
    assert metered.get("/metrics", headers=SCRAPE).headers["Content-Type"] == CONTENT_TYPE
    # The metrics token opens nothing else.
    assert metered.get("/v1/usage", headers=SCRAPE).status_code == 401
    # Without a configured token the endpoint is closed.
    assert client.get("/metrics", headers=SCRAPE).status_code == 401


def test_metrics_count_requests_cache_tokens_and_rate_limits(metered: TestClient) -> None:
    for text in ("hello there", "hello there", "bye", "limited"):
        metered.post("/v1/chat", json=chat_body(text), headers=ALICE)
    metered.post("/v1/chat", json=chat_body("hi", cache=False), headers=BOB)

    lines = _scrape(metered)
    for expected in (
        'gateway_http_requests_total{route="/v1/chat",status="200"} 4',
        'gateway_http_requests_total{route="/v1/chat",status="429"} 1',
        'gateway_http_request_duration_seconds_bucket{route="/v1/chat",le="+Inf"} 5',
        'gateway_http_request_duration_seconds_count{route="/v1/chat"} 5',
        'gateway_cache_requests_total{result="hit"} 1',
        'gateway_cache_requests_total{result="miss"} 2',
        "gateway_rate_limited_total 1",
        'gateway_tokens_total{provider="mock",model="mock-1",type="input"} 4',
        'gateway_tokens_total{provider="mock",model="mock-1",type="output"} 13',
    ):
        assert expected in lines
    for line in lines:
        assert line.startswith(("# HELP ", "# TYPE ")) or _SAMPLE.fullmatch(line), line


def test_labels_never_contain_raw_paths_methods_or_keys(metered: TestClient) -> None:
    for i in range(5):
        metered.get(f"/no-such-path-{i}", headers=ALICE)
    metered.request("BREW", "/v1/chat")
    text = "\n".join(_scrape(metered))
    assert 'gateway_http_requests_total{route="unmatched",status="404"} 5' in text
    assert 'gateway_http_requests_total{route="/v1/chat",status="405"} 1' in text
    for secret in ("no-such-path", "BREW", "alice", "scrape-secret"):
        assert secret not in text


def test_label_values_are_escaped() -> None:
    counter = Counter("c_total", "Help.", ("model",))
    counter.inc('a"b\\c\nd')
    assert counter.render()[-1] == 'c_total{model="a\\"b\\\\c\\nd"} 1'
    with pytest.raises(ValueError):
        counter.inc()


def test_histogram_buckets_are_cumulative_and_inclusive() -> None:
    histogram = Histogram("h", "Help.", "route", buckets=(1.0, 2.0))
    for value in (0.5, 1.0, 1.5, 9.0):
        histogram.observe("/x", value)
    assert histogram.render()[2:] == [
        'h_bucket{route="/x",le="1.0"} 2',
        'h_bucket{route="/x",le="2.0"} 3',
        'h_bucket{route="/x",le="+Inf"} 4',
        'h_sum{route="/x"} 12.0',
        'h_count{route="/x"} 4',
    ]


def test_metrics_lose_no_updates_across_threads() -> None:
    counter = Counter("c_total", "Help.")
    histogram = Histogram("h", "Help.", "route")

    def work(_: int) -> None:
        for _ in range(2000):
            counter.inc()
            histogram.observe("/x", 0.01)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(work, range(8)))
    assert counter.render()[-1] == "c_total 16000"
    assert histogram.render()[-1] == 'h_count{route="/x"} 16000'
