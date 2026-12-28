"""Optional provider backed by the Anthropic Messages API.

Requires the ``anthropic`` extra (``pip install "llm-gateway[anthropic]"``).
The SDK is imported lazily so the rest of the gateway works without it.
"""

from __future__ import annotations

import os
from typing import Any

from .base import ProviderError, ProviderRequest, ProviderResult

DEFAULT_MODEL = "claude-sonnet-5-6"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _build_client() -> Any:
    """Create an SDK client from ``ANTHROPIC_API_KEY``, or fail with a clear error."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise ProviderError(
            "ANTHROPIC_API_KEY is not set; the anthropic provider cannot start.",
            status_code=500,
        )
    try:
        import anthropic
    except ImportError as exc:
        raise ProviderError(
            "The 'anthropic' package is not installed. "
            'Install it with: pip install "llm-gateway[anthropic]"',
            status_code=500,
        ) from exc
    # The key is passed explicitly so the client never falls back to some
    # other ambient credential.
    return anthropic.Anthropic(api_key=api_key)


def _translate_error(exc: Exception) -> ProviderError:
    """Map an SDK exception to a :class:`ProviderError` that is safe to return."""
    try:
        import anthropic
    except ImportError:
        return ProviderError(f"Upstream call failed ({type(exc).__name__}).")

    if isinstance(exc, anthropic.RateLimitError):
        return ProviderError("Upstream provider rate limit reached.", status_code=503)
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return ProviderError("Upstream provider rejected the gateway's credentials.")
    if isinstance(exc, anthropic.NotFoundError):
        return ProviderError("Upstream provider does not know the configured model.")
    if isinstance(exc, anthropic.BadRequestError):
        return ProviderError("Upstream provider rejected the request as invalid.")
    if isinstance(exc, anthropic.APIStatusError):
        return ProviderError(f"Upstream provider returned HTTP {exc.status_code}.")
    if isinstance(exc, anthropic.APIConnectionError):
        return ProviderError("Could not reach the upstream provider.", status_code=503)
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
    """

    name = "anthropic"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        client: Any | None = None,
        effort: str = "medium",
        refusal_fallback: bool = False,
    ) -> None:
        self.model = model
        self._effort = effort
        self._refusal_fallback = refusal_fallback
        self._client = client if client is not None else _build_client()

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
            "model": self.model,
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
            model=getattr(response, "model", None) or self.model,
            finish_reason=response.stop_reason or "unknown",
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        )
