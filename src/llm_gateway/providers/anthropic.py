"""Optional provider backed by the Anthropic Messages API.

Requires the ``anthropic`` extra (``pip install "llm-gateway[anthropic]"``).
The SDK is imported lazily so the rest of the gateway works without it.
"""

from __future__ import annotations

import math
import os
from typing import Any

from ..config import ConfigError
from .base import ProviderError, ProviderRequest, ProviderResult

DEFAULT_MODEL = "claude-sonnet-5-6"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_RETRIES = 2
#: An upstream ``Retry-After`` larger than this is capped before it is passed on.
MAX_RETRY_AFTER_SECONDS = 3600.0


def _build_client(timeout: float, max_retries: int) -> Any:
    """Create an SDK client from ``ANTHROPIC_API_KEY``, or fail with a clear error."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise ConfigError("ANTHROPIC_API_KEY is not set; the anthropic provider cannot start.")
    try:
        import anthropic
    except ImportError as exc:
        raise ConfigError(
            "The 'anthropic' package is not installed. "
            'Install it with: pip install "llm-gateway[anthropic]"'
        ) from exc
    # The key is passed explicitly so the client never falls back to some
    # other ambient credential.
    return anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=max_retries)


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
        effort: str = "medium",
        refusal_fallback: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.model = model
        self._effort = effort
        self._refusal_fallback = refusal_fallback
        self._client = (
            client if client is not None else _build_client(timeout, max_retries)
        )

    def build_params(self, request: ProviderRequest) -> dict[str, Any]:
        """Translate a gateway request into Messages API keyword arguments."""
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
        return ProviderResult(
            content=text,
            model=getattr(response, "model", None) or request.model or self.model,
            finish_reason=response.stop_reason or "unknown",
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        )
