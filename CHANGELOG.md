# Changelog

## 0.2.0 - 2026-12-29

### Behaviour changes to check before upgrading

- **`/docs`, `/redoc` and `/openapi.json` now return `404`.** They were open to anyone
  without a key. Set `GATEWAY_DOCS=1` to serve them again.
- **Request bodies over 1 MiB are refused with `413`.** There was no limit before. Change
  it with `GATEWAY_MAX_BODY_BYTES`.
- **Repeated bad keys are rate limited.** After 10 bad or missing keys in a minute a source
  address gets `429` until its allowance refills, valid keys included. Behind a reverse
  proxy all callers share the proxy's address; see "Failed logins" in the README, or set
  `GATEWAY_AUTH_FAILURE_LIMIT=0`.
- **A request without a valid key now gets `401` even when its body is invalid.** It used
  to get `422`, because the body was parsed first.
- **`422` responses no longer include the rejected input.** Each error has `type`, `loc`
  and `msg` only; the `input`, `ctx` and `url` fields are gone. An invalid `since` on
  `/v1/usage` and an invalid body are the two cases.
- **Settings that used to be accepted now stop start-up:** an unknown `GATEWAY_LOG_LEVEL`
  (it silently became `INFO`), an unknown `GATEWAY_EFFORT` (it was sent upstream as-is), a
  `GATEWAY_REFUSAL_FALLBACK` that is not a yes/no word (it silently meant "off"), and
  `GATEWAY_PROVIDER=anthropic` without `ANTHROPIC_API_KEY`.
- **Upstream errors map to different statuses** with the Anthropic provider: a rate limit
  is `429` (was `503`), an invalid request `400` (was `502`), a timeout `504` (was `503`).
- **The Anthropic provider now gives up on an upstream attempt after 120 seconds.** The
  SDK's own default, used until now, is 10 minutes. Change it with
  `GATEWAY_UPSTREAM_TIMEOUT_SECONDS`.
- **A failed usage write now fails the request with `500`** and caches nothing.
- `POST /v1/chat` no longer requires `Content-Type: application/json`; the body is parsed
  as JSON whatever the header says.

### Added

- Per-request model: an optional `model` field on `POST /v1/chat`, checked against the
  operator's `GATEWAY_MODELS` list and the key's allow-list; `403` otherwise.
- Cost estimates: `GATEWAY_PRICES=model:input|output` (per million tokens) adds
  `estimated_cost` to `GET /v1/usage`, with `unpriced_models` for models without a price.
- `GET /v1/usage?since=<ISO 8601 date or time>` limits the totals to a window.
- `GATEWAY_USAGE_RETENTION_DAYS` deletes old usage rows at start-up and hourly.
- `GATEWAY_MAX_BODY_BYTES`, enforced before the body is read into memory.
- `GATEWAY_AUTH_FAILURE_LIMIT` and `GATEWAY_AUTH_FAILURE_WINDOW_SECONDS`, and the
  `gateway_auth_failures_total` metric.
- `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` and `GATEWAY_UPSTREAM_MAX_RETRIES` for the Anthropic
  provider. An upstream `Retry-After` is passed on with a `429`.
- `GATEWAY_DOCS`.
- `llm-gateway --version` and `python -m llm_gateway --version`. A configuration error is
  now one line on stderr and exit code 2, not a traceback.
- A `py.typed` marker, so type checkers use the package's annotations.
- CI: Python 3.11 to 3.14 on Linux and 3.13 on Windows, a coverage floor, `ruff`, `mypy`,
  a package build with `twine check`, the Anthropic error mapping tested against the real
  SDK's exception classes (no network), and a Docker build that curls `/healthz`.
- Per-key model allow-lists (`GATEWAY_KEY_MODELS`) and monthly token budgets
  (`GATEWAY_KEY_MONTHLY_TOKENS`). `GET /v1/usage` reports `budget` for keys that have one.
- `GET /metrics` in the Prometheus text format, protected by `GATEWAY_METRICS_TOKEN`.
- `GATEWAY_CACHE_SCOPE` (`client` or `shared`).

### Changed

- The Docker base image is pinned to an exact release and digest, and the health check
  has a 15-second start period.
- The version is defined once, in `llm_gateway/__init__.py`; `pyproject.toml` reads it.
- Packaging metadata: SPDX `license = "MIT"` with `license-files`, project URLs and
  classifiers for Python 3.11 to 3.14.
- Cached answers are now kept separate per client by default. Set
  `GATEWAY_CACHE_SCOPE=shared` for the previous behaviour.

### Fixed

- A usage write that failed after the provider had answered left the answer in the cache,
  where it was then served for free with no usage row. Usage is now recorded before an
  answer is cached.
- Identical requests arriving at the same time each called the provider (8 requests, 8
  calls). They now share one call; the others are served from the cache.
- An application object could not be started twice: the usage database was opened when
  the app was built and closed at the first shutdown, so every later request failed.
- A validation error could echo megabytes of the caller's prompt back in the `422` body.
- Request bodies containing a lone surrogate (`"\ud800"`), `NaN` or an overflowing number
  returned `500`; they now return `422`.
- `nan` and `inf` were accepted for numeric settings. A `nan` refill rate silently turned
  rate limiting off, and a `nan` capacity made every request fail with `500`. Fractional
  values for whole-number settings were silently truncated. All are now start-up errors.
- Two clients configured with the same secret were accepted, and all usage was attributed
  to the last one. This is now a start-up error.
- Keys with non-ASCII characters were rejected when the client sent them as UTF-8.
- Keys that are not valid UTF-8 crashed start-up with an encoding traceback; the error is
  now a configuration error that does not include the secret.
- An empty `GATEWAY_HOST` bound every network interface instead of `127.0.0.1`. An empty or
  invalid `GATEWAY_PORT` crashed the command, even for `--help`.
- Concurrent requests could refill the same interval of a rate-limit bucket twice.
- `resolve_request_id` accepted an ID with a trailing newline.
- The Docker health check ignored `GATEWAY_PORT`.

## 0.1.0

Initial version: `POST /v1/chat`, `GET /v1/usage` and `GET /healthz`; API-key
authentication, per-key token-bucket rate limiting, an in-memory response cache, SQLite
usage accounting, JSON logs with request IDs, a mock provider and an Anthropic adapter.
