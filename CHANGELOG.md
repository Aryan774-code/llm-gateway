# Changelog

## Unreleased

### Added

- Per-key model allow-lists (`GATEWAY_KEY_MODELS`) and monthly token budgets
  (`GATEWAY_KEY_MONTHLY_TOKENS`). `GET /v1/usage` reports `budget` for keys that have one.
- `GET /metrics` in the Prometheus text format, protected by `GATEWAY_METRICS_TOKEN`.
- `GATEWAY_CACHE_SCOPE` (`client` or `shared`).

### Changed

- Cached answers are now kept separate per client by default. Set
  `GATEWAY_CACHE_SCOPE=shared` for the previous behaviour.

### Fixed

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
