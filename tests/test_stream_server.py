"""Over a real socket: streams whose client goes away, and bodies that are refused.

An in-process test client cannot hang up half way through a response or still
be sending when the answer comes, so these tests start uvicorn on ``127.0.0.1`` (an OS-chosen port) and talk to it over
TCP. Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import anthropic
import httpx2
import pytest
import uvicorn
from fastapi import FastAPI

from llm_gateway import app as app_module
from llm_gateway import middleware
from llm_gateway.providers import MockProvider, ProviderError, ProviderRequest, StreamEvent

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


@contextmanager
def serving(app: FastAPI) -> Iterator[int]:
    """Run ``app`` on a real local port and yield the port."""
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
        yield port
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.fixture
def served(make_app: Callable[..., FastAPI], slow: SlowProvider) -> Iterator[tuple[FastAPI, int]]:
    """The application with the slow provider; yields it and its port."""
    app = make_app(provider=slow)
    with serving(app) as port:
        yield app, port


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


# --- a client with a budget has a limited number of unfinished streams ------


class HeldProvider(MockProvider):
    """Starts each stream and holds it until the test lets it go on."""

    def __init__(self) -> None:
        super().__init__()
        self.let_go = threading.Event()
        self.fail: ProviderError | None = None
        self.running = 0
        self.most = 0
        self.started = 0

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        self.started += 1
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            async for event in super().stream(request):
                if event["type"] == "content_block_start":
                    while not self.let_go.is_set():
                        await asyncio.sleep(0.005)
                if self.fail is not None:
                    raise self.fail
                yield event
        finally:
            self.running -= 1


def _stream_request(key: str = "alice-secret", text: str = LONG_PROMPT) -> bytes:
    body = json.dumps(
        {
            "model": "mock-1",
            "max_tokens": 500,
            "stream": True,
            "messages": [{"role": "user", "content": text}],
        }
    ).encode()
    return (
        b"POST /v1/messages HTTP/1.1\r\nHost: gateway\r\nx-api-key: %s\r\nConnection: close\r\n"
        b"X-Gateway-Cache: bypass\r\nContent-Type: application/json\r\n"
        b"Content-Length: %d\r\n\r\n" % (key.encode(), len(body)) + body
    )


def _open_stream(port: int, key: str = "alice-secret") -> socket.socket:
    connection = socket.create_connection(("127.0.0.1", port), timeout=15)
    connection.sendall(_stream_request(key))
    return connection


def _read_all(connection: socket.socket) -> bytes:
    received = b""
    with connection:
        while chunk := connection.recv(65536):
            received += chunk
    return received


def _count(app: FastAPI, line: str) -> bool:
    return line in app.state.metrics.render()


def test_streams_of_a_client_with_a_budget_wait_and_then_see_what_was_spent(
    make_app: Callable[..., FastAPI], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "_STREAMS_PER_BUDGET", 2, raising=False)
    provider = HeldProvider()
    # One stream costs about 400 tokens: two of them use the budget up.
    app = make_app(provider=provider, key_monthly_tokens={"alice": 500})
    with serving(app) as port:
        alice = [_open_stream(port) for _ in range(6)]
        _wait_for(lambda: provider.running >= 2, "no stream was started")
        bob = [_open_stream(port, "bob-secret") for _ in range(4)]
        _wait_for(lambda: provider.running >= 6, "a client without a budget was held up")
        time.sleep(0.2)
        assert provider.running == 6  # four of alice's are waiting
        provider.let_go.set()
        answers = [_read_all(connection) for connection in alice]
        assert sum(b"message_stop" in answer for answer in answers) == 2
        refused = [answer for answer in answers if answer.startswith(b"HTTP/1.1 429")]
        assert len(refused) == 4 and all(b"Monthly token budget exceeded" in a for a in refused)
        assert all(b"message_stop" in _read_all(connection) for connection in bob)
        assert provider.most == 6 and provider.started == 6


def test_every_way_a_stream_ends_gives_its_place_back(
    make_app: Callable[..., FastAPI], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "_STREAMS_PER_BUDGET", 1, raising=False)
    provider = HeldProvider()
    app = make_app(provider=provider, key_monthly_tokens={"alice": 1_000_000})

    def completes() -> None:
        provider.let_go.set()
        assert b"message_stop" in _read_all(_open_stream(port))
        provider.let_go.clear()

    with serving(app) as port:
        completes()

        # The client hangs up in the middle, and another one while it waits for its turn.
        first = _open_stream(port)
        _wait_for(lambda: provider.running == 1, "the stream was not started")
        waiting = _open_stream(port)
        next_in_line = _open_stream(port)
        time.sleep(0.2)
        assert provider.started == 2  # one before, one now
        waiting.close()
        _wait_for(
            lambda: _count(app, '{route="/v1/messages",status="499"} 1'),
            "the gateway did not notice that a waiting client had gone",
        )
        first.close()
        _wait_for(lambda: provider.started == 3, "the next one in line did not get the place")
        provider.let_go.set()
        assert b"message_stop" in _read_all(next_in_line)
        provider.let_go.clear()
        # The abandoned stream was billed before its place was given back.
        assert _usage(port)["requests"] == 3

        # The upstream refuses the call, and then fails in the middle.
        provider.fail = ProviderError("Overloaded.", status_code=503)
        assert _read_all(_open_stream(port)).startswith(b"HTTP/1.1 503")
        provider.fail = None
        broken = _open_stream(port)
        received = b""
        while b"message_start" not in received:  # the headers may come on their own
            received += broken.recv(65536)
        provider.fail = ProviderError("Overloaded.", status_code=503)
        provider.let_go.set()
        assert b"event: error" in _read_all(broken)
        provider.fail = None
        completes()
        assert provider.running == 0 and provider.most == 1


# --- a refused body is read to its end, within limits -----------------------


@pytest.mark.parametrize("path", ["/v1/chat", "/v1/messages"])
@pytest.mark.parametrize("chunked", [False, True])
def test_a_client_that_is_still_sending_gets_the_413(
    served: tuple[FastAPI, int], path: str, chunked: bool
) -> None:
    _, port = served
    body = b"x" * (10 * 1024 * 1024)
    pieces = (body[at : at + 65536] for at in range(0, len(body), 65536))
    for _ in range(3):
        response = httpx2.post(
            f"http://127.0.0.1:{port}{path}",
            content=pieces if chunked else body,
            headers={"x-api-key": "alice-secret"},
            timeout=20,
        )
        assert response.status_code == 413
        assert "larger than 1048576 bytes" in response.text
        if chunked:
            break  # the pieces can be sent once


@pytest.mark.parametrize("expect", [b"", b"Expect: 100-continue\r\n"])
def test_a_slow_sender_cannot_hold_the_connection_of_a_refused_body(
    served: tuple[FastAPI, int], monkeypatch: pytest.MonkeyPatch, expect: bytes
) -> None:
    _, port = served
    # Nobody waits for the body of a client that asked before sending it.
    monkeypatch.setattr(middleware, "DISCARD_MAX_SECONDS", 60 if expect else 0.5)
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(
            b"POST /v1/chat HTTP/1.1\r\nHost: gateway\r\n" + expect
            + b"Content-Length: 500000000\r\n\r\n"
        )
        started = time.monotonic()
        received = b""
        while b"larger than" not in received:
            received += connection.recv(4096)
        assert received.startswith(b"HTTP/1.1 413")
        answered = time.monotonic() - started
        with pytest.raises(OSError):  # reset or aborted: the other side has closed
            while time.monotonic() - started < 10:
                if not expect:
                    connection.sendall(b"x")
                elif not connection.recv(4096):
                    raise ConnectionResetError
                time.sleep(0.02)
        closed = time.monotonic() - started
    assert closed < 8
    if not expect:
        assert closed - answered > 0.1  # the answer did not wait for the discarding


@pytest.mark.parametrize("declared", [True, False])
def test_an_endless_body_is_cut_off_after_the_byte_limit(
    monkeypatch: pytest.MonkeyPatch, declared: bool
) -> None:
    monkeypatch.setattr(middleware, "DISCARD_MAX_BYTES", 1000)
    sent: list[dict[str, Any]] = []
    reads_before_answer: list[int] = []
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x" * 100, "more_body": True}

    async def send(message: Any) -> None:
        if not sent:
            reads_before_answer.append(reads)
        sent.append(message)

    async def app(scope: Any, receive: Any, send: Any) -> None:
        while True:
            await receive()

    headers = [(b"content-length", b"99999999")] if declared else []
    scope = {"type": "http", "path": "/v1/chat", "headers": headers}
    limited = middleware.BodyLimitMiddleware(app, max_bytes=250)
    asyncio.run(limited(scope, receive, send))  # type: ignore[arg-type]
    before = 0 if declared else 3
    assert reads_before_answer == [before] and reads == before + 10
    assert [m.get("status") for m in sent] == [413, None, None]
    assert [m.get("more_body") for m in sent] == [None, True, False]
