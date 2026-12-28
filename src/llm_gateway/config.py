"""Gateway configuration, read from environment variables.

Every setting has a safe default so the service starts offline with the mock
provider. Client keys are the one thing that must be supplied: with no keys
configured, every ``/v1`` request is rejected.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

DEFAULT_MODEL = "claude-sonnet-5-6"


class ConfigError(ValueError):
    """Raised when an environment variable holds an unusable value."""


def parse_api_keys(raw: str) -> dict[str, str]:
    """Parse ``GATEWAY_API_KEYS`` into a ``{client_name: secret}`` mapping.

    The format is a comma-separated list of ``name:secret`` pairs. A bare
    ``secret`` with no name gets a name derived from its SHA-256 digest, so the
    secret itself never ends up in logs or in the usage database.
    """
    keys: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, secret = item.partition(":")
        if not sep:
            secret = name
            name = "key-" + hashlib.sha256(secret.encode()).hexdigest()[:8]
        name, secret = name.strip(), secret.strip()
        if not name or not secret:
            raise ConfigError("GATEWAY_API_KEYS entries must look like 'name:secret'")
        if name in keys:
            raise ConfigError(f"GATEWAY_API_KEYS has a duplicate client name: {name!r}")
        keys[name] = secret
    return keys


def _number(env: Mapping[str, str], name: str, default: float, *, minimum: float) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {raw!r}")
    return value


@dataclass(frozen=True)
class Settings:
    """Runtime settings for one gateway process."""

    api_keys: dict[str, str] = field(default_factory=dict, repr=False)
    provider: str = "mock"
    model: str = DEFAULT_MODEL
    effort: str = "medium"
    refusal_fallback: bool = False
    default_max_tokens: int = 1024
    rate_limit_capacity: float = 10.0
    rate_limit_refill_per_sec: float = 1.0
    cache_ttl_seconds: float = 60.0
    cache_max_entries: int = 1024
    db_path: str = "gateway_usage.db"
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Build settings from ``env`` (defaults to ``os.environ``)."""
        env = os.environ if env is None else env
        return cls(
            api_keys=parse_api_keys(env.get("GATEWAY_API_KEYS", "")),
            provider=env.get("GATEWAY_PROVIDER", "mock").strip().lower() or "mock",
            model=env.get("GATEWAY_MODEL", "").strip() or DEFAULT_MODEL,
            effort=env.get("GATEWAY_EFFORT", "medium").strip().lower(),
            refusal_fallback=env.get("GATEWAY_REFUSAL_FALLBACK", "").strip().lower()
            in {"1", "true", "yes", "on"},
            default_max_tokens=int(_number(env, "GATEWAY_MAX_TOKENS", 1024, minimum=1)),
            rate_limit_capacity=_number(env, "GATEWAY_RATE_LIMIT_CAPACITY", 10, minimum=1),
            rate_limit_refill_per_sec=_number(
                env, "GATEWAY_RATE_LIMIT_REFILL_PER_SEC", 1.0, minimum=0
            ),
            cache_ttl_seconds=_number(env, "GATEWAY_CACHE_TTL_SECONDS", 60, minimum=0),
            cache_max_entries=int(_number(env, "GATEWAY_CACHE_MAX_ENTRIES", 1024, minimum=1)),
            db_path=env.get("GATEWAY_DB_PATH", "").strip() or "gateway_usage.db",
            log_level=env.get("GATEWAY_LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )
