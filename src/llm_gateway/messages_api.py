"""The Anthropic Messages wire format, as served on ``POST /v1/messages``.

Request validation, the response and error bodies, and the server-sent events
of a streamed reply: turning them into bytes, collecting them back into one
result, and replaying a stored result as a well-formed stream.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Iterator, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .providers.base import MESSAGE_FIELDS, ProviderMessage, ProviderResult, StreamEvent

#: Fields of the body the gateway reads itself; everything else is passed on.
_OWN_FIELDS = frozenset({"model", "max_tokens", "stream"})
#: Content blocks whose ``input`` is streamed as ``input_json_delta`` events.
_TOOL_INPUT_BLOCKS = frozenset({"tool_use", "server_tool_use", "mcp_tool_use"})
#: Fields of a message that a stream sends at its end: in the ``delta`` of
#: ``message_delta``, and beside it. Every other one is in ``message_start``.
_DELTA_FIELDS = frozenset({"container", "stop_details"})
_BESIDE_DELTA_FIELDS = frozenset({"context_management", "input_transformations"})
_CACHE_TOKEN_FIELDS = ("cache_creation_input_tokens", "cache_read_input_tokens")

#: ``error.type`` for each status the gateway answers with.
_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    503: "overloaded_error",
    504: "timeout_error",
    529: "overloaded_error",
}


def error_type(status: int) -> str:
    """Return the Messages API ``error.type`` that goes with an HTTP status."""
    if status in _ERROR_TYPES:
        return _ERROR_TYPES[status]
    return "invalid_request_error" if 400 <= status < 500 else "api_error"


def error_body(status: int, message: str, request_id: str | None = None) -> dict[str, Any]:
    """Build an error body in the Messages API shape."""
    body: dict[str, Any] = {
        "type": "error",
        "error": {"type": error_type(status), "message": message},
    }
    if request_id is not None:
        body["request_id"] = request_id
    return body


class MessageParam(BaseModel):
    """One entry of ``messages``."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant", "system"]
    content: str | list[dict[str, Any]] = Field(min_length=1)


class MessagesRequest(BaseModel):
    """Body of ``POST /v1/messages``.

    Only the fields the gateway acts on are checked here. Any other field
    (``tools``, ``thinking``, ``output_config``, ``metadata`` and so on) is
    accepted and handed to the provider unchanged.
    """

    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$")
    max_tokens: int = Field(ge=1, le=128_000)
    messages: list[MessageParam] = Field(min_length=1)
    system: str | list[dict[str, Any]] | None = None
    stream: bool = False


def _text_of(content: str | list[dict[str, Any]] | None) -> str:
    """The plain text in a ``content`` or ``system`` value; other blocks add nothing."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = [
        block["text"]
        for block in content
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return "\n".join(parts)


def text_messages(body: MessagesRequest) -> tuple[ProviderMessage, ...]:
    """The conversation as plain text, for providers that do not speak this format."""
    messages = [ProviderMessage(m.role, _text_of(m.content)) for m in body.messages]
    system = _text_of(body.system)
    if system:
        messages.insert(0, ProviderMessage("system", system))
    return tuple(messages)


def passthrough_params(raw: bytes) -> dict[str, Any]:
    """The body's own fields, as sent, without the ones the gateway handles.

    Raises:
        ValueError: The body holds something that cannot be sent on as JSON
            (a number that is not finite, or text that is not valid Unicode).
    """

    def refuse(constant: str) -> Any:
        raise ValueError(f"{constant} is not a JSON number")

    def finite(number: str) -> float:
        value = float(number)
        if not math.isfinite(value):  # 1e999
            raise ValueError("a number is too large")
        return value

    data = json.loads(raw, parse_constant=refuse, parse_float=finite)
    params = {key: value for key, value in data.items() if key not in _OWN_FIELDS}
    # Fails for lone surrogates, which neither a hash nor the upstream can take.
    json.dumps(params, ensure_ascii=False).encode("utf-8")
    return params


def message_id(request_id: str) -> str:
    """The ``id`` of the message answering request ``request_id``."""
    return f"msg_{request_id}"


def _usage(result: ProviderResult) -> dict[str, Any]:
    if result.usage is not None:
        return dict(result.usage)
    return {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens}


def _blocks(result: ProviderResult) -> list[dict[str, Any]]:
    if result.blocks is not None:
        return [dict(block) for block in result.blocks]
    return [{"type": "text", "text": result.content}]


def _stop_reason(result: ProviderResult) -> str | None:
    return None if result.finish_reason == "unknown" else result.finish_reason


def _extra(result: ProviderResult) -> dict[str, Any]:
    """The fields of the message that the gateway only passes on, never one of its own."""
    return {k: v for k, v in (result.extra or {}).items() if k not in MESSAGE_FIELDS}


def message_body(result: ProviderResult, request_id: str) -> dict[str, Any]:
    """Build the ``Message`` object that answers a non-streaming request."""
    return {
        "id": message_id(request_id),
        "type": "message",
        "role": "assistant",
        "model": result.model,
        "content": _blocks(result),
        "stop_reason": _stop_reason(result),
        "stop_sequence": result.stop_sequence,
        "usage": _usage(result),
        **_extra(result),
    }


def encode_event(event: Mapping[str, Any]) -> bytes:
    """Serialise one event as a server-sent event: an ``event:`` and a ``data:`` line."""
    data = json.dumps(event, separators=(",", ":"))
    return f"event: {event['type']}\ndata: {data}\n\n".encode()


def error_event(status: int, message: str) -> dict[str, Any]:
    """The ``error`` event that ends a stream which failed after it had started."""
    return {"type": "error", "error": {"type": error_type(status), "message": message}}


def with_message_id(event: StreamEvent, request_id: str) -> StreamEvent:
    """Return ``event`` with the gateway's own message ID, if it carries one."""
    if event.get("type") != "message_start" or not isinstance(event.get("message"), dict):
        return event
    return {**event, "message": {**event["message"], "id": message_id(request_id)}}


def replay_events(result: ProviderResult, request_id: str) -> Iterator[StreamEvent]:
    """Yield a complete, well-formed event stream for a result that already exists.

    Used for cache hits and for providers that cannot stream: the whole reply
    arrives at once, in the same event order as a live stream.
    """
    usage = _usage(result)
    extra = _extra(result)
    in_delta = {name: extra.pop(name) for name in _DELTA_FIELDS & set(extra)}
    beside_delta = {name: extra.pop(name) for name in _BESIDE_DELTA_FIELDS & set(extra)}
    yield {
        "type": "message_start",
        "message": {
            "id": message_id(request_id),
            "type": "message",
            "role": "assistant",
            "model": result.model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {**usage, "output_tokens": 0},
            **extra,
        },
    }
    for index, block in enumerate(_blocks(result)):
        kind = block.get("type")
        deltas: list[dict[str, Any]] = []
        start = block
        if kind == "text" and {"type", "text"} <= set(block) <= {"type", "text", "citations"}:
            citations = block.get("citations") or []
            start = {**block, "text": "", **({"citations": []} if citations else {})}
            if block["text"]:
                deltas.append({"type": "text_delta", "text": block["text"]})
            deltas.extend({"type": "citations_delta", "citation": one} for one in citations)
        elif kind in _TOOL_INPUT_BLOCKS and isinstance(block.get("input"), dict):
            start = {**block, "input": {}}
            deltas.append({"type": "input_json_delta", "partial_json": json.dumps(block["input"])})
        elif kind == "thinking" and set(block) <= {"type", "thinking", "signature"}:
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas.append({"type": "thinking_delta", "thinking": block.get("thinking", "")})
            deltas.append({"type": "signature_delta", "signature": block.get("signature", "")})
        # Any other block is sent whole in its start event, as the API does for
        # blocks that have no deltas.
        yield {"type": "content_block_start", "index": index, "content_block": start}
        for delta in deltas:
            yield {"type": "content_block_delta", "index": index, "delta": delta}
        yield {"type": "content_block_stop", "index": index}
    yield {
        "type": "message_delta",
        "delta": {
            "stop_reason": _stop_reason(result),
            "stop_sequence": result.stop_sequence,
            **in_delta,
        },
        "usage": {"output_tokens": usage.get("output_tokens", result.output_tokens)},
        **beside_delta,
    }
    yield {"type": "message_stop"}


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class StreamAccumulator:
    """Collects the events of one streamed reply into a :class:`ProviderResult`.

    ``complete`` turns true at ``message_stop``. ``replayable`` turns false
    when an event arrives that this class does not know how to fold into the
    result; such a reply is still passed on and billed, but never cached.
    """

    def __init__(self, default_model: str) -> None:
        self.model = default_model
        self.started = False
        self.complete = False
        self.replayable = True
        self.finish_reason = "unknown"
        self.stop_sequence: str | None = None
        self.usage: dict[str, Any] = {}
        self.extra: dict[str, Any] = {}
        self._blocks: dict[int, dict[str, Any]] = {}
        self._json: dict[int, str] = {}

    def feed(self, event: StreamEvent) -> None:
        """Take one event into account."""
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            if isinstance(message, dict):
                self.started = True
                if isinstance(message.get("model"), str):
                    self.model = message["model"]
                if isinstance(message.get("usage"), dict):
                    self.usage.update(message["usage"])
                self.extra.update({k: v for k, v in message.items() if k not in MESSAGE_FIELDS})
        elif kind == "content_block_start":
            index, block = event.get("index"), event.get("content_block")
            if isinstance(index, int) and isinstance(block, dict):
                self._blocks[index] = copy.deepcopy(block)
            else:
                self.replayable = False
        elif kind == "content_block_delta":
            self._delta(event.get("index"), event.get("delta"))
        elif kind == "content_block_stop":
            index = event.get("index")
            partial = self._json.pop(index, "") if isinstance(index, int) else ""
            if partial:
                try:
                    self._blocks[index]["input"] = json.loads(partial)  # type: ignore[index]
                except (ValueError, KeyError):
                    self.replayable = False
        elif kind == "message_delta":
            delta = event.get("delta")
            if isinstance(delta, dict):
                if isinstance(delta.get("stop_reason"), str):
                    self.finish_reason = delta["stop_reason"]
                if isinstance(delta.get("stop_sequence"), str):
                    self.stop_sequence = delta["stop_sequence"]
                self._late_fields(delta, _DELTA_FIELDS, {"stop_reason", "stop_sequence"})
            self._late_fields(event, _BESIDE_DELTA_FIELDS, {"type", "delta", "usage"})
            if isinstance(event.get("usage"), dict):
                # Cumulative: later figures replace earlier ones.
                self.usage.update({k: v for k, v in event["usage"].items() if v is not None})
        elif kind == "message_stop":
            self.complete = True
        elif kind != "ping":
            self.replayable = False

    def _late_fields(self, sent: dict[str, Any], known: frozenset[str], handled: set[str]) -> None:
        """Keep the fields of the message that come with ``message_delta``."""
        for name in set(sent) - handled:
            value = sent[name]
            if name in known:
                if value is not None or name not in self.extra:
                    self.extra[name] = value
            elif value is not None:
                self.replayable = False

    def _delta(self, index: Any, delta: Any) -> None:
        block = self._blocks.get(index) if isinstance(index, int) else None
        if block is None or not isinstance(delta, dict):
            self.replayable = False
            return
        kind = delta.get("type")
        if kind == "text_delta" and isinstance(delta.get("text"), str):
            block["text"] = f"{block.get('text', '')}{delta['text']}"
        elif kind == "input_json_delta" and isinstance(delta.get("partial_json"), str):
            self._json[index] = self._json.get(index, "") + delta["partial_json"]
        elif kind == "thinking_delta" and isinstance(delta.get("thinking"), str):
            block["thinking"] = f"{block.get('thinking', '')}{delta['thinking']}"
        elif kind == "signature_delta" and isinstance(delta.get("signature"), str):
            block["signature"] = delta["signature"]
        elif kind == "citations_delta" and "citation" in delta:
            block["citations"] = [*(block.get("citations") or []), delta["citation"]]
        else:
            self.replayable = False

    @property
    def input_tokens(self) -> int:
        """Input tokens reported so far, prompt-cache reads and writes included."""
        return _count(self.usage.get("input_tokens")) + sum(
            _count(self.usage.get(name)) for name in _CACHE_TOKEN_FIELDS
        )

    @property
    def output_tokens(self) -> int:
        """Output tokens reported so far."""
        return _count(self.usage.get("output_tokens"))

    def result(self) -> ProviderResult:
        """The reply as collected so far."""
        blocks = tuple(self._blocks[index] for index in sorted(self._blocks))
        text = "".join(
            block["text"]
            for block in blocks
            if block.get("type") == "text" and isinstance(block.get("text"), str)
        )
        return ProviderResult(
            content=text,
            model=self.model,
            finish_reason=self.finish_reason,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            blocks=blocks,
            stop_sequence=self.stop_sequence,
            usage=dict(self.usage),
            extra=dict(self.extra),
        )
