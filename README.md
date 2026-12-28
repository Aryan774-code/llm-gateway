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
client ──HTTP──> request-id middleware ──> auth ──> rate limiter ──> cache ──> Provider
                 (X-Request-ID, JSON        (constant-   (token        (SHA-256     ├─ MockProvider
                  access log)                time)        bucket)       key, TTL)   └─ AnthropicProvider
                                                                           │
                                                                     usage store (SQLite)
```

| Module | Responsibility |
|---|---|
| `app.py` | Application factory and the four endpoints |
| `config.py` | `Settings`, read from `GATEWAY_*` environment variables |
| `auth.py` | Extracts the key and checks it with `hmac.compare_digest` against SHA-256 digests of every configured key |
| `ratelimit.py` | One token bucket per client; injectable clock |
| `cache.py` | `request_hash` (canonical JSON, SHA-256) and an in-memory TTL cache with a size bound |
| `usage.py` | Append-only SQLite log of requests; totals per client and model |
| `metrics.py` | Thread-safe counters and a histogram, rendered in the Prometheus text format |
| `middleware.py` | Request ID (generated, or echoed if the caller's is well-formed), request metrics and one access-log line per request |
| `logging_setup.py` | JSON-lines log formatter that stamps every record with the request ID |
| `providers/base.py` | The `Provider` protocol and the request/result dataclasses |
| `providers/mock.py` | Deterministic offline provider (default) |
| `providers/anthropic.py` | Thin adapter over the `anthropic` SDK's Messages API (optional extra) |

A request to `/v1/chat` goes through these steps:

1. The middleware assigns a request ID and starts a timer.
2. The key from `Authorization: Bearer <key>` (or `X-API-Key`) is matched to a client name. No match: `401`.
3. The client's token bucket is charged one token. Empty bucket: `429` with `Retry-After`.
4. If the key has a model allow-list and the configured model is not on it: `403`.
5. The request is hashed together with the client name, provider and model. A live cache entry is returned as-is (`X-Cache: HIT`).
6. If the key has a monthly token budget and it is used up: `429` with `Retry-After`.
7. The provider is called. Complete answers are cached; truncated or refused ones are not.
8. A usage row is written. Cache hits are recorded with zero tokens because nothing was spent upstream.

Adding a provider means writing a class with `name`, `model` and
`complete(request) -> ProviderResult`, and registering it in `providers/__init__.py`.

## Install

Requires Python 3.11 or newer. The test suite has been run on Python 3.11
and 3.14.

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
| `GATEWAY_MODEL` | `claude-sonnet-5-6` | Model requested by the Anthropic provider |
| `GATEWAY_EFFORT` | `medium` | `output_config.effort` for the Anthropic provider; set to an empty string to omit it |
| `GATEWAY_REFUSAL_FALLBACK` | off | `1` sends Anthropic calls through the beta endpoint with server-side refusal fallbacks |
| `GATEWAY_MAX_TOKENS` | `1024` | `max_tokens` when the request does not set it |
| `GATEWAY_RATE_LIMIT_CAPACITY` | `10` | Bucket size (burst) per key |
| `GATEWAY_RATE_LIMIT_REFILL_PER_SEC` | `1` | Tokens added per second per key |
| `GATEWAY_CACHE_TTL_SECONDS` | `60` | Cache entry lifetime; `0` disables caching |
| `GATEWAY_CACHE_MAX_ENTRIES` | `1024` | Cache size bound (oldest entry evicted) |
| `GATEWAY_CACHE_SCOPE` | `client` | `client` keeps cached answers separate per client; `shared` lets clients reuse each other's |
| `GATEWAY_DB_PATH` | `gateway_usage.db` | SQLite file for usage records |
| `GATEWAY_LOG_LEVEL` | `INFO` | Log level |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `127.0.0.1` / `8000` | Bind address (also `--host` / `--port`) |
| `ANTHROPIC_API_KEY` | *(none)* | Required only when `GATEWAY_PROVIDER=anthropic` |

Numbers must be finite, and counts must be whole. A malformed value stops the
gateway at start-up.

### Per-key limits

`GATEWAY_KEY_MODELS` and `GATEWAY_KEY_MONTHLY_TOKENS` refer to clients by the names in
`GATEWAY_API_KEYS`. A key that is not listed is unrestricted. Naming an unknown client is
a start-up error, so a typo cannot leave a key unrestricted by accident. (A key configured
without a name is called `key-` plus a hash prefix; `GET /v1/usage` shows it.)

**Allow-lists.** Callers do not choose a model, so the list is checked against the model
the gateway is configured with, by exact name. Its use is to share one key configuration
between deployments, or to stop some keys working when the gateway is moved to a more
expensive model. It covers cached answers too. It does not check which model the upstream
reports having used, which can differ when `GATEWAY_REFUSAL_FALLBACK` is on.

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
The `date` and `server` response headers are omitted for brevity.

Health check:

```
$ curl -s -i http://127.0.0.1:8765/healthz
HTTP/1.1 200 OK
content-type: application/json
x-request-id: 104117fa88a54a1eb6f13c3ce37881cd

{"status":"ok","provider":"mock","version":"0.1.0"}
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
  "cache": true
}
```

`role` is `system`, `user` or `assistant`. `max_tokens` and `cache` are optional.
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

**This path has not been exercised against the live API.** It is covered only by
unit tests that inject a stub client and check the request the adapter builds.

### Docker

```bash
docker build -t llm-gateway .
docker run --rm -p 8000:8000 -e GATEWAY_API_KEYS="demo:demo-secret-123" -v gateway-data:/data llm-gateway
```

The image has not been built or run as part of development (Docker was not
available on the development machine), so treat the `Dockerfile` as untested. It
installs the gateway without the `anthropic` extra, so it runs only the mock provider
unless you change its `pip install` line to `".[anthropic]"`.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest
```

Result on Python 3.14.9, Linux (the same tests also pass on Python 3.11.18):

```
89 passed in 0.99s
```

The suite is fully offline. It covers the HTTP API through FastAPI's `TestClient`
(auth, allow-lists, budgets, caching, TTL expiry, rate limiting with a fake clock,
usage totals, metrics, request IDs, error handling, log contents) and unit tests for each component. The
Anthropic adapter is tested with a stub client; no test makes a network call.

A GitHub Actions workflow (`.github/workflows/tests.yml`) runs the same command on
push and pull request for Python 3.11 and 3.13.

## Limitations

- **Single process only.** Rate-limit buckets and the cache live in memory. Running
  several workers or replicas gives each its own limits, cache and metrics. A shared store
  (for example Redis) would be needed for that.
- **No streaming.** Responses are returned whole.
- **Synchronous provider calls.** Endpoints run in FastAPI's thread pool, so
  concurrency is bounded by the pool size.
- **Token budgets are soft.** They can be overshot, as described under
  [Per-key limits](#per-key-limits).
- **One cache size limit for all clients.** Cached answers are separate per client, but a
  busy client can still evict the entries of others.
- **One model per gateway.** Callers cannot pick a model, so an allow-list either admits a
  key to the configured model or shuts it out.
- **No limit on request body size** before the body is read and validated. Set one in the
  reverse proxy.
- **Metrics reset on restart** and were not checked with a real Prometheus server.
- **Cache hits still spend a rate-limit token**, and `/v1/usage` is not rate limited.
- **Keys are static.** They come from an environment variable; there is no rotation,
  expiry or admin API. Secrets are compared in constant time but are
  held in memory in plain form by the settings object.
- **Usage records count tokens, not money.** There is no price table.
- **The mock provider counts words, not real tokens.**
- **The Anthropic provider and the Docker image are untested against the real thing**, as noted above.
- **No TLS.** Run it behind a reverse proxy.

## Roadmap

- Streaming responses (server-sent events)
- Shared rate-limit and cache backends for multi-replica deployments
- Async provider interface
- A second real provider, to prove the abstraction holds

## License

MIT. See [LICENSE](LICENSE).
