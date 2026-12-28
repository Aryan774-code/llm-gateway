# llm-gateway

A small FastAPI service that puts one internal HTTP API in front of LLM providers.
Applications call `POST /v1/chat` with a gateway key; the gateway handles
authentication, per-key rate limits, model allow-lists and token budgets, response
caching, usage accounting and metrics, then
forwards the request to whichever provider the operator has configured.

It ships with a deterministic mock provider, so it runs and is fully testable
offline with no accounts or API keys.

## Why

When several services call an LLM API directly, each one ends up holding the
provider key, re-implementing rate limits and guessing at who spent what. A
gateway moves those concerns to one place:

- the provider key lives in one process instead of in every service;
- each team or service gets its own gateway key, limits, budget and usage record;
- repeated identical requests are answered from a cache;
- switching provider or model is a configuration change, not a code change in every caller.

This project is a compact, readable implementation of that idea. It is a learning
and portfolio project, not a hardened product; see [Limitations](#limitations).

## Architecture

```
client ──HTTP──> request-id middleware ──> body limit ──> auth ──> rate limiter ──> cache ──> Provider
                 (X-Request-ID, JSON        (413)          (constant-   (token        (SHA-256     ├─ MockProvider
                  access log)                               time)        bucket)       key, TTL)   └─ AnthropicProvider
                                                                                          │
                                                                                    usage store (SQLite)
```

| Module | Responsibility |
|---|---|
| `app.py` | Application factory and the endpoints |
| `config.py` | `Settings`, read from `GATEWAY_*` environment variables |
| `auth.py` | Extracts the key and checks it with `hmac.compare_digest` against SHA-256 digests of every configured key |
| `ratelimit.py` | Token buckets: one per client for requests, one per source address for failed logins; injectable clock |
| `cache.py` | `request_hash` (canonical JSON, SHA-256), an in-memory TTL cache with a size bound, and per-key locks so identical concurrent requests share one provider call |
| `usage.py` | SQLite log of requests; totals per client and model, optionally from a start time; optional retention |
| `metrics.py` | Thread-safe counters and a histogram, rendered in the Prometheus text format |
| `middleware.py` | Request ID (generated, or echoed if the caller's is well-formed), request metrics, one access-log line per request, and the request body size limit |
| `logging_setup.py` | JSON-lines log formatter that stamps every record with the request ID |
| `providers/base.py` | The `Provider` protocol and the request/result dataclasses |
| `providers/mock.py` | Deterministic offline provider (default) |
| `providers/anthropic.py` | Thin adapter over the `anthropic` SDK's Messages API (optional extra) |

A request to `/v1/chat` goes through these steps:

1. The middleware assigns a request ID and starts a timer.
2. A body larger than `GATEWAY_MAX_BODY_BYTES` is refused with `413`. A declared
   `Content-Length` over the limit is refused before any of the body is read.
3. The key from `Authorization: Bearer <key>` (or `X-API-Key`) is matched to a client name. No match: `401`,
   whatever the body contains. A source address that has sent too many bad keys gets `429`
   (see [Failed logins](#failed-logins)).
4. The body is parsed and validated. Problems: `422`, naming the field but not repeating the input.
5. The client's token bucket is charged one token. Empty bucket: `429` with `Retry-After`.
6. The model is worked out: the one named in the request, or the configured one. A model the
   operator does not offer, or one that is not on the key's allow-list: `403`.
7. The request is hashed together with the client name, provider and model. A live cache entry is returned as-is (`X-Cache: HIT`).
   Identical requests that arrive together wait for the first one, so the provider is called once.
8. If the key has a monthly token budget and it is used up: `429` with `Retry-After`.
9. The provider is called.
10. A usage row is written. If that fails the request fails with `500` and nothing is cached,
    so an answer that was not recorded can never be replayed for free. Cache hits are recorded
    with zero tokens because nothing was spent upstream.
11. Complete answers are cached; truncated or refused ones are not.

Adding a provider means writing a class with `name`, `model` and
`complete(request) -> ProviderResult`, and registering it in `providers/__init__.py`.

## Install

Requires Python 3.11 or newer. CI runs the tests on Python 3.11, 3.12, 3.13 and 3.14
on Linux, and on 3.13 on Windows.

```bash
git clone https://github.com/Aryan774-code/llm-gateway.git
cd llm-gateway
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

For the Anthropic provider, also install the optional extra:

```bash
pip install -e ".[anthropic]"
```

## Configuration

All configuration is by environment variable. `.env.example` lists the common ones;
the gateway does not read `.env` files itself.

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_API_KEYS` | *(none)* | Comma-separated `name:secret` pairs; each secret must be unique. With none set, every `/v1` request gets `401`. |
| `GATEWAY_KEY_MODELS` | *(none)* | Model allow-lists, e.g. `team-a:model-1\|model-2,team-b:model-1`. See [Per-key limits](#per-key-limits). |
| `GATEWAY_KEY_MONTHLY_TOKENS` | *(none)* | Monthly token budgets, e.g. `team-a:1000000,team-b:250000` |
| `GATEWAY_METRICS_TOKEN` | *(none)* | Bearer token for `GET /metrics`. While unset, `/metrics` answers `401`. |
| `GATEWAY_PROVIDER` | `mock` | `mock` or `anthropic` |
| `GATEWAY_MODEL` | `claude-sonnet-5-6` | Model the Anthropic provider uses when a request does not name one |
| `GATEWAY_MODELS` | *(none)* | Other models a request may ask for, e.g. `claude-opus-5-6,claude-haiku-5-5`. See [Choosing a model](#choosing-a-model). |
| `GATEWAY_PRICES` | *(none)* | Prices per million tokens as `model:input\|output`, e.g. `claude-sonnet-5-6:2\|10`. Adds `estimated_cost` to `/v1/usage`. See [Cost estimates](#cost-estimates). |
| `GATEWAY_EFFORT` | `medium` | `output_config.effort` for the Anthropic provider: `low`, `medium`, `high`, `xhigh` or `max`; set to an empty string to omit it |
| `GATEWAY_REFUSAL_FALLBACK` | off | `1`/`true`/`yes`/`on` sends Anthropic calls through the beta endpoint with server-side refusal fallbacks |
| `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` | `120` | How long the Anthropic provider waits for one upstream attempt |
| `GATEWAY_UPSTREAM_MAX_RETRIES` | `2` | How many times the Anthropic SDK retries a failed attempt. The worst-case wait is roughly timeout × (retries + 1). |
| `GATEWAY_MAX_TOKENS` | `1024` | `max_tokens` when the request does not set it |
| `GATEWAY_RATE_LIMIT_CAPACITY` | `10` | Bucket size (burst) per key |
| `GATEWAY_RATE_LIMIT_REFILL_PER_SEC` | `1` | Tokens added per second per key |
| `GATEWAY_CACHE_TTL_SECONDS` | `60` | Cache entry lifetime; `0` disables caching |
| `GATEWAY_CACHE_MAX_ENTRIES` | `1024` | Cache size bound (oldest entry evicted) |
| `GATEWAY_CACHE_SCOPE` | `client` | `client` keeps cached answers separate per client; `shared` lets clients reuse each other's |
| `GATEWAY_DB_PATH` | `gateway_usage.db` | SQLite file for usage records |
| `GATEWAY_USAGE_RETENTION_DAYS` | *(keep forever)* | Delete usage rows older than this many days. Must be at least 31 when any key has a monthly budget. |
| `GATEWAY_MAX_BODY_BYTES` | `1048576` | Largest request body accepted; bigger ones get `413` |
| `GATEWAY_AUTH_FAILURE_LIMIT` | `10` | Bad keys one source address may send per window before it gets `429`; `0` turns the limit off |
| `GATEWAY_AUTH_FAILURE_WINDOW_SECONDS` | `60` | Length of that window |
| `GATEWAY_DOCS` | off | `1` serves `/docs`, `/redoc` and `/openapi.json`. They need no key, so they are off by default. |
| `GATEWAY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `127.0.0.1` / `8000` | Bind address (also `--host` / `--port`) |
| `ANTHROPIC_API_KEY` | *(none)* | Required only when `GATEWAY_PROVIDER=anthropic` |

Numbers must be finite, and counts must be whole. A malformed or unknown value stops the
gateway at start-up with a one-line error and exit code 2. That includes an unknown log
level, effort or provider, a yes/no setting that is neither, and a missing
`ANTHROPIC_API_KEY` when the provider is `anthropic`.

### Per-key limits

`GATEWAY_KEY_MODELS` and `GATEWAY_KEY_MONTHLY_TOKENS` refer to clients by the names in
`GATEWAY_API_KEYS`. A key that is not listed is unrestricted. Naming an unknown client is
a start-up error, so a typo cannot leave a key unrestricted by accident. (A key configured
without a name is called `key-` plus a hash prefix; `GET /v1/usage` shows it.)

**Allow-lists.** The list is checked, by exact name, against the model a request will
use: the one it names, or the configured one when it names none. It covers cached answers
too. It does not check which model the upstream reports having used, which can differ when
`GATEWAY_REFUSAL_FALLBACK` is on.

**Budgets.**

- A budget covers input plus output tokens per UTC calendar month and resets at 00:00 UTC
  on the first.
- Cache hits do not count, because they cost nothing upstream, and they are still served
  after the budget is used up. They still spend a rate-limit token.
- **A budget can be overshot.** The cost of a call is known only once it returns, so a
  request is allowed whenever recorded usage is below the budget. One request can go over
  by its own size, and requests running at the same time do not see each other's cost, so
  each of them can add to the overshoot. Treat it as a brake, not a hard spending cap.
- Usage comes from the SQLite file, so it survives restarts, includes earlier usage from
  the current month, and follows the client name: renaming a client starts it from zero.

### Choosing a model

A request may carry `"model": "..."`. Without it the gateway uses `GATEWAY_MODEL` (the mock
provider's model is `mock-1`). A named model is accepted when both of these hold:

1. it is the configured model or is listed in `GATEWAY_MODELS`, the operator's list;
2. the calling key has no allow-list, or the model is on it.

Otherwise the answer is `403` and the provider is not called. With `GATEWAY_MODELS` unset,
callers can only name the configured model, which is how the gateway behaved before this
field existed. The response's `model` field and the usage records carry the model that was
used. The gateway does not check that a listed model exists upstream; a wrong name shows up
as `502` on the first request that uses it.

### Cost estimates

`GATEWAY_PRICES` holds a price per million input tokens and per million output tokens for
each model, for example:

```bash
export GATEWAY_PRICES="claude-sonnet-5-6:2|10,claude-haiku-5-5:0.1|0.5"
```

With it set, `GET /v1/usage` adds `estimated_cost` to the total and to each priced model.
Models that were used but have no price are listed in `unpriced_models` and add nothing to
the total. The figure is an estimate, not a bill:

- prices are whatever you typed, in whatever currency you meant; the gateway knows no prices
  of its own and does not update them;
- every stored token is priced at today's `GATEWAY_PRICES`, including usage from before a
  price change;
- it uses the plain input and output counts, so prompt-cache discounts, batch discounts,
  long-prompt surcharges and the like are not reflected;
- gateway cache hits cost nothing, as they did upstream.

### Failed logins

Each source address may send `GATEWAY_AUTH_FAILURE_LIMIT` bad or missing keys per
`GATEWAY_AUTH_FAILURE_WINDOW_SECONDS` (10 per minute by default). After that it gets `429`
with `Retry-After` until its allowance refills, and during that time its keys are not
looked at, so a correct guess does not get through either. Requests with a valid key never
use up the allowance. `/metrics` is covered by the same limit.

The source is the address of the connection. **Behind a reverse proxy every caller appears
to come from the proxy**, so one misbehaving client can lock all of them out for a while.
In that setup either make the proxy pass the real address (uvicorn trusts
`X-Forwarded-For` only from the addresses in its `--forwarded-allow-ips` setting, which
defaults to `127.0.0.1`), rate limit in the proxy, or set `GATEWAY_AUTH_FAILURE_LIMIT=0`.
The gateway remembers at most 10,000 sources and forgets the least recently seen first.

### Cache scope

By default a client only ever receives cached answers to its own requests. With one cache
for everyone, `X-Cache: HIT` would tell a client that somebody else had sent exactly the
same prompt. `GATEWAY_CACHE_SCOPE=shared` accepts that in exchange for more hits, which is
reasonable when every key belongs to the same trust domain.

## Usage

Start the gateway with the mock provider:

```bash
export GATEWAY_API_KEYS="demo:demo-secret-123"   # PowerShell: $env:GATEWAY_API_KEYS = "demo:demo-secret-123"
llm-gateway --port 8765
```

The output below was captured from a real run on 127.0.0.1 with
`GATEWAY_RATE_LIMIT_CAPACITY=3` and `GATEWAY_RATE_LIMIT_REFILL_PER_SEC=0.1`.
The `date`, `server` and `content-length` response headers are omitted for brevity.
`llm-gateway --version` (or `python -m llm_gateway --version`) prints the version and exits.

Health check:

```
$ curl -s -i http://127.0.0.1:8765/healthz
HTTP/1.1 200 OK
content-type: application/json
x-request-id: 104117fa88a54a1eb6f13c3ce37881cd

{"status":"ok","provider":"mock","version":"0.2.0"}
```

A request without a key:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Content-Type: application/json" \
    -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer
x-request-id: ea8f2d30dd884ff4bfdd77e145278195

{"detail":"Missing or invalid API key"}
```

The same request with a key:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat \
    -H "Authorization: Bearer demo-secret-123" -H "Content-Type: application/json" \
    -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
x-ratelimit-remaining: 2
x-cache: MISS
x-request-id: 4ebc820c26a94ed28db441e05172930c

{"id":"4ebc820c26a94ed28db441e05172930c","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":false}
```

Sent again, it is served from the cache:

```
HTTP/1.1 200 OK
x-ratelimit-remaining: 1
x-cache: HIT
x-request-id: 2283b67923d54f86a7e92e70f22d3bf0

{"id":"2283b67923d54f86a7e92e70f22d3bf0","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":true}
```

The fourth request in quick succession finds the bucket empty:

```
HTTP/1.1 429 Too Many Requests
retry-after: 9
x-request-id: b099f27bdc094e81b248c12e082a8a74

{"detail":"Rate limit exceeded"}
```

Usage for the calling key (three successful requests, two of them cache hits):

```
$ curl -s http://127.0.0.1:8765/v1/usage -H "Authorization: Bearer demo-secret-123"
{"client":"demo","requests":3,"cache_hits":2,"input_tokens":5,"output_tokens":8,"by_model":[{"provider":"mock","model":"mock-1","requests":3,"cache_hits":2,"input_tokens":5,"output_tokens":8}]}
```

In a separate run with `GATEWAY_KEY_MONTHLY_TOKENS="demo:10"`, the same first request (13 tokens) is allowed
and overshoots the budget. The next one that would reach the provider is refused:

```
HTTP/1.1 429 Too Many Requests
retry-after: 280385
x-request-id: 90d1c651e6f540ee8a9429e8e2d99f80

{"detail":"Monthly token budget exceeded"}
```

`/v1/usage` then includes the budget, here after one more request served from the cache:

```
{"client":"demo","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8,"by_model":[{"provider":"mock","model":"mock-1","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8}],"budget":{"monthly_tokens":10,"used_tokens":13,"resets_at":"2027-01-01T00:00:00+00:00"}}
```

A key whose allow-list does not include the configured model:

```
HTTP/1.1 403 Forbidden
x-request-id: 952e233f5caf41c49130cb94f755fbc1

{"detail":"API key is not allowed to use model 'mock-1'"}
```

The rest of this section was captured from a run with `GATEWAY_MODELS=mock-2`,
`GATEWAY_PRICES="mock-1:2|10"`, `GATEWAY_MAX_BODY_BYTES=2000` and
`GATEWAY_AUTH_FAILURE_LIMIT=3`.

Asking for a model the operator offers, and for one it does not:

```
$ curl -s -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" \
    -d '{"messages":[{"role":"user","content":"What is a token bucket?"}],"model":"mock-2"}'
{"id":"ef99fdaf3439426c988036c92b3fdd3a","provider":"mock","model":"mock-2","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":false}

$ curl -s -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" \
    -d '{"messages":[{"role":"user","content":"hi"}],"model":"gpt-9"}'
{"detail":"Model 'gpt-9' is not offered by this gateway"}
```

Usage since a date, with a cost estimate (after one request on each model; only `mock-1` has a price):

```
$ curl -s "http://127.0.0.1:8765/v1/usage?since=2026-12-01" -H "Authorization: Bearer demo-secret-123"
{"client":"demo","requests":2,"cache_hits":0,"input_tokens":10,"output_tokens":16,"by_model":[{"provider":"mock","model":"mock-1","requests":1,"cache_hits":0,"input_tokens":5,"output_tokens":8,"estimated_cost":0.00009},{"provider":"mock","model":"mock-2","requests":1,"cache_hits":0,"input_tokens":5,"output_tokens":8}],"since":"2026-12-01T00:00:00+00:00","estimated_cost":0.00009,"unpriced_models":["mock-2"]}
```

`since` takes an ISO 8601 date or time (`2026-12-01`, `2026-12-01T09:30:00Z`,
`2026-12-01T09:30:00+02:00`); without an offset it is read as UTC, and the start is
inclusive. Anything else is a `422`. The `budget` block is always for the current month,
whatever `since` says.

An invalid body names the field but does not repeat what was sent:

```
{"detail":[{"type":"literal_error","loc":["body","messages",0,"role"],"msg":"Input should be 'system', 'user' or 'assistant'"}]}
```

A 5,000-byte body against the 2,000-byte limit:

```
HTTP/1.1 413 Request Entity Too Large
connection: close
x-request-id: b209e2577fa84e189de52eff5b9989e8

{"detail":"Request body is larger than 2000 bytes"}
```

The fourth bad key from one address:

```
HTTP/1.1 429 Too Many Requests
retry-after: 20
x-request-id: 60a7d40f93614f2ab115cabae8f19218

{"detail":"Too many failed authentication attempts"}
```

Server log lines for the first authenticated request (one JSON object per line):

```
{"ts": "2026-12-28T05:59:28.270+00:00", "level": "INFO", "logger": "llm_gateway", "event": "chat.completed", "request_id": "4ebc820c26a94ed28db441e05172930c", "client": "demo", "provider": "mock", "model": "mock-1", "cached": false, "finish_reason": "end_turn", "input_tokens": 5, "output_tokens": 8}
{"ts": "2026-12-28T05:59:28.280+00:00", "level": "INFO", "logger": "llm_gateway", "event": "request.completed", "request_id": "4ebc820c26a94ed28db441e05172930c", "method": "POST", "path": "/v1/chat", "status": 200, "duration_ms": 31.41, "client": "demo"}
```

### Request schema

```json
{
  "messages": [
    {"role": "system", "content": "Be brief."},
    {"role": "user", "content": "Hello"}
  ],
  "max_tokens": 512,
  "model": "claude-haiku-5-5",
  "cache": true
}
```

`role` is `system`, `user` or `assistant`. `max_tokens`, `model` and `cache` are optional;
see [Choosing a model](#choosing-a-model).
Unknown fields are rejected with `422`. There are no sampling parameters such as
`temperature`: the default Anthropic model does not accept them, and the gateway
does not try to paper over provider differences it cannot honour.

### Metrics

`GET /metrics` returns the Prometheus text format:

| Metric | Labels |
|---|---|
| `gateway_http_requests_total` | `route`, `status` |
| `gateway_http_request_duration_seconds` (histogram) | `route` |
| `gateway_cache_requests_total` | `result` (`hit` or `miss`; requests with `"cache": false` are not counted) |
| `gateway_rate_limited_total` | none; budget refusals are not included |
| `gateway_auth_failures_total` | `result` (`invalid_key`, or `locked_out` for a source over the failed-login limit) |
| `gateway_tokens_total` | `provider`, `model`, `type` (`input` or `output`) |

The figures cover all clients together, so gateway keys do not open this endpoint. It has
its own token, `GATEWAY_METRICS_TOKEN`, and stays closed until one is set. In Prometheus,
set it as `authorization: {credentials: ...}` in the scrape config.

`route` is the route template, or `unmatched` for unknown URLs, so callers cannot create
new series. No label contains a client name or key. Part of a real scrape:

```
$ curl -s http://127.0.0.1:8765/metrics -H "Authorization: Bearer scrape-secret"
gateway_http_requests_total{route="/v1/chat",status="200"} 3
gateway_http_requests_total{route="/v1/chat",status="403"} 1
gateway_http_requests_total{route="/v1/chat",status="429"} 2
gateway_http_request_duration_seconds_bucket{route="/v1/chat",le="0.005"} 4
gateway_http_request_duration_seconds_bucket{route="/v1/chat",le="0.01"} 6
gateway_cache_requests_total{result="hit"} 1
gateway_cache_requests_total{result="miss"} 4
gateway_tokens_total{provider="mock",model="mock-1",type="input"} 6
gateway_tokens_total{provider="mock",model="mock-1",type="output"} 12
```

### Anthropic provider

```bash
pip install -e ".[anthropic]"
export GATEWAY_PROVIDER=anthropic
export ANTHROPIC_API_KEY=...        # your own key; never commit it
llm-gateway
```

The adapter calls `client.messages.create(...)` from the official SDK, passes the
key to the client explicitly, and refuses to start if `ANTHROPIC_API_KEY` is
missing. `system` messages are joined into the top-level `system` parameter. A
`stop_reason` of `refusal` is returned to the caller as `finish_reason: "refusal"`.
Token usage from each response is logged and stored.

Calls are not streamed, so a long answer has to arrive within
`GATEWAY_UPSTREAM_TIMEOUT_SECONDS`. Raise it if you allow large `max_tokens`.

Upstream failures are reported with a status that says whose problem it is. The message
never includes the upstream's response body.

| Upstream | Gateway answers |
|---|---|
| Timeout | `504` |
| Could not connect | `503` |
| `429` rate limit | `429`, with the upstream's `Retry-After` when it sent one (capped at one hour) |
| `400` or `422` invalid request | `400` |
| `413` too large | `413` |
| `503` or `529` overloaded | `503` |
| `401`, `403`, `404` (the gateway's own key or model name) | `502` |
| Anything else | `502` |

An upstream `429` is about the gateway's shared provider account, not about the caller's
own gateway limits, although both arrive as `429`.

**This path has not been exercised against the live API.** It is covered by unit tests
that inject a stub client and check the request the adapter builds, and by a CI job that
installs the real SDK and checks the error mapping against its exception classes without
making a network call.

### Docker

```bash
docker build -t llm-gateway .
docker run --rm -p 8000:8000 -e GATEWAY_API_KEYS="demo:demo-secret-123" -v gateway-data:/data llm-gateway
```

The base image is pinned to an exact Python release and digest. The container runs as an
unprivileged user, keeps the usage database in the `/data` volume, and has a health check
that follows `GATEWAY_PORT` (so `-e GATEWAY_PORT=9000 -p 9000:9000` works) and allows 15
seconds for start-up.

The `docker` job in `.github/workflows/tests.yml` builds the image, starts it on two
ports, curls `/healthz`, sends a chat request and waits for Docker to report both
containers healthy. **The image was not built on the development machine** (Docker is
not installed there), so that job is the only evidence that it works: check that its
latest run is green before relying on the image.

The image installs the gateway without the `anthropic` extra, so it runs only the mock
provider unless you change its `pip install` line to `".[anthropic]"`.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest --cov=llm_gateway     # tests with coverage
ruff check .                           # lint
mypy src                               # types
python -m build && twine check dist/*  # packaging
```

The suite is fully offline. It covers the HTTP API through FastAPI's `TestClient`
(auth, failed-login limits, allow-lists, per-request models, budgets, caching, concurrent
identical requests, TTL expiry, rate limiting with a fake clock, body size limits, usage
totals and cost estimates, metrics, request IDs, error handling, log contents) and unit
tests for each component. The Anthropic adapter is tested with a stub client; no test makes
a network call.

`tests/test_anthropic_sdk_errors.py` needs the optional SDK and is skipped without it:

```bash
pip install -e ".[dev,anthropic]"
python -m pytest tests/test_anthropic_sdk_errors.py
```

The GitHub Actions workflow (`.github/workflows/tests.yml`) runs on pushes to `main` and
on pull requests: the tests with a coverage floor on Python 3.11 to 3.14 (Linux) and 3.13
(Windows), `ruff`, `mypy`, a package build, the SDK error-mapping tests and the Docker
build.

## Limitations

- **Single process only.** Rate-limit buckets and the cache live in memory. Running
  several workers or replicas gives each its own limits, cache and metrics. A shared store
  (for example Redis) would be needed for that.
- **No streaming.** Responses are returned whole.
- **Synchronous provider calls.** Endpoints run in FastAPI's thread pool, so
  concurrency is bounded by the pool size. Identical cacheable requests that arrive together
  each hold a thread while they wait for the first one's answer. If that first call fails
  or its answer cannot be cached, the waiting requests call the provider one after another.
- **Token budgets are soft.** They can be overshot, as described under
  [Per-key limits](#per-key-limits).
- **One cache size limit for all clients.** Cached answers are separate per client, but a
  busy client can still evict the entries of others.
- **Failed-login limiting is per connection address**, so behind a reverse proxy it sees
  only the proxy. See [Failed logins](#failed-logins).
- **The body limit counts bytes on the wire.** It is checked before the key, so anyone can
  make the gateway read up to `GATEWAY_MAX_BODY_BYTES` of a body sent without a
  `Content-Length`.
- **Metrics reset on restart** and were not checked with a real Prometheus server.
- **Cache hits still spend a rate-limit token**, and `/v1/usage` is not rate limited.
- **Keys are static.** They come from an environment variable; there is no rotation,
  expiry or admin API. Secrets are compared in constant time but are
  held in memory in plain form by the settings object.
- **Cost figures are estimates** from prices you configure, applied to plain token counts.
  They are not a bill; see [Cost estimates](#cost-estimates).
- **A failed usage write fails the request** after the provider has already been paid for
  the call. That is deliberate: the alternative is handing out answers nobody is charged for.
- **The mock provider counts words, not real tokens.**
- **The Anthropic provider has not been run against the live API**, and the Docker image is
  built only in CI, as noted above.
- **No TLS.** Run it behind a reverse proxy.

## Roadmap

- Streaming responses (server-sent events)
- Shared rate-limit and cache backends for multi-replica deployments
- Async provider interface
- A second real provider, to prove the abstraction holds

## License

MIT. See [LICENSE](LICENSE).
