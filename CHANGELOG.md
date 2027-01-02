# Changelog

## 0.4.5 - 2027-01-02

### Fixed

- **A stream is no longer silent for minutes while the model thinks.** The Anthropic API
  sends `ping` events in such a pause, but the SDK the gateway uses does not hand them on.
  So a client or a proxy that gives up after 30 or 60 seconds without a byte cut the
  reply off. The gateway now sends a `ping` after 15 seconds of silence. Before the first
  event it still cannot send anything.
- **Fields such as `stop_details` and `container` were missing from answers.** An answer
  that was not streamed, and any answer from the cache, had only the fields the gateway
  knew. Now every field of the message is passed on, also ones that are new. `id` stays the
  gateway's own.
- **`GATEWAY_TRUSTED_PROXIES="::ffff:10.0.0.5"` had no effect.** The address was accepted
  but never matched, so all callers behind that proxy shared one allowance for wrong keys,
  and one of them could lock out the others.
- **A `413` on `/v1/messages` has its `request_id` in the body,** as the other errors do.
- **A number such as `1e999` in a request is a `400`.** With the Anthropic provider it was
  a `502`, as if the upstream had failed. `NaN` was a `400` already.
- **`usage` and `check` no longer fail on Windows when a client name has characters that
  the code page lacks** and the output goes to a file or a pipe. They stopped with a
  `UnicodeEncodeError`.

### Changes you may notice

- A stream can have `ping` events. The Anthropic SDKs skip them. A client of your own that
  reads the events has to ignore them, as the Messages API asks of every client.
- An answer with a `container` is no longer cached. The container belongs to one
  conversation and expires, so it is of no use in a copy of the answer.
- On Windows, output that goes to a file or a pipe is UTF-8. `PYTHONIOENCODING=cp1252`
  gives the old encoding back. `--json` is plain ASCII as before.

## 0.4.4 - 2027-01-02

### Fixed

- **A stream whose client hung up before the first event kept running.** The gateway
  noticed only when the first event came. Until then the upstream call stayed open, and so
  did the client's place among its 40 unfinished streams: after 40 such hang-ups the next
  stream of a client with a budget had to wait. The call is now cancelled at once, with
  and without a budget.
- **A large body could hide a `401`, `404` or other refusal behind a network error.** With
  `Connection: close`, 39 of 40 requests with a wrong key and a body of 20 MB ended in a
  reset connection. The rest of the body is now read and thrown away first, as for a
  `413`, for at most 32 MiB or 15 seconds.
- **A cached answer with a server tool call was replayed without its input.** The input of
  a `server_tool_use` block, such as a web search, was sent whole at the start of the
  block, so a client that collects `input_json_delta` events got an empty one. It is now
  sent as a delta, as for `tool_use`. The same goes for `mcp_tool_use`.

### Changes you may notice

- A client that hangs up before the first event is logged and counted with status `499`
  instead of `200`. It is billed what the upstream had reported, which is usually nothing.
- A connection whose request was refused before its body was read can stay open until the
  rest of the body has arrived, within the same limits. The answer itself is not delayed.

## 0.4.3 - 2027-01-01

### Changes you may notice

- **A client with a monthly budget may have 40 unfinished streams at a time.** Further
  ones wait until one ends, and the budget is checked after the wait. Clients without a
  budget, cache hits and whole answers are not affected.
- Identical requests that arrive together can now reach the provider at the same time,
  when the first answer is not one that is cached (a tool call, `max_tokens`) or fails.
  The number of calls is the same as before.
- A connection with a body that is too large stays open a little longer: for at most
  32 MiB or 15 seconds of the rest of that body.

### Fixed

- **A body over the limit often looked like a network error instead of a `413`.** The
  connection was closed while the client was still sending, which resets it. Of 20 tries
  each with the Anthropic SDK, 17 saw the `413` at 1.5 MB, 13 at 3 MB and none at 10 or
  25 MB; now all do. The rest of the body is read and thrown away, so memory use does not
  grow.
- **Streams could overshoot a budget without limit.** The reference named 40 requests in
  flight as the ceiling, which was true for whole answers only: 300 streams sent at once
  were all answered, for 61,500 tokens on a budget of 1,000. Now 40 are.
- **Identical requests waited for each other one by one** when their answer could not be
  cached. Ten tool calls of half a second took five seconds for the last one, and each
  held a worker thread, which slowed down other clients too. Now it takes one second.
- **A cached answer with citations was replayed without text events.** Its text was sent
  whole at the start of the block, so a client that shows `text_delta` events showed
  nothing. It is now sent as a text delta and one delta for each citation.

## 0.4.2 - 2026-12-31

### Security

- **A caller could get round a key's model allow-list and the `max_tokens` cap on
  `POST /v1/messages`** (Anthropic provider only). Body fields other than `model`,
  `max_tokens` and `stream` were handed to the SDK as keyword arguments, so a field
  named `extra_body` replaced the model and the cap after the gateway had checked them,
  and `extra_headers`, `extra_query` and `timeout` set headers, the query string and
  the timeout of the upstream request. The caller's fields now travel in the JSON body
  only. Anyone running 0.4.0 or 0.4.1 with `GATEWAY_PROVIDER=anthropic` and allow-lists or
  budgets should upgrade; the usage table shows the model that answered, so past use
  of a model outside a key's list is visible there.
- `fallbacks` in a request body is refused with a `400`. It names other models to
  answer the request, and only `GATEWAY_REFUSAL_FALLBACK` sets it.

### Fixed

- A body field the installed SDK has no argument for (`temperature`, `top_k`, or one
  added to the API later) answered `502`. It is now passed to the upstream, which
  decides, as the documentation said.

## 0.4.1 - 2026-12-31

### Fixed

- **A server stopped with `SIGTERM` now exits with code 0.** 0.4.0 shut down cleanly and
  then ended by the signal (`-15` from Python's `subprocess`, `143` in a shell), although
  the integration page listed `0` for a server that was asked to stop. A supervisor that
  judges a helper by its exit code saw a failure. The same applies to Ctrl+Break on
  Windows. Ctrl+C and `SIGINT` gave 0 before and still do.
- The integration page now says what each way of stopping does and which exit code it
  gives, including the ones that are not clean (`SIGKILL`; terminating the process on
  Windows, where there is no `SIGTERM` to send).

### Added

- **`llm-gateway --json` prints one ready line on stdout once the server is listening:**
  `{"schema_version": 1, "ready": true, "url": ..., "host": ..., "port": ..., "pid": ...}`.
  With `--port 0` this is how a caller learns the port the operating system picked, which
  until now was only in uvicorn's log on stderr. Without `--json` the output is unchanged.
  `--json` before `check` or `usage` means the same as after it.

## 0.4.0 - 2026-12-29

### Behaviour changes to check before upgrading

- **`/healthz`, `POST /v1/chat` and `GET /v1/usage` answers have one more field,
  `"schema_version": 1`.** A client that rejects unknown fields needs to allow it.
- **A spent monthly budget's `429` now carries `x-should-retry: false`** beside
  `Retry-After`. The Anthropic SDK sleeps for as long as `Retry-After` says before
  retrying, which for a spent budget is the rest of the month; the header tells it not to.
- **`GET /v1/usage?since=...+02:00` now works as typed.** An unescaped `+` in a URL
  arrives as a space, so 0.3.0 answered `422` to the form its own reference showed. A
  space before a trailing UTC offset is now read as the `+` it was.
- **`llm-gateway check` and `llm-gateway usage` are now commands.** Running
  `llm-gateway` with no command still starts the server.
- **The `dev` extra installs the `anthropic` SDK**, because the tests use it. A plain
  install still does not.
- Custom providers: `ProviderRequest` and `ProviderResult` have new optional fields
  (`params`; `blocks`, `stop_sequence`, `usage`). Code that builds them by keyword or
  reads the old fields is unaffected.

### Added

- **`POST /v1/messages`: the Anthropic Messages API.** The gateway key is taken from
  `x-api-key` or `Authorization: Bearer`, so an official Anthropic SDK pointed at the
  gateway with `ANTHROPIC_BASE_URL` (or `base_url=`) works unchanged. Rate limits, model
  rules, budgets, the cache and usage records apply as on `/v1/chat`. Errors use the
  Messages shape (`401`, `403`, `400`, `413`, `429` with `retry-after`, `5xx`). Body fields
  the gateway does not read (`tools`, `thinking`, `output_config` and so on) are passed to
  the Anthropic provider as written, and its content blocks and usage come back unchanged.
- **Streaming.** `"stream": true` on `/v1/messages` answers with server-sent events in the
  Messages API's order. A streamed reply is billed from its final usage event; a client
  that disconnects cancels the upstream call and is billed what had been reported; a
  failure mid-stream reaches the client as an `error` event; only complete streams are
  cached, and a cache hit is replayed as a well-formed stream. `/v1/chat` does not stream.
- **An async provider interface**, `AsyncProvider`, beside `Provider`: an async
  `stream(request)` that yields Messages stream events. The mock and Anthropic providers
  implement it. A provider without it still answers streaming requests, in one burst.
- `X-Gateway-Cache: bypass` request header on `/v1/messages`, to skip the cache once.
- `llm-gateway check [--json]`: validate the configuration without starting the server.
- `llm-gateway usage [--json] [--db PATH] [--client NAME] [--since WHEN]`: usage totals
  for every client, read from the database file. Exit code `1` when it cannot be read.
- `docs/integration.md`: the JSON shapes, exit codes and Python entry point that will not
  change inside 0.4.x, each with a captured example that the tests check against real
  output. `docs/claude-base-url.md`: using the gateway as a Claude base URL.
- A small Python surface: `from llm_gateway import create_app, Settings, MockProvider,
  read_usage`.
- `gateway_streams_total{outcome}` metric; `stream` and `outcome` on `chat.completed` log
  lines for streams.
- `scripts/loadtest.py`: a streaming phase reporting time to first event and total time,
  and `--stream-requests`, `--stream-delay-ms`, `--only`.
- A "Stability" section in the README.

### Fixed

- `since` with a `+HH:MM` offset typed straight into the URL (see above).

### Not verified

- Nothing has been run against the live Anthropic API. The SDK-facing endpoint is tested
  with the real `anthropic` SDK against the mock provider; the Anthropic provider,
  including streaming, against a stand-in server inside the test process.
- The four sibling tools named in `docs/claude-base-url.md` were not run against the gateway.

## 0.3.0 - 2026-12-29

### Behaviour changes to check before upgrading

- **`X-Forwarded-For` is ignored unless you list the proxy.** `llm-gateway` used to leave
  uvicorn's default in place, which believed the header on connections from `127.0.0.1`.
  That is now off. If a reverse proxy on the same machine relied on it, set
  `GATEWAY_TRUSTED_PROXIES=127.0.0.1` (and `::1` if it connects over IPv6).
- **The usage database is opened in write-ahead-logging mode.** Two more files,
  `<name>-wal` and `<name>-shm`, sit beside it while the gateway runs; back up all three
  together. A power cut or operating-system crash can lose the last few usage rows (a
  crash of the gateway cannot). Existing databases are converted when first opened and
  can still be read by 0.2.0.
- **More start-up problems are one line and exit code 2** instead of a traceback: a port
  outside 0 to 65535, a usage database that cannot be opened, the `anthropic` provider
  without its package, and any setting that is not valid UTF-8 or contains a NUL.
- The usage database file is now created when the command starts, before the server does.

### Added

- `GATEWAY_TRUSTED_PROXIES`: IP addresses or networks of reverse proxies whose
  `X-Forwarded-For` entry is believed by the failed-login limit, so callers behind a proxy
  are counted separately. Empty by default. Only the entry a trusted proxy appended is
  used; anything the caller wrote itself is not.
- `scripts/loadtest.py`: an in-process load test against the mock provider that reports
  requests per second, latency percentiles and the cache hit rate, and checks that the
  rate limit, a token budget and the failed-login limit hold under concurrency. One run's
  figures are in the README.
- Property-based tests (hypothesis) for settings parsing, the rate limiter, the cache key,
  request validation and the proxy rule, with a derandomised profile so runs are repeatable.
- `docs/tutorial.md`, `docs/reference.md`, `docs/troubleshooting.md`, `SECURITY.md` and
  `CONTRIBUTING.md`. The README is shorter and links to them. The `curl` examples in the
  README and tutorial are replayed by the tests.
- A release workflow: pushing a `v*` tag builds the wheel and sdist and attaches them to
  a GitHub Release. The README has an "Install a release" section.

### Changed

- Throughput with a file database roughly doubled on the development machine (about 345
  to between 630 and 700 requests a second in the load test), because a usage row no longer waits
  for a disk sync.
- The hint for a missing `anthropic` package no longer suggests installing `llm-gateway`
  by name from PyPI, where this project is not published.
- CI: failing tests are annotated on the run page, the coverage floor applies on Linux
  only, and `actions/checkout` and `actions/setup-python` are on their current major
  versions.

### Fixed

- Bad keys sent at the same time were each checked before any of them had been counted,
  so a burst could try more keys than `GATEWAY_AUTH_FAILURE_LIMIT` allows. Keys are now
  looked at one at a time.
- A `Content-Length` header of more than 4,300 digits was answered with `500` instead of
  `413`.
- `GATEWAY_METRICS_TOKEN` (and other settings) holding bytes that are not UTF-8 crashed
  start-up with an encoding traceback.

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
