"""Optional provider backed by the Anthropic Messages API.

Requires the ``anthropic`` extra (``pip install -e ".[anthropic]"`` from a clone).
The SDK is imported lazily so the rest of the gateway works without it.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any

import anyio

from ..config import ConfigError
from .base import MESSAGE_FIELDS, ProviderError, ProviderRequest, ProviderResult, StreamEvent

DEFAULT_MODEL = "claude-sonnet-5-6"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_RETRIES = 2
#: An upstream ``Retry-After`` larger than this is capped before it is passed on.
MAX_RETRY_AFTER_SECONDS = 3600.0

#: Body fields of a Messages request that only the gateway may set. A copy a
#: caller sends is never passed on.
_GATEWAY_FIELDS = frozenset({"model", "max_tokens", "stream"})
#: Body fields a caller may not send at all, because they name other models to
#: answer the request and so would get round the gateway's model allow-list.
_REFUSED_FIELDS = frozenset({"fallbacks"})


def _build_client(timeout: float, max_retries: int, *, asynchronous: bool = False) -> Any:
    """Create an SDK client from ``ANTHROPIC_API_KEY``, or fail with a clear error."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise ConfigError("ANTHROPIC_API_KEY is not set; the anthropic provider cannot start.")
    try:
        import anthropic
    except ImportError as exc:
        raise ConfigError(
            "The 'anthropic' package is not installed. "
            'Install it with: pip install "anthropic>=2.25"'
        ) from exc
    # The key is passed explicitly so the client never falls back to some
    # other ambient credential.
    factory = anthropic.AsyncAnthropic if asynchronous else anthropic.Anthropic
    return factory(api_key=api_key, timeout=timeout, max_retries=max_retries)


_ERROR_TYPE = re.compile(r"[a-z_]{1,40}")
#: Token counts the Messages API reports apart from ``input_tokens``; all of
#: them are input the call was charged for.
_CACHE_TOKEN_FIELDS = ("cache_creation_input_tokens", "cache_read_input_tokens")


def _plain(value: Any) -> Any:
    """Turn an SDK object into the JSON it was parsed from."""
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict(mode="json")
    if isinstance(value, Mapping):
        return dict(value)
    return value


def billed_input_tokens(usage: Any) -> int:
    """Input tokens to bill: fresh input plus what was written to or read from the prompt cache."""
    read = usage.get if isinstance(usage, Mapping) else lambda name: getattr(usage, name, 0)
    total = 0
    for name in ("input_tokens", *_CACHE_TOKEN_FIELDS):
        count = read(name)
        if isinstance(count, int) and not isinstance(count, bool):
            total += count
    return total


def _stream_error(exc: Any) -> ProviderError | None:
    """Translate an ``error`` event the upstream sent inside a ``200`` stream.

    The SDK raises it as a status error that carries the stream's own status,
    so the kind of failure has to be read from the event's ``error.type``.
    """
    if getattr(exc, "status_code", 500) >= 400:
        return None
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, Mapping) else None
    kind = error.get("type") if isinstance(error, Mapping) else None
    if not isinstance(kind, str) or not _ERROR_TYPE.fullmatch(kind):
        kind = "unknown"
    if kind == "overloaded_error":
        return ProviderError("The upstream provider is overloaded.", status_code=503)
    if kind == "rate_limit_error":
        return ProviderError("Upstream provider rate limit reached.", status_code=429)
    if kind == "timeout_error":
        return ProviderError("The upstream provider did not answer in time.", status_code=504)
    return ProviderError(f"Upstream provider reported an error in the stream ({kind}).")


def _retry_after(exc: Exception) -> float | None:
    """Read a ``Retry-After`` number of seconds from an SDK status error, if present."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        seconds = float(headers.get("retry-after", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _translate_error(exc: Exception) -> ProviderError:
    """Map an SDK exception to a :class:`ProviderError` that is safe to return.

    The status says whose problem it is: ``400``/``413`` for a request the
    upstream refused as invalid or too large, ``429`` when the upstream is rate
    limiting the gateway, ``504`` for a timeout, ``503`` when the upstream is
    unreachable or overloaded, and ``502`` for everything that is the
    gateway's own doing (credentials, unknown model) or an upstream fault.
    """
    try:
        import anthropic
    except ImportError:
        return ProviderError(f"Upstream call failed ({type(exc).__name__}).")

    # Most specific first: APITimeoutError is a kind of APIConnectionError.
    if isinstance(exc, anthropic.APITimeoutError):
        return ProviderError("The upstream provider did not answer in time.", status_code=504)
    if isinstance(exc, anthropic.APIConnectionError):
        return ProviderError("Could not reach the upstream provider.", status_code=503)
    if isinstance(exc, anthropic.RateLimitError):
        return ProviderError(
            "Upstream provider rate limit reached.",
            status_code=429,
            retry_after=_retry_after(exc),
        )
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return ProviderError("Upstream provider rejected the gateway's credentials.")
    if isinstance(exc, anthropic.NotFoundError):
        return ProviderError("Upstream provider does not know the requested model.")
    if isinstance(exc, anthropic.APIStatusError):
        in_stream = _stream_error(exc)
        if in_stream is not None:
            return in_stream
        status = exc.status_code
        if status == 413:
            return ProviderError(
                "Upstream provider rejected the request as too large.", status_code=413
            )
        if status in (400, 422):
            return ProviderError(
                "Upstream provider rejected the request as invalid.", status_code=400
            )
        if status in (408, 504):
            return ProviderError(
                "The upstream provider did not answer in time.", status_code=504
            )
        if status in (503, 529):
            return ProviderError(
                "The upstream provider is overloaded.",
                status_code=503,
                retry_after=_retry_after(exc),
            )
        return ProviderError(f"Upstream provider returned HTTP {status}.")
    return ProviderError(f"Upstream call failed ({type(exc).__name__}).")


class AnthropicProvider:
    """Thin adapter from the gateway's request shape to ``messages.create``.

    Args:
        model: Model ID to request. Defaults to ``claude-sonnet-5-6``.
        client: An object exposing ``messages.create`` (and ``beta.messages.create``
            when ``refusal_fallback`` is on). Tests pass a stub here; when omitted,
            a real SDK client is built from ``ANTHROPIC_API_KEY``.
        async_client: The same for streaming: ``messages.create(stream=True)`` is
            awaited and must return an async iterator of events with ``close()``.
            When both clients are omitted, both are built from ``ANTHROPIC_API_KEY``.
        effort: Value for ``output_config.effort``. An empty string omits the
            field, for models that do not accept it.
        refusal_fallback: When true, calls go through the beta Messages endpoint
            with server-side refusal fallbacks enabled.
        timeout: Seconds the SDK waits for one upstream attempt.
        max_retries: How many times the SDK retries a failed attempt. The
            worst-case wait is ``timeout * (max_retries + 1)`` plus back-off.
            Both are ignored when ``client`` is given.
    """

    name = "anthropic"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        client: Any | None = None,
        async_client: Any | None = None,
        effort: str = "medium",
        refusal_fallback: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.model = model
        self._effort = effort
        self._refusal_fallback = refusal_fallback
        if client is None and async_client is None:
            client = _build_client(timeout, max_retries)
            async_client = _build_client(timeout, max_retries, asynchronous=True)
        self._client = client
        self._async_client = async_client

    def build_params(self, request: ProviderRequest) -> dict[str, Any]:
        """Translate a gateway request into Messages API keyword arguments.

        A request that came in on ``POST /v1/messages`` is passed on as the
        caller wrote it; ``GATEWAY_EFFORT`` is not added to it.

        The caller's fields travel in ``extra_body``, which the SDK merges into
        the JSON body and nowhere else. None of them is ever handed to the SDK
        as a keyword argument: a field named ``extra_body``, ``extra_headers``,
        ``extra_query`` or ``timeout`` would otherwise be read as an option of
        the SDK call, and could replace the model and the token cap the gateway
        has just checked, or add headers to the upstream request.
        """
        if request.params is not None:
            refused = sorted(_REFUSED_FIELDS.intersection(request.params))
            if refused:
                raise ProviderError(
                    f"The gateway sets '{refused[0]}' itself; a request cannot.", status_code=400
                )
            passed_on = {
                key: value
                for key, value in request.params.items()
                if key not in _GATEWAY_FIELDS and key != "messages"
            }
            call: dict[str, Any] = {
                "model": request.model or self.model,
                "max_tokens": request.max_tokens,
                "messages": request.params.get("messages", []),
            }
            if passed_on:
                call["extra_body"] = passed_on
            return call
        system = "\n\n".join(m.content for m in request.messages if m.role == "system")
        messages = [
            {"role": m.role, "content": m.content}
            for m in request.messages
            if m.role != "system"
        ]
        if not messages:
            raise ProviderError(
                "At least one user or assistant message is required.", status_code=422
            )
        params: dict[str, Any] = {
            "model": request.model or self.model,
            "max_tokens": request.max_tokens,
            "messages": messages,
        }
        if system:
            params["system"] = system
        if self._effort:
            params["output_config"] = {"effort": self._effort}
        return params

    def complete(self, request: ProviderRequest) -> ProviderResult:
        """Call the Messages API once and normalise the response."""
        params = self.build_params(request)
        if self._client is None:
            raise ProviderError("The Anthropic provider has no client for plain requests.")
        try:
            if self._refusal_fallback:
                response = self._client.beta.messages.create(
                    **params, betas=[FALLBACK_BETA], fallbacks="default"
                )
            else:
                response = self._client.messages.create(**params)
        except ProviderError:
            raise
        except Exception as exc:  # translated to a safe, typed gateway error
            raise _translate_error(exc) from exc

        # Content is a list of typed blocks (thinking, text, ...); only text
        # blocks are part of the reply.
        text = "".join(
            block.text for block in response.content if getattr(block, "type", None) == "text"
        )
        usage = response.usage
        result = ProviderResult(
            content=text,
            model=getattr(response, "model", None) or request.model or self.model,
            finish_reason=response.stop_reason or "unknown",
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        )
        if request.params is None:
            return result
        # A Messages request gets its answer back in the Messages shape, so the
        # blocks and the usage object are kept as the upstream returned them.
        usage_object = _plain(usage)
        message = _plain(response)
        return ProviderResult(
            content=result.content,
            model=result.model,
            finish_reason=result.finish_reason,
            input_tokens=billed_input_tokens(usage),
            output_tokens=result.output_tokens,
            blocks=tuple(_plain(block) for block in response.content),
            stop_sequence=getattr(response, "stop_sequence", None),
            usage=usage_object if isinstance(usage_object, Mapping) else None,
            extra={name: value for name, value in message.items() if name not in MESSAGE_FIELDS}
            if isinstance(message, Mapping)
            else None,
        )

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """Call the Messages API with ``stream=True`` and pass its events on.

        Leaving the iterator early, which is what a cancelled request does,
        closes the upstream response.
        """
        params = self.build_params(request)
        if self._async_client is None:
            raise ProviderError("The Anthropic provider has no client for streaming.")
        try:
            if self._refusal_fallback:
                upstream = await self._async_client.beta.messages.create(
                    **params, betas=[FALLBACK_BETA], fallbacks="default", stream=True
                )
            else:
                upstream = await self._async_client.messages.create(**params, stream=True)
        except ProviderError:
            raise
        except Exception as exc:  # translated to a safe, typed gateway error
            raise _translate_error(exc) from exc
        try:
            async for event in upstream:
                plain = _plain(event)
                if isinstance(plain, dict) and isinstance(plain.get("type"), str):
                    yield plain
        except ProviderError:
            raise
        except Exception as exc:
            raise _translate_error(exc) from exc
        finally:
            close = getattr(upstream, "close", None)
            if close is not None:
                # Shielded: this also runs while the request is being cancelled.
                with anyio.CancelScope(shield=True):
                    await close()
