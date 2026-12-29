"""Property tests for ``POST /v1/messages``: no input makes it answer 500."""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from llm_gateway.messages_api import StreamAccumulator, encode_event, replay_events
from llm_gateway.providers import ProviderResult

from .conftest import ALICE

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=20),
    lambda children: st.lists(children, max_size=4)
    | st.dictionaries(st.text(max_size=10), children, max_size=4),
    max_leaves=12,
)
bodies = st.fixed_dictionaries(
    {},
    optional={
        "model": json_values | st.just("mock-1"),
        "max_tokens": json_values | st.integers(1, 100),
        "messages": json_values
        | st.lists(
            st.fixed_dictionaries(
                {"role": st.sampled_from(["user", "assistant", "system", "tool"])},
                optional={"content": json_values},
            ),
            max_size=3,
        ),
        "system": json_values,
        "stream": json_values,
        "tools": json_values,
    },
)
ERROR_TYPES = {400: "invalid_request_error", 403: "permission_error"}


def _check(response: Any) -> None:
    assert response.status_code in (200, 400, 403), response.text
    if response.status_code == 200:
        if response.headers["content-type"].startswith("text/event-stream"):
            assert response.text.rstrip().endswith('data: {"type":"message_stop"}')
        else:
            assert response.json()["type"] == "message"
    else:
        body = response.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == ERROR_TYPES[response.status_code]
        assert body["request_id"] == response.headers["request-id"]


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(body=bodies)
def test_any_json_body_is_answered_or_refused_cleanly(client: TestClient, body: Any) -> None:
    _check(client.post("/v1/messages", content=json.dumps(body), headers=ALICE))


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(raw=st.binary(max_size=200))
def test_any_bytes_are_refused_cleanly(client: TestClient, raw: bytes) -> None:
    _check(client.post("/v1/messages", content=raw, headers=ALICE))


@settings(max_examples=100, deadline=None)
@given(words=st.lists(st.text(min_size=1, max_size=8), min_size=1, max_size=6))
def test_a_replayed_stream_rebuilds_the_same_reply(words: list[str]) -> None:
    """What the cache stores, replayed as events and read back, is unchanged."""
    blocks = tuple({"type": "text", "text": word} for word in words)
    stored = ProviderResult(
        content="".join(words),
        model="m",
        finish_reason="end_turn",
        input_tokens=3,
        output_tokens=len(words),
        blocks=blocks,
        usage={"input_tokens": 3, "output_tokens": len(words)},
    )
    accumulator = StreamAccumulator("other")
    for event in replay_events(stored, "abc"):
        # Every event survives the wire encoding, which is plain ASCII.
        wire = encode_event(event).decode("ascii")
        assert wire.startswith(f"event: {event['type']}\ndata: ") and wire.endswith("\n\n")
        assert json.loads(wire.split("data: ", 1)[1]) == event
        accumulator.feed(event)
    assert accumulator.complete and accumulator.replayable
    rebuilt = accumulator.result()
    assert tuple(dict(block) for block in rebuilt.blocks or ()) == blocks
    assert (rebuilt.content, rebuilt.model, rebuilt.finish_reason) == ("".join(words), "m", "end_turn")
    assert (rebuilt.input_tokens, rebuilt.output_tokens) == (3, len(words))
