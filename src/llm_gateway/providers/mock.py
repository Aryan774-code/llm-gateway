"""A deterministic provider that needs no network and no credentials."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from .base import ProviderRequest, ProviderResult, StreamEvent


def count_tokens(text: str) -> int:
    """Approximate a token count as the number of whitespace-separated words.

    Real tokenizers differ; this only has to be stable so tests and demos are
    reproducible.
    """
    return len(text.split())


class MockProvider:
    """Echo-style provider used by default and in tests.

    The reply depends only on the request, so identical requests always produce
    identical responses and token counts. A streamed reply carries the same
    text, one word per event, and the same counts.

    Args:
        model: Model name reported when a request names none.
        stream_delay_seconds: Pause before each streamed word, to imitate a
            model that takes time to write. Only ``stream`` uses it.
    """

    name = "mock"

    def __init__(self, model: str = "mock-1", *, stream_delay_seconds: float = 0.0) -> None:
        self.model = model
        self.calls = 0
        self.stream_delay_seconds = stream_delay_seconds

    def complete(self, request: ProviderRequest) -> ProviderResult:
        """Return a canned reply built from the last user message."""
        self.calls += 1
        last_user = next(
            (m.content for m in reversed(request.messages) if m.role == "user"), ""
        )
        words = f"[mock] You said: {last_user}".split()
        truncated = len(words) > request.max_tokens
        reply = " ".join(words[: request.max_tokens])
        return ProviderResult(
            content=reply,
            model=request.model or self.model,
            finish_reason="max_tokens" if truncated else "end_turn",
            input_tokens=sum(count_tokens(m.content) for m in request.messages),
            output_tokens=count_tokens(reply),
        )

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """Yield the reply ``complete`` would give, as Messages stream events."""
        result = self.complete(request)
        yield {
            "type": "message_start",
            "message": {
                "id": "msg_mock",
                "type": "message",
                "role": "assistant",
                "model": result.model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": result.input_tokens, "output_tokens": 0},
            },
        }
        yield {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }
        for position, word in enumerate(result.content.split(" ") if result.content else []):
            # Also a point at which a cancelled request stops.
            await asyncio.sleep(self.stream_delay_seconds)
            yield {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": word if position == 0 else f" {word}"},
            }
        yield {"type": "content_block_stop", "index": 0}
        yield {
            "type": "message_delta",
            "delta": {"stop_reason": result.finish_reason, "stop_sequence": None},
            "usage": {"output_tokens": result.output_tokens},
        }
        yield {"type": "message_stop"}
