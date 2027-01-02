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
from ipaddress import IPv4Network, IPv6Network, ip_network

DEFAULT_MODEL = "claude-sonnet-5-6"
CACHE_SCOPES = ("client", "shared")
PROVIDERS = ("mock", "anthropic")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
#: Values the Anthropic API accepts for ``output_config.effort``; ``""`` omits the field.
EFFORT_LEVELS = ("", "low", "medium", "high", "xhigh", "max")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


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


def parse_models(raw: str) -> frozenset[str]:
    """Parse ``GATEWAY_MODELS``: model names separated by commas or ``|``."""
    return frozenset(m.strip() for m in raw.replace("|", ",").split(",") if m.strip())


def parse_prices(raw: str) -> dict[str, tuple[float, float]]:
    """Parse ``GATEWAY_PRICES``: ``model:input|output`` pairs, per million tokens.

    The model name is everything before the last colon, so names that contain
    a colon themselves still work.
    """
    prices: dict[str, tuple[float, float]] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        model, sep, value = (part.strip() for part in item.rpartition(":"))
        parts = [part.strip() for part in value.split("|")]
        if not sep or not model or len(parts) != 2:
            raise ConfigError("GATEWAY_PRICES entries must look like 'model:input|output'")
        if model in prices:
            raise ConfigError(f"GATEWAY_PRICES has a duplicate model: {model!r}")
        try:
            pair = (float(parts[0]), float(parts[1]))
        except ValueError as exc:
            raise ConfigError(
                f"GATEWAY_PRICES for model {model!r} must be two numbers, got {value!r}"
            ) from exc
        if not all(math.isfinite(price) and price >= 0 for price in pair):
            raise ConfigError(
                f"GATEWAY_PRICES for model {model!r} must be finite and not negative"
            )
        prices[model] = pair
    return prices


def _as_ipv4(network: IPv4Network | IPv6Network) -> IPv4Network | IPv6Network:
    """Write ``::ffff:10.0.0.0/120`` as ``10.0.0.0/24``, which is how addresses are compared."""
    if isinstance(network, IPv6Network) and network.prefixlen >= 96:
        mapped = network.network_address.ipv4_mapped
        if mapped is not None:
            return IPv4Network((mapped, network.prefixlen - 96))
    return network


def parse_trusted_proxies(raw: str) -> tuple[IPv4Network | IPv6Network, ...]:
    """Parse ``GATEWAY_TRUSTED_PROXIES``: comma-separated addresses or CIDR networks.

    Host names are not accepted: the list is compared with connection addresses
    on every request and must not depend on a DNS answer.
    """
    networks: list[IPv4Network | IPv6Network] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(_as_ipv4(ip_network(item)))
        except ValueError:
            raise ConfigError(
                "GATEWAY_TRUSTED_PROXIES entries must be IP addresses or networks such as"
                f" 10.0.0.5 or 10.0.0.0/24, got {item[:64]!r}"
            ) from None
    return tuple(networks)


#: Every variable ``Settings.from_env`` reads.
VARIABLES = (
    "ANTHROPIC_API_KEY",
    "GATEWAY_API_KEYS",
    "GATEWAY_AUTH_FAILURE_LIMIT",
    "GATEWAY_AUTH_FAILURE_WINDOW_SECONDS",
    "GATEWAY_CACHE_MAX_ENTRIES",
    "GATEWAY_CACHE_SCOPE",
    "GATEWAY_CACHE_TTL_SECONDS",
    "GATEWAY_DB_PATH",
    "GATEWAY_DOCS",
    "GATEWAY_EFFORT",
    "GATEWAY_KEY_MODELS",
    "GATEWAY_KEY_MONTHLY_TOKENS",
    "GATEWAY_LOG_LEVEL",
    "GATEWAY_MAX_BODY_BYTES",
    "GATEWAY_MAX_TOKENS",
    "GATEWAY_METRICS_TOKEN",
    "GATEWAY_MODEL",
    "GATEWAY_MODELS",
    "GATEWAY_PRICES",
    "GATEWAY_PROVIDER",
    "GATEWAY_RATE_LIMIT_CAPACITY",
    "GATEWAY_RATE_LIMIT_REFILL_PER_SEC",
    "GATEWAY_REFUSAL_FALLBACK",
    "GATEWAY_TRUSTED_PROXIES",
    "GATEWAY_UPSTREAM_MAX_RETRIES",
    "GATEWAY_UPSTREAM_TIMEOUT_SECONDS",
    "GATEWAY_USAGE_RETENTION_DAYS",
)


def _require_text(env: Mapping[str, str]) -> None:
    """Refuse values that are not usable text, without repeating them.

    A byte in the environment that is not UTF-8 reaches Python as a lone
    surrogate, which cannot be hashed, logged as JSON or sent anywhere. A NUL
    cannot be part of a file name. Either used to surface later as a traceback.
    """
    for name in VARIABLES:
        value = env.get(name)
        if value is None:
            continue
        if "\x00" in value:
            raise ConfigError(f"{name} contains a NUL character")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            # ``from None``: the original error carries the whole value, which may be a secret.
            raise ConfigError(f"{name} is not valid UTF-8") from None


def _flag(env: Mapping[str, str], name: str) -> bool:
    raw = env.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name} must be one of 1/true/yes/on or 0/false/no/off, got {raw!r}")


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
    docs_enabled: bool = False
    max_body_bytes: int = 1_048_576
    upstream_timeout_seconds: float = 120.0
    upstream_max_retries: int = 2
    auth_failure_limit: int = 10
    auth_failure_window_seconds: float = 60.0
    models: frozenset[str] = frozenset()
    prices: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    usage_retention_days: int | None = None
    trusted_proxies: tuple[IPv4Network | IPv6Network, ...] = ()

    def __post_init__(self) -> None:
        if self.log_level not in LOG_LEVELS:
            raise ConfigError(
                f"GATEWAY_LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}, got {self.log_level!r}"
            )
        if self.effort not in EFFORT_LEVELS:
            raise ConfigError(
                "GATEWAY_EFFORT must be empty or one of "
                + ", ".join(level for level in EFFORT_LEVELS if level)
                + f", got {self.effort!r}"
            )
        if not isinstance(self.refusal_fallback, bool):
            raise ConfigError("GATEWAY_REFUSAL_FALLBACK must be true or false")
        if (
            self.usage_retention_days is not None
            and self.usage_retention_days < 31
            and self.key_monthly_tokens
        ):
            raise ConfigError(
                "GATEWAY_USAGE_RETENTION_DAYS must be at least 31 while"
                " GATEWAY_KEY_MONTHLY_TOKENS is set: monthly budgets are counted from"
                " the stored usage rows"
            )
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
        _require_text(env)
        provider = env.get("GATEWAY_PROVIDER", "mock").strip().lower() or "mock"
        if provider not in PROVIDERS:
            raise ConfigError(
                f"Unknown GATEWAY_PROVIDER {provider!r}; expected 'mock' or 'anthropic'."
            )
        if provider == "anthropic" and not env.get("ANTHROPIC_API_KEY", "").strip():
            raise ConfigError("ANTHROPIC_API_KEY must be set when GATEWAY_PROVIDER=anthropic")
        retention = env.get("GATEWAY_USAGE_RETENTION_DAYS", "").strip()
        return cls(
            api_keys=parse_api_keys(env.get("GATEWAY_API_KEYS", "")),
            provider=provider,
            model=env.get("GATEWAY_MODEL", "").strip() or DEFAULT_MODEL,
            effort=env.get("GATEWAY_EFFORT", "medium").strip().lower(),
            refusal_fallback=_flag(env, "GATEWAY_REFUSAL_FALLBACK"),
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
            docs_enabled=_flag(env, "GATEWAY_DOCS"),
            max_body_bytes=_whole_number(env, "GATEWAY_MAX_BODY_BYTES", 1_048_576, minimum=1),
            upstream_timeout_seconds=_number(
                env, "GATEWAY_UPSTREAM_TIMEOUT_SECONDS", 120.0, minimum=0.001
            ),
            upstream_max_retries=_whole_number(
                env, "GATEWAY_UPSTREAM_MAX_RETRIES", 2, minimum=0
            ),
            auth_failure_limit=_whole_number(env, "GATEWAY_AUTH_FAILURE_LIMIT", 10, minimum=0),
            auth_failure_window_seconds=_number(
                env, "GATEWAY_AUTH_FAILURE_WINDOW_SECONDS", 60.0, minimum=1
            ),
            models=parse_models(env.get("GATEWAY_MODELS", "")),
            prices=parse_prices(env.get("GATEWAY_PRICES", "")),
            usage_retention_days=(
                _whole_number(env, "GATEWAY_USAGE_RETENTION_DAYS", 0, minimum=1)
                if retention
                else None
            ),
            trusted_proxies=parse_trusted_proxies(env.get("GATEWAY_TRUSTED_PROXIES", "")),
        )
