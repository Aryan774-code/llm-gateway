"""Streaming over a real socket: what happens when the client goes away.

An in-process test client cannot hang up half way through a response, so these
tests start uvicorn on ``127.0.0.1`` (an OS-chosen port) and talk to it over
TCP. Nothing leaves the machine.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import anthropic
import httpx2
import pytest
import uvicorn
from fastapi import FastAPI

from llm_gateway.providers import MockProvider, ProviderRequest, StreamEvent

LONG_PROMPT = " ".join(["word"] * 200)


class SlowProvider(MockProvider):
    """The mock, writing slowly, and noting when its stream is closed early."""

    def __init__(self) -> None:
        super().__init__(stream_delay_seconds=0.02)
        self.closed = threading.Event()
        self.finished = False
        self.events_sent = 0

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        try:
            async for event in super().stream(request):
                self.events_sent += 1
                # Set before the last event is handed over: the gateway stops
                # reading once it has it.
                self.finished = event["type"] == "message_stop"
                yield event
        finally:
            self.closed.set()


@pytest.fixture
def slow() -> SlowProvider:
    return SlowProvider()


@pytest.fixture
def served(make_app: Callable[..., FastAPI], slow: SlowProvider) -> Iterator[tuple[FastAPI, int]]:
    """The application on a real local port; yields it and the port."""
    app = make_app(provider=slow)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield app, port
    finally:
        server.should_exit = True
        thread.join(10)


def _usage(port: int) -> dict[str, Any]:
    response = httpx2.get(
        f"http://127.0.0.1:{port}/v1/usage", headers={"x-api-key": "alice-secret"}, timeout=10
    )
    return response.json()  # type: ignore[no-any-return]


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def test_hanging_up_mid_stream_cancels_the_upstream_call_and_is_still_billed(
    served: tuple[FastAPI, int], slow: SlowProvider
) -> None:
    app, port = served
    body = json.dumps(
        {
            "model": "mock-1",
            "max_tokens": 500,
            "stream": True,
            "messages": [{"role": "user", "content": LONG_PROMPT}],
        }
    ).encode()
    request = (
        b"POST /v1/messages HTTP/1.1\r\nHost: gateway\r\nx-api-key: alice-secret\r\n"
        b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body)
    )
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(request + body)
        received = b""
        while b"content_block_delta" not in received:
            chunk = connection.recv(4096)
            assert chunk, "the stream ended before any text arrived"
            received += chunk
    # The socket is closed. The provider's stream must be closed too, long
    # before it would have finished by itself (204 events, four seconds).
    assert slow.closed.wait(10), "the upstream call was never cancelled"
    assert not slow.finished
    assert slow.events_sent < 100
    assert b"HTTP/1.1 200" in received and b"message_stop" not in received

    def recorded() -> bool:
        return bool(_usage(port)["requests"])

    _wait_for(recorded, "no usage row was written for the abandoned stream")
    usage = _usage(port)
    # Charged for what the upstream had reported when the client left: the
    # 200 input tokens of message_start. The mock reports output at the end.
    assert (usage["requests"], usage["cache_hits"]) == (1, 0)
    assert (usage["input_tokens"], usage["output_tokens"]) == (200, 0)
    metrics = app.state.metrics.render()
    assert 'gateway_streams_total{outcome="client_disconnected"} 1' in metrics
    assert 'gateway_streams_total{outcome="completed"} 0' in metrics

    # An abandoned reply is not cached: the same request reaches the provider again.
    again = httpx2.post(
        f"http://127.0.0.1:{port}/v1/messages",
        content=body.replace(b'"stream": true', b'"stream": false'),
        headers={"x-api-key": "alice-secret"},
        timeout=10,
    )
    assert again.status_code == 200 and again.headers["x-cache"] == "MISS"


def test_the_sdk_streams_over_a_real_socket_as_events_are_written(
    served: tuple[FastAPI, int], slow: SlowProvider
) -> None:
    _, port = served
    client = anthropic.Anthropic(
        api_key="alice-secret", base_url=f"http://127.0.0.1:{port}", max_retries=0, timeout=20
    )
    arrivals: list[float] = []
    started = time.monotonic()
    with client.messages.stream(
        model="mock-1", max_tokens=100, messages=[{"role": "user", "content": "one two three four five six"}]
    ) as stream:
        for _ in stream.text_stream:
            arrivals.append(time.monotonic() - started)
        message = stream.get_final_message()
    assert message.content[0].text == "[mock] You said: one two three four five six"
    assert (message.usage.input_tokens, message.usage.output_tokens) == (6, 9)
    assert slow.finished
    # Nine words 20 ms apart: the first reaches the client well before the
    # last, which it could not if the reply were sent in one piece.
    assert len(arrivals) == 9
    assert arrivals[-1] - arrivals[0] > 0.08
    assert _usage(port)["output_tokens"] == 9


def test_the_async_sdk_can_stop_reading_early(
    served: tuple[FastAPI, int], slow: SlowProvider
) -> None:
    import asyncio

    _, port = served

    async def read_three() -> list[str]:
        client = anthropic.AsyncAnthropic(
            api_key="alice-secret", base_url=f"http://127.0.0.1:{port}", max_retries=0, timeout=20
        )
        pieces: list[str] = []
        stream = await client.messages.create(
            model="mock-1",
            max_tokens=500,
            messages=[{"role": "user", "content": LONG_PROMPT}],
            stream=True,
        )
        async for event in stream:
            if event.type == "content_block_delta":
                pieces.append(event.delta.text)  # type: ignore[union-attr]
                if len(pieces) == 3:
                    break
        await stream.close()
        await client.close()
        return pieces

    assert asyncio.run(read_three()) == ["[mock]", " You", " said:"]
    assert slow.closed.wait(10) and not slow.finished
    _wait_for(lambda: bool(_usage(port)["requests"]), "the abandoned stream was not billed")
    assert _usage(port)["input_tokens"] == 200
