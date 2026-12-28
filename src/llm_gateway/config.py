"""Gateway configuration, read from environment variables.

Every setting has a safe default so the service starts offline with the mock
provider. Client keys are the one thing that must be supplied: with no keys
configured, every ``/v1`` request is rejected.
"""

from __future__ import annotations

import hashlib
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

DEFAULT_MODEL = "claude-sonnet-5-6"
CACHE_SCOPES = ("client", "shared")


class ConfigError(ValueError):
    """Raised when an environment variable holds an unusable value."""


def parse_api_keys(raw: str) -> dict[str, str]:
    """Parse ``GATEWAY_API_KEYS`` into a ``{client_name: secret}`` mapping.

    The format is a comma-separated list of ``name:secret`` pairs. A bare
    ``secret`` with no name gets a name derived from its SHA-256 digest, so the
    secret itself never ends up in logs or in the usage database.
    """
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        # ``from None``: the original error carries the whole string, secrets included.
        raise ConfigError("GATEWAY_API_KEYS is not valid UTF-8") from None
    keys: dict[str, str] = {}
    owners: dict[str, str] = {}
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
        if secret in owners:
            raise ConfigError(
                f"GATEWAY_API_KEYS gives clients {owners[secret]!r} and {name!r} the same secret"
            )
        keys[name] = secret
        owners[secret] = name
    return keys


def _client_values(raw: str, variable: str) -> dict[str, str]:
    """Parse a comma-separated list of ``client:value`` pairs."""
    values: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name, _, value = (part.strip() for part in item.partition(":"))
        if not name or not value:
            raise ConfigError(f"{variable} entries must look like 'client:value'")
        if name in values:
            raise ConfigError(f"{variable} has a duplicate client name: {name!r}")
        values[name] = value
    return values


def parse_key_models(raw: str) -> dict[str, frozenset[str]]:
    """Parse ``GATEWAY_KEY_MODELS``: ``client:model-a|model-b`` pairs."""
    allowed: dict[str, frozenset[str]] = {}
    for name, value in _client_values(raw, "GATEWAY_KEY_MODELS").items():
        models = frozenset(m.strip() for m in value.split("|") if m.strip())
        if not models:
            raise ConfigError(f"GATEWAY_KEY_MODELS lists no models for client {name!r}")
        allowed[name] = models
    return allowed


def parse_key_budgets(raw: str) -> dict[str, int]:
    """Parse ``GATEWAY_KEY_MONTHLY_TOKENS``: ``client:tokens`` pairs."""
    budgets: dict[str, int] = {}
    for name, value in _client_values(raw, "GATEWAY_KEY_MONTHLY_TOKENS").items():
        try:
            tokens = int(value)
        except ValueError as exc:
            raise ConfigError(
                f"GATEWAY_KEY_MONTHLY_TOKENS for client {name!r} must be a whole number,"
                f" got {value!r}"
            ) from exc
        if tokens < 1:
            raise ConfigError(f"GATEWAY_KEY_MONTHLY_TOKENS for client {name!r} must be >= 1")
        budgets[name] = tokens
    return budgets


def _number(env: Mapping[str, str], name: str, default: float, *, minimum: float) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number, got {raw!r}")
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {raw!r}")
    return value


def _whole_number(env: Mapping[str, str], name: str, default: int, *, minimum: int) -> int:
    value = _number(env, name, default, minimum=minimum)
    if value != int(value):
        raise ConfigError(f"{name} must be a whole number, got {env.get(name)!r}")
    return int(value)


@dataclass(frozen=True)
class Settings:
    """Runtime settings for one gateway process.

    ``key_models`` and ``key_monthly_tokens`` restrict individual clients; a
    client absent from them is unrestricted. Both may only name clients that
    exist in ``api_keys``, so a typo cannot silently leave a key unrestricted.
    """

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
    cache_scope: str = "client"
    key_models: Mapping[str, frozenset[str]] = field(default_factory=dict)
    key_monthly_tokens: Mapping[str, int] = field(default_factory=dict)
    metrics_token: str = field(default="", repr=False)
    db_path: str = "gateway_usage.db"
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if self.cache_scope not in CACHE_SCOPES:
            raise ConfigError(
                f"GATEWAY_CACHE_SCOPE must be 'client' or 'shared', got {self.cache_scope!r}"
            )
        for variable, clients in (
            ("GATEWAY_KEY_MODELS", self.key_models),
            ("GATEWAY_KEY_MONTHLY_TOKENS", self.key_monthly_tokens),
        ):
            unknown = sorted(set(clients) - set(self.api_keys))
            if unknown:
                raise ConfigError(
                    f"{variable} names clients missing from GATEWAY_API_KEYS: "
                    + ", ".join(map(repr, unknown))
                )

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
            default_max_tokens=_whole_number(env, "GATEWAY_MAX_TOKENS", 1024, minimum=1),
            rate_limit_capacity=_number(env, "GATEWAY_RATE_LIMIT_CAPACITY", 10, minimum=1),
            rate_limit_refill_per_sec=_number(
                env, "GATEWAY_RATE_LIMIT_REFILL_PER_SEC", 1.0, minimum=0
            ),
            cache_ttl_seconds=_number(env, "GATEWAY_CACHE_TTL_SECONDS", 60, minimum=0),
            cache_max_entries=_whole_number(env, "GATEWAY_CACHE_MAX_ENTRIES", 1024, minimum=1),
            cache_scope=env.get("GATEWAY_CACHE_SCOPE", "").strip().lower() or "client",
            key_models=parse_key_models(env.get("GATEWAY_KEY_MODELS", "")),
            key_monthly_tokens=parse_key_budgets(env.get("GATEWAY_KEY_MONTHLY_TOKENS", "")),
            metrics_token=env.get("GATEWAY_METRICS_TOKEN", "").strip(),
            db_path=env.get("GATEWAY_DB_PATH", "").strip() or "gateway_usage.db",
            log_level=env.get("GATEWAY_LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )
