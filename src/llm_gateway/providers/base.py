"""The provider interface every backend implements."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

#: One server-sent event of a streamed reply, in the Anthropic Messages wire
#: shape: a JSON object whose ``type`` is ``message_start``, ``content_block_delta``
#: and so on.
StreamEvent = dict[str, Any]

#: The fields of a ``Message`` that :class:`ProviderResult` has a place of its own
#: for, or that the gateway sets itself. Any other field is an extra one.
MESSAGE_FIELDS = frozenset(
    {"id", "type", "role", "model", "content", "stop_reason", "stop_sequence", "usage"}
)


@dataclass(frozen=True)
class ProviderMessage:
    """A provider-neutral chat message."""

    role: str
    content: str


@dataclass(frozen=True)
class ProviderRequest:
    """Everything a provider needs to produce one completion.

    ``model`` is set when the caller asked for a specific model the gateway
    has agreed to; ``None`` means the provider's configured model.

    ``params`` is set for requests that arrived on ``POST /v1/messages``: the
    body's own fields (``messages``, ``system``, ``tools`` and so on) exactly as
    the caller sent them, without ``model``, ``max_tokens`` and ``stream``. A
    provider that speaks the Messages format passes them on; any other uses
    ``messages``, which always holds the text of the conversation.
    """

    messages: tuple[ProviderMessage, ...]
    max_tokens: int
    model: str | None = None
    params: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ProviderResult:
    """A completed call, normalised across providers.

    ``input_tokens`` and ``output_tokens`` are what the call is billed as.
    The optional fields carry what ``POST /v1/messages`` needs to answer in
    the Messages shape: the content blocks as the upstream returned them
    (``None`` means one text block holding ``content``), the stop sequence
    that ended the reply, the upstream's own ``usage`` object, and in ``extra``
    every other field of the message, such as ``stop_details`` or ``container``.
    """

    content: str
    model: str
    finish_reason: str
    input_tokens: int
    output_tokens: int
    blocks: tuple[Mapping[str, Any], ...] | None = None
    stop_sequence: str | None = None
    usage: Mapping[str, Any] | None = None
    extra: Mapping[str, Any] | None = None


class ProviderError(Exception):
    """A provider call failed in a way the gateway should report to the client.

    ``status_code`` is the HTTP status the gateway returns. ``message`` must be
    safe to show to callers: no credentials and no upstream response bodies.
    ``retry_after`` (seconds), when known, is passed on as a ``Retry-After`` header.
    """

    def __init__(
        self, message: str, *, status_code: int = 502, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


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


@runtime_checkable
class AsyncProvider(Protocol):
    """A backend that can also stream a reply, event by event.

    This sits beside :class:`Provider`; a backend may implement either or
    both. ``stream`` is called from the event loop, not from a worker thread.
    """

    name: str
    model: str

    def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """Yield the reply to ``request`` as Messages stream events.

        The events are ``message_start``, then for each content block
        ``content_block_start``, any number of ``content_block_delta`` and
        ``content_block_stop``, then ``message_delta`` and ``message_stop``.
        Token counts go in the ``usage`` of ``message_start`` (input) and of
        ``message_delta`` (cumulative output). A failure, before or between
        events, is raised as :class:`ProviderError`. Closing the iterator
        must cancel the upstream call.
        """
        ...
