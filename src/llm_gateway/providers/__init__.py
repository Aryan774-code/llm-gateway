"""Provider backends and the factory that picks one from settings."""

from __future__ import annotations

from ..config import ConfigError, Settings
from .base import Provider, ProviderError, ProviderMessage, ProviderRequest, ProviderResult
from .mock import MockProvider

__all__ = [
    "MockProvider",
    "Provider",
    "ProviderError",
    "ProviderMessage",
    "ProviderRequest",
    "ProviderResult",
    "build_provider",
]


def build_provider(settings: Settings) -> Provider:
    """Return the provider named by ``settings.provider``."""
    if settings.provider == "mock":
        return MockProvider()
    if settings.provider == "anthropic":
        from .anthropic import AnthropicProvider

        return AnthropicProvider(
            model=settings.model,
            effort=settings.effort,
            refusal_fallback=settings.refusal_fallback,
            timeout=settings.upstream_timeout_seconds,
            max_retries=settings.upstream_max_retries,
        )
    raise ConfigError(
        f"Unknown GATEWAY_PROVIDER {settings.provider!r}; expected 'mock' or 'anthropic'."
    )
