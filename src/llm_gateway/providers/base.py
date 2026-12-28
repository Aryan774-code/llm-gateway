"""The provider interface every backend implements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class ProviderMessage:
    """A provider-neutral chat message."""

    role: str
    content: str


@dataclass(frozen=True)
class ProviderRequest:
    """Everything a provider needs to produce one completion."""

    messages: tuple[ProviderMessage, ...]
    max_tokens: int


@dataclass(frozen=True)
class ProviderResult:
    """A completed call, normalised across providers."""

    content: str
    model: str
    finish_reason: str
    input_tokens: int
    output_tokens: int


class ProviderError(Exception):
    """A provider call failed in a way the gateway should report to the client.

    ``status_code`` is the HTTP status the gateway returns. ``message`` must be
    safe to show to callers: no credentials and no upstream response bodies.
    """

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@runtime_checkable
class Provider(Protocol):
    """A backend that can answer a chat request.

    Implementations are called from worker threads, so they must be safe to
    use concurrently.
    """

    name: str
    model: str

    def complete(self, request: ProviderRequest) -> ProviderResult:
        """Return a completion for ``request`` or raise :class:`ProviderError`."""
        ...
