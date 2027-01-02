"""The Anthropic provider driven by the real SDK against a local stub.

The stub is a small ASGI application written here that speaks the Messages
wire format. The SDK's clients are wired straight into it, so no socket is
opened and nothing leaves the machine; ``ANTHROPIC_API_KEY`` is never read.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from llm_gateway.providers import ProviderError, ProviderMessage, ProviderRequest
from llm_gateway.providers.anthropic import FALLBACK_BETA, AnthropicProvider

UPSTREAM_KEY = "sk-upstream-test-key"
UPSTREAM_URL = "http://upstream.test"
HELLO = [{"role": "user", "content": "hello upstream"}]

USAGE = {
    "input_tokens": 20,
    "cache_creation_input_tokens": 5,
    "cache_read_input_tokens": 100,
    "output_tokens": 7,
}
BLOCKS = [
    {"type": "thinking", "thinking": "", "signature": "c2ln"},
    {"type": "text", "text": "Hello from the stub."},
]


def _sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events
    )


def _stream_events(model: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "message_start",
            "message": {
                "id": "msg_upstream_1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {**USAGE, "output_tokens": 1},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "c2ln"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "ping"},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello from"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": " the stub."}},
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    ]


class Upstream:
    """A stand-in for api.anthropic.com. ``mode`` picks how it answers."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.extra: dict[str, Any] = {}  # more fields of the message
        self.requests: list[dict[str, Any]] = []
        self.app = Starlette(routes=[Route("/v1/messages", self.messages, methods=["POST"])])

    async def messages(self, request: Request) -> Response:
        body = await request.json()
        self.requests.append(
            {"body": body, "headers": dict(request.headers), "query": dict(request.query_params)}
        )
        if self.mode == "overloaded":
            return JSONResponse(
                {"type": "error", "error": {"type": "overloaded_error", "message": "secret detail"}},
                status_code=529,
            )
        if self.mode == "rate_limited":
            return JSONResponse(
                {"type": "error", "error": {"type": "rate_limit_error", "message": "secret detail"}},
                status_code=429,
                headers={"retry-after": "12", "x-should-retry": "false"},
            )
        if not body.get("stream"):
            return JSONResponse(
                {
                    "id": "msg_upstream_1",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": BLOCKS,
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": USAGE,
                    **self.extra,
                }
            )
        events = _stream_events(body["model"])
        events[-2]["delta"].update({k: v for k, v in self.extra.items() if k != "id"})
        if self.mode == "error_mid_stream":
            events = [
                *events[:8],
                {"type": "error", "error": {"type": "overloaded_error", "message": "secret detail"}},
            ]
        return StreamingResponse(iter([_sse(events)]), media_type="text/event-stream")


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def provider(upstream: Upstream) -> Iterator[AnthropicProvider]:
    with TestClient(upstream.app, base_url=UPSTREAM_URL) as sync_http:
        yield AnthropicProvider(
            model="claude-sonnet-5-6",
            client=anthropic.Anthropic(
                api_key=UPSTREAM_KEY, base_url=UPSTREAM_URL, http_client=sync_http, max_retries=0
            ),
            async_client=anthropic.AsyncAnthropic(
                api_key=UPSTREAM_KEY,
                base_url=UPSTREAM_URL,
                http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=upstream.app)),
                max_retries=0,
            ),
        )


@pytest.fixture
def gateway(
    make_app: Callable[..., FastAPI], provider: AnthropicProvider
) -> Iterator[TestClient]:
    with TestClient(make_app(provider=provider), base_url="http://gateway.test") as http:
        yield http


def sdk(http: TestClient) -> anthropic.Anthropic:
    return anthropic.Anthropic(
        api_key="alice-secret", base_url="http://gateway.test", http_client=http, max_retries=0
    )


def test_a_messages_request_is_passed_on_as_the_caller_wrote_it(
    gateway: TestClient, upstream: Upstream
) -> None:
    tools = [{"name": "lookup", "description": "d", "input_schema": {"type": "object"}}]
    message = sdk(gateway).messages.create(
        model="claude-sonnet-5-6",
        max_tokens=300,
        system=[{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}],
        messages=HELLO,
        tools=tools,
        thinking={"type": "adaptive"},
        output_config={"effort": "low"},
    )
    sent = upstream.requests[-1]["body"]
    assert sent == {
        "model": "claude-sonnet-5-6",
        "max_tokens": 300,
        "system": [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}],
        "messages": HELLO,
        "tools": tools,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "low"},
    }
    # The answer comes back block for block, with the upstream's own usage figures.
    assert [block.model_dump(exclude_none=True) for block in message.content] == BLOCKS
    assert message.usage.model_dump(exclude_none=True) == USAGE
    assert message.id.startswith("msg_") and message.id != "msg_upstream_1"
    # Prompt-cache reads and writes count towards the budget as input.
    usage = gateway.get("/v1/usage", headers={"x-api-key": "alice-secret"}).json()
    assert (usage["input_tokens"], usage["output_tokens"]) == (125, 7)


def test_the_gateway_effort_setting_is_not_added_to_a_messages_request(
    gateway: TestClient, upstream: Upstream
) -> None:
    sdk(gateway).messages.create(model="claude-sonnet-5-6", max_tokens=5, messages=HELLO)
    assert "output_config" not in upstream.requests[-1]["body"]
    # /v1/chat still gets it, as before.
    gateway.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"x-api-key": "alice-secret"},
    )
    assert upstream.requests[-1]["body"]["output_config"] == {"effort": "medium"}


KEY = {"x-api-key": "alice-secret"}
#: Body fields named after the options of the SDK call the gateway makes. Read
#: as options they would replace the checked model and token cap, add headers
#: and a query string to the upstream request, and make the call time out.
SDK_OPTIONS: dict[str, Any] = {
    "extra_body": {"model": "claude-fable-5-2", "max_tokens": 128_000, "stream": True},
    "extra_headers": {"anthropic-beta": "anything-2099", "x-injected": "1"},
    "extra_query": {"injected": "1"},
    "timeout": 0.001,
}


@pytest.mark.parametrize("stream", [False, True])
def test_a_body_field_named_like_an_sdk_option_stays_a_body_field(
    make_app: Callable[..., FastAPI], provider: AnthropicProvider, upstream: Upstream, stream: bool
) -> None:
    """A caller cannot reach the options of the gateway's own SDK call.

    These fields were once handed to the SDK as keyword arguments, so a
    key limited to one model could be answered by any other.
    """
    app = make_app(provider=provider, key_models={"alice": frozenset({"claude-sonnet-5-6"})})
    body = {
        "model": "claude-sonnet-5-6",
        "max_tokens": 16,
        "messages": HELLO,
        "stream": stream,
        **SDK_OPTIONS,
    }
    with TestClient(app, base_url="http://gateway.test") as http:
        named_directly = http.post(
            "/v1/messages", json={**body, "model": "claude-fable-5-2"}, headers=KEY
        )
        response = http.post("/v1/messages", json=body, headers=KEY)
        usage = http.get("/v1/usage", headers=KEY).json()
    assert named_directly.status_code == 403
    assert response.status_code == 200
    (request,) = upstream.requests
    sent = request["body"]
    assert (sent["model"], sent["max_tokens"]) == ("claude-sonnet-5-6", 16)
    assert bool(sent.get("stream")) is stream
    # The upstream gets them as body fields it does not know, and refuses them itself.
    assert {name: sent[name] for name in SDK_OPTIONS} == SDK_OPTIONS
    assert request["query"] == {}
    assert "x-injected" not in request["headers"]
    assert "anything-2099" not in request["headers"].get("anthropic-beta", "")
    assert [row["model"] for row in usage["by_model"]] == ["claude-sonnet-5-6"]


def test_a_field_the_sdk_has_no_argument_for_is_passed_on(
    gateway: TestClient, upstream: Upstream
) -> None:
    """Whether a field is valid is the upstream's decision, not the installed SDK's."""
    fields = {"temperature": 0.2, "top_k": 5, "a_field_from_next_year": {"on": True}}
    response = gateway.post(
        "/v1/messages",
        json={"model": "claude-sonnet-5-6", "max_tokens": 16, "messages": HELLO, **fields},
        headers=KEY,
    )
    assert response.status_code == 200
    sent = upstream.requests[-1]["body"]
    assert {name: sent[name] for name in fields} == fields


@pytest.mark.parametrize("refusal_fallback", [False, True])
def test_a_caller_cannot_name_fallback_models(
    make_app: Callable[..., FastAPI],
    provider: AnthropicProvider,
    upstream: Upstream,
    refusal_fallback: bool,
) -> None:
    """``fallbacks`` names other models to answer, so only the gateway sets it."""
    backend = AnthropicProvider(
        model="claude-sonnet-5-6",
        client=provider._client,
        async_client=provider._async_client,
        refusal_fallback=refusal_fallback,
    )
    body = {"model": "claude-sonnet-5-6", "max_tokens": 16, "messages": HELLO}
    with TestClient(make_app(provider=backend), base_url="http://gateway.test") as http:
        for stream in (False, True):
            response = http.post(
                "/v1/messages",
                json={**body, "stream": stream, "fallbacks": [{"model": "claude-fable-5-2"}]},
                headers=KEY,
            )
            assert response.status_code == 400
            assert response.json()["error"] == {
                "type": "invalid_request_error",
                "message": "The gateway sets 'fallbacks' itself; a request cannot.",
            }
        assert upstream.requests == []
        assert http.post("/v1/messages", json=body, headers=KEY).status_code == 200
    assert upstream.requests[-1]["body"].get("fallbacks") == ("default" if refusal_fallback else None)


def test_keys_stay_on_their_own_side(gateway: TestClient, upstream: Upstream) -> None:
    response = gateway.post(
        "/v1/messages",
        json={"model": "claude-sonnet-5-6", "max_tokens": 5, "stream": True, "messages": HELLO},
        headers={"x-api-key": "alice-secret"},
    )
    seen = json.dumps(upstream.requests[-1])
    # The upstream is sent the provider's key and never the caller's.
    assert UPSTREAM_KEY in seen and "alice-secret" not in seen
    # The caller never sees the provider's key.
    assert UPSTREAM_KEY not in response.text and UPSTREAM_KEY not in str(response.headers)


def test_a_stream_is_relayed_event_for_event(gateway: TestClient, upstream: Upstream) -> None:
    response = gateway.post(
        "/v1/messages",
        json={"model": "claude-sonnet-5-6", "max_tokens": 50, "stream": True, "messages": HELLO},
        headers={"x-api-key": "alice-secret"},
    )
    assert upstream.requests[-1]["body"]["stream"] is True
    received = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    expected = [event for event in _stream_events("claude-sonnet-5-6") if event["type"] != "ping"]
    expected[0]["message"]["id"] = f"msg_{response.headers['request-id']}"
    assert received == expected
    with sdk(gateway).messages.stream(
        model="claude-sonnet-5-6",
        max_tokens=50,
        messages=HELLO,
        extra_headers={"X-Gateway-Cache": "bypass"},
    ) as stream:
        message = stream.get_final_message()
    assert [block.type for block in message.content] == ["thinking", "text"]
    assert message.content[0].signature == "c2ln"
    assert message.content[1].text == "Hello from the stub."
    usage = gateway.get("/v1/usage", headers={"x-api-key": "alice-secret"}).json()
    assert (usage["requests"], usage["input_tokens"], usage["output_tokens"]) == (2, 250, 14)


STOP_DETAILS = {"type": "refusal", "category": "cyber", "explanation": "No."}
CONTAINER = {"id": "container_1", "expires_at": "2027-01-02T10:00:00Z"}


@pytest.mark.parametrize("first_is_stream", [False, True])
def test_other_fields_of_the_message_reach_the_caller_also_from_the_cache(
    gateway: TestClient, upstream: Upstream, first_is_stream: bool
) -> None:
    upstream.extra = {"stop_details": STOP_DETAILS, "container": None, "id": "msg_upstream_2"}

    def ask(stream: bool) -> Any:
        if not stream:
            return sdk(gateway).messages.create(model="claude-sonnet-5-6", max_tokens=50, messages=HELLO)
        with sdk(gateway).messages.stream(
            model="claude-sonnet-5-6", max_tokens=50, messages=HELLO
        ) as events:
            return events.get_final_message()

    for stream in (first_is_stream, not first_is_stream, first_is_stream):
        message = ask(stream)
        assert message.stop_details is not None, f"lost with stream={stream}"
        assert message.stop_details.to_dict() == STOP_DETAILS
        assert message.container is None
        assert message.id.startswith("msg_") and message.id != "msg_upstream_2"
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_an_answer_with_a_container_keeps_it_and_is_not_cached(
    gateway: TestClient, upstream: Upstream, stream: bool
) -> None:
    upstream.extra = {"container": CONTAINER}
    body = {"model": "claude-sonnet-5-6", "max_tokens": 50, "stream": stream, "messages": HELLO}
    for turn in (1, 2):
        response = gateway.post("/v1/messages", json=body, headers={"x-api-key": "alice-secret"})
        assert response.headers["x-cache"] == "MISS"
        assert json.dumps(CONTAINER, separators=(",", ":")) in response.text
        assert len(upstream.requests) == turn


def test_an_error_event_from_the_upstream_reaches_the_caller_without_its_text(
    gateway: TestClient, upstream: Upstream
) -> None:
    upstream.mode = "error_mid_stream"
    response = gateway.post(
        "/v1/messages",
        json={"model": "claude-sonnet-5-6", "max_tokens": 50, "stream": True, "messages": HELLO},
        headers={"x-api-key": "alice-secret"},
    )
    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[-1] == {
        "type": "error",
        "error": {"type": "overloaded_error", "message": "The upstream provider is overloaded."},
    }
    assert "secret detail" not in response.text
    with pytest.raises(anthropic.APIStatusError) as caught, sdk(gateway).messages.stream(
        model="claude-sonnet-5-6", max_tokens=50, messages=HELLO
    ) as stream:
        stream.get_final_message()
    assert caught.value.body["error"]["type"] == "overloaded_error"  # type: ignore[index]
    # Billed for what message_start reported: 125 input tokens and 1 output, twice.
    usage = gateway.get("/v1/usage", headers={"x-api-key": "alice-secret"}).json()
    assert (usage["requests"], usage["input_tokens"], usage["output_tokens"]) == (2, 250, 2)


@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_an_upstream_refusal_before_the_reply_starts_is_an_http_error(
    gateway: TestClient, upstream: Upstream, stream: bool
) -> None:
    upstream.mode = "overloaded"
    with pytest.raises(anthropic.InternalServerError) as overloaded:
        sdk(gateway).messages.create(
            model="claude-sonnet-5-6", max_tokens=5, messages=HELLO, stream=stream
        )
    assert overloaded.value.status_code == 503
    assert overloaded.value.body["error"] == {  # type: ignore[index]
        "type": "overloaded_error",
        "message": "The upstream provider is overloaded.",
    }
    upstream.mode = "rate_limited"
    with pytest.raises(anthropic.RateLimitError) as limited:
        sdk(gateway).messages.create(
            model="claude-sonnet-5-6", max_tokens=5, messages=HELLO, stream=stream
        )
    assert limited.value.response.headers["retry-after"] == "12"
    assert "secret detail" not in limited.value.response.text
    assert gateway.get("/v1/usage", headers={"x-api-key": "alice-secret"}).json()["requests"] == 0


class _FakeStream:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        for event in self._events:
            yield event

    async def close(self) -> None:
        self.closed = True


class _FakeAsyncMessages:
    def __init__(self, stream: _FakeStream) -> None:
        self.calls: list[dict[str, Any]] = []
        self._stream = stream

    async def create(self, **kwargs: Any) -> _FakeStream:
        self.calls.append(kwargs)
        return self._stream


def _drain(provider: AnthropicProvider, request: ProviderRequest, limit: int = 99) -> list[Any]:
    import asyncio

    async def run() -> list[Any]:
        events = []
        iterator = provider.stream(request)
        async for event in iterator:
            events.append(event)
            if len(events) == limit:
                break
        await iterator.aclose()  # type: ignore[attr-defined]
        return events

    return asyncio.run(run())


def _messages_request() -> ProviderRequest:
    return ProviderRequest(
        (ProviderMessage("user", "hi"),), 50, params={"messages": HELLO, "stream": True}
    )


def test_refusal_fallback_streams_through_the_beta_endpoint() -> None:
    plain, beta = (_FakeAsyncMessages(_FakeStream(_stream_events("m"))) for _ in range(2))
    client = SimpleNamespace(messages=plain, beta=SimpleNamespace(messages=beta))
    provider = AnthropicProvider(async_client=client, refusal_fallback=True)
    events = _drain(provider, _messages_request())
    assert plain.calls == []
    assert beta.calls == [
        {
            "model": "claude-sonnet-5-6",
            "max_tokens": 50,
            "messages": HELLO,
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
            "stream": True,
        }
    ]
    assert events[-1] == {"type": "message_stop"}


def test_leaving_a_stream_early_closes_the_upstream_response() -> None:
    stream = _FakeStream(_stream_events("m"))
    client = SimpleNamespace(messages=_FakeAsyncMessages(stream))
    events = _drain(AnthropicProvider(async_client=client), _messages_request(), limit=2)
    assert len(events) == 2 and stream.closed


def test_a_provider_built_for_one_kind_of_call_refuses_the_other() -> None:
    only_async = AnthropicProvider(async_client=SimpleNamespace())
    with pytest.raises(ProviderError, match="no client for plain requests"):
        only_async.complete(_messages_request())
    only_sync = AnthropicProvider(client=SimpleNamespace())
    with pytest.raises(ProviderError, match="no client for streaming"):
        _drain(only_sync, _messages_request())


@pytest.mark.parametrize(
    ("kind", "status", "message"),
    [
        ("overloaded_error", 503, "The upstream provider is overloaded."),
        ("rate_limit_error", 429, "Upstream provider rate limit reached."),
        ("timeout_error", 504, "The upstream provider did not answer in time."),
        ("api_error", 502, "Upstream provider reported an error in the stream (api_error)."),
        # A type that is not a plain identifier is not echoed back.
        ("sk-ant-leaked key!", 502, "Upstream provider reported an error in the stream (unknown)."),
        (None, 502, "Upstream provider reported an error in the stream (unknown)."),
    ],
)
def test_an_error_event_is_mapped_by_its_type(
    gateway: TestClient, upstream: Upstream, kind: object, status: int, message: str
) -> None:
    """The upstream sends the error as the very first event, so it is an HTTP error."""

    async def only_an_error(request: Request) -> Response:
        event = {"type": "error", "error": {"type": kind, "message": "secret detail"}}
        return StreamingResponse(iter([_sse([event])]), media_type="text/event-stream")

    upstream.app.router.routes[0] = Route("/v1/messages", only_an_error, methods=["POST"])
    response = gateway.post(
        "/v1/messages",
        json={"model": "claude-sonnet-5-6", "max_tokens": 5, "stream": True, "messages": HELLO},
        headers={"x-api-key": "alice-secret"},
    )
    assert response.status_code == status
    assert response.json()["error"]["message"] == message
    assert "secret detail" not in response.text and "leaked" not in response.text
