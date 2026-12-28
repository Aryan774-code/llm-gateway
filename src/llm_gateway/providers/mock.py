"""A deterministic provider that needs no network and no credentials."""

from __future__ import annotations

from .base import ProviderRequest, ProviderResult


def count_tokens(text: str) -> int:
    """Approximate a token count as the number of whitespace-separated words.

    Real tokenizers differ; this only has to be stable so tests and demos are
    reproducible.
    """
    return len(text.split())


class MockProvider:
    """Echo-style provider used by default and in tests.

    The reply depends only on the request, so identical requests always produce
    identical responses and token counts.
    """

    name = "mock"

    def __init__(self, model: str = "mock-1") -> None:
        self.model = model
        self.calls = 0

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
