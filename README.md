# llm-gateway

A small FastAPI service that puts one internal HTTP API in front of LLM providers.
Applications call `POST /v1/chat`, or the Anthropic-compatible `POST /v1/messages`
(streaming included), with a gateway key; the gateway handles authentication, per-key
rate limits, model allow-lists and token budgets, response caching, usage accounting and
metrics, then forwards the request to whichever provider the operator has configured.

It ships with a deterministic mock provider, so it runs and is testable offline.

**Documentation:**
[Tutorial](docs/tutorial.md) ·
[Reference](docs/reference.md) ·
[Integration](docs/integration.md) ·
[Claude base URL](docs/claude-base-url.md) ·
[Troubleshooting](docs/troubleshooting.md) ·
[Security](SECURITY.md) ·
[Contributing](CONTRIBUTING.md) ·
[Changelog](CHANGELOG.md)

## Why

When several services call an LLM API directly, each one ends up holding the
provider key, re-implementing rate limits and guessing at who spent what. A
gateway moves those concerns to one place:

- the provider key lives in one process instead of in every service;
- each team or service gets its own gateway key, limits, budget and usage record;
- repeated identical requests are answered from a cache;
- switching provider or model is a configuration change, not a code change in every caller.

This is a compact learning and portfolio project, not a hardened product; see
[Limitations](#limitations).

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
| `messages_api.py` | The Anthropic Messages wire format: request checks, error bodies, stream events |
| `config.py` | `Settings`, read from `GATEWAY_*` environment variables |
| `auth.py` | Extracts the key and checks it in constant time against SHA-256 digests of every configured key |
| `proxy.py` | Works out the caller's address behind trusted reverse proxies |
| `ratelimit.py` | Token buckets: one per client for requests, one per source address for failed logins |
| `cache.py` | The cache key (canonical JSON, SHA-256), an in-memory TTL cache, and the wait that lets identical concurrent requests share one provider call |
| `usage.py` | SQLite log of requests; totals per client and model; optional retention |
| `metrics.py` | Thread-safe counters and a histogram in the Prometheus text format |
| `middleware.py` | Request ID, request metrics, one access-log line per request, and the body size limit |
| `logging_setup.py` | JSON-lines log formatter that stamps every record with the request ID |
| `providers/` | The `Provider` and `AsyncProvider` protocols, the offline mock provider, and a thin adapter over the `anthropic` SDK (optional extra) |

The steps a request goes through, and the status each can answer with, are listed in the
[reference](docs/reference.md#post-v1chat). Adding a provider means writing a class with
`name`, `model` and `complete(request) -> ProviderResult`, optionally an async
`stream(request)` that yields Messages stream events, and registering it in
`providers/__init__.py`.

## Install

Requires Python 3.11 or newer. CI runs the tests on Python 3.11, 3.12, 3.13 and 3.14
on Linux, and on 3.13 on Windows.

**Do not `pip install llm-gateway` by name.** This project is not published on PyPI, so
anything of that name there is not this project. Install from a clone or from a release file.

### From a clone

```bash
git clone https://github.com/Aryan774-code/llm-gateway.git
cd llm-gateway
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

### Install a release

Download the wheel (`llm_gateway-<version>-py3-none-any.whl`) from the
[Releases page](https://github.com/Aryan774-code/llm-gateway/releases) and install the
file itself:

```bash
pip install ./llm_gateway-0.4.5-py3-none-any.whl   # inside a virtual environment
```

A release contains the gateway only; tests, `scripts/loadtest.py` and docs are in the repository.

## Quick start

Start the gateway with the mock provider:

```bash
export GATEWAY_API_KEYS="demo:demo-secret-123"
llm-gateway --port 8765
```

In PowerShell: `$env:GATEWAY_API_KEYS = "demo:demo-secret-123"`. The output below was
captured from a real run; the `date`, `server` and `content-length` headers are left out.

```
$ curl -s http://127.0.0.1:8765/healthz
{"status":"ok","provider":"mock","version":"0.4.5","schema_version":1}
```

A chat request:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
content-type: application/json
x-ratelimit-remaining: 9
x-cache: MISS
x-request-id: 8f3838ff297f4cc78b1cd747e58858f7

{"id":"8f3838ff297f4cc78b1cd747e58858f7","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":false,"schema_version":1}
```

Sent again, it is served from the cache:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
content-type: application/json
x-ratelimit-remaining: 8
x-cache: HIT
x-request-id: 4d4b1193d4a44321ad8ecc52b9cc63aa

{"id":"4d4b1193d4a44321ad8ecc52b9cc63aa","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":true,"schema_version":1}
```

Usage for the calling key (the cache hit cost no tokens):

```
$ curl -s http://127.0.0.1:8765/v1/usage -H "Authorization: Bearer demo-secret-123"
{"client":"demo","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8,"by_model":[{"provider":"mock","model":"mock-1","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8}],"schema_version":1}
```

The [tutorial](docs/tutorial.md) goes on from here: models, rate limits, cost estimates,
metrics and lock-outs, all with the mock provider.

### As a Claude base URL

`POST /v1/messages` speaks the Anthropic Messages API, streaming included, so a program
built on an official Anthropic SDK can use the gateway by setting
`ANTHROPIC_BASE_URL="http://127.0.0.1:8765"` and `ANTHROPIC_API_KEY` to a gateway key.
Limits, budgets, the cache and usage apply as on `/v1/chat`.
[Use it as your Claude base URL](docs/claude-base-url.md) has the rules for streaming,
billing and what is passed on. `llm-gateway check --json` and `llm-gateway usage --json`
print machine-readable output; the [integration page](docs/integration.md) has their
shapes and the exit codes.

## Configuration

All configuration is by environment variable. The most used ones are below; the
[reference](docs/reference.md#settings) has every setting and the rules behind them.

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_API_KEYS` | *(none)* | Comma-separated `name:secret` pairs. With none set, every `/v1` request gets `401`. |
| `GATEWAY_PROVIDER` | `mock` | `mock` or `anthropic` |
| `GATEWAY_MODEL` / `GATEWAY_MODELS` | `claude-sonnet-5-6` / *(none)* | The default model, and other models a request may ask for |
| `GATEWAY_KEY_MODELS` | *(none)* | Per-key model allow-lists |
| `GATEWAY_KEY_MONTHLY_TOKENS` | *(none)* | Per-key monthly token budgets (a brake, not a hard cap) |
| `GATEWAY_RATE_LIMIT_CAPACITY` / `_REFILL_PER_SEC` | `10` / `1` | Token bucket per key |
| `GATEWAY_CACHE_TTL_SECONDS` | `60` | Cache entry lifetime; `0` disables caching |
| `GATEWAY_PRICES` | *(none)* | Prices per million tokens; adds `estimated_cost` to `/v1/usage` |
| `GATEWAY_METRICS_TOKEN` | *(none)* | Bearer token for `GET /metrics`; closed while unset |
| `GATEWAY_AUTH_FAILURE_LIMIT` | `10` | Bad keys per minute from one address before it gets `429` |
| `GATEWAY_TRUSTED_PROXIES` | *(none)* | Reverse proxies whose `X-Forwarded-For` entry is believed |
| `GATEWAY_DB_PATH` | `gateway_usage.db` | SQLite file for usage records |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `127.0.0.1` / `8000` | Bind address (also `--host` / `--port`) |

A malformed or unknown value stops the gateway at start-up with a one-line error and exit
code 2.

### Behind a reverse proxy

The failed-login limit counts bad keys per source address, and behind a proxy every caller
arrives from the proxy's address. Set `GATEWAY_TRUSTED_PROXIES="10.0.0.5"` (addresses or
networks) to count callers separately: `X-Forwarded-For` is believed only on connections
from a listed address. [Details and caveats](docs/reference.md#failed-logins-and-reverse-proxies).

### Anthropic provider

```bash
pip install -e ".[anthropic]"
export GATEWAY_PROVIDER=anthropic
export ANTHROPIC_API_KEY=...        # your own key; never commit it
llm-gateway
```

The adapter calls `client.messages.create(...)` from the official SDK and passes the key
to the client explicitly. For `/v1/chat`, `system` messages are joined into the top-level
`system` parameter; a `/v1/messages` body is passed on as the caller wrote it, and with
`"stream": true` the upstream's events are relayed as they arrive. A non-streamed answer
has to arrive within `GATEWAY_UPSTREAM_TIMEOUT_SECONDS`. Upstream failures are mapped to
statuses that say whose problem it is; see the
[reference](docs/reference.md#upstream-errors-anthropic-provider).

**This path has not been exercised against the live API.** The Claude paths are tested
against local stubs only: unit tests inject a stub client, and other tests run the real
SDK against a stand-in server inside the test process. No test makes a network call.

### Docker

```bash
docker build -t llm-gateway .
docker run --rm -p 8000:8000 -e GATEWAY_API_KEYS="demo:demo-secret-123" -v gateway-data:/data llm-gateway
```

The base image is pinned to an exact Python release and digest. The container runs as an
unprivileged user, keeps the usage database in the `/data` volume, and has a health check
that follows `GATEWAY_PORT` (so `-e GATEWAY_PORT=9000 -p 9000:9000` works).

The `docker` job in CI builds the image on every push, starts it on two ports, sends a
chat request, checks the usage row and waits for both containers to report healthy. Docker
is not installed on the development machine, so CI is the only place the image has run.
The image has no `anthropic` extra, so it runs only the mock provider unless you change
its `pip install` line to `".[anthropic]"`.

## Measured performance

`scripts/loadtest.py` drives the application in-process against the mock provider and
checks that the limits hold under concurrency. **The workload is synthetic and was written
alongside the gateway**, and no socket is involved, so the figures show what the gateway's
own code costs, not what a deployment will do. One run of `python scripts/loadtest.py`,
version 0.3.0, Python 3.12.3, Linux, Intel Core Ultra 9 185H laptop, SQLite file on its SSD:

| Phase | Sample | Result |
|---|---|---|
| Throughput | 20,000 requests, 8 keys, 64 in flight, 8,671 distinct | 629 requests/s; latency p50 87 ms, p90 115 ms, p99 359 ms, max 421 ms |
| Cache | the same 20,000 | 11,329 hits (56.6%), exactly requests minus distinct; provider called 8,671 times |
| Rate limit | 2,000 requests, bucket 50, refill 10/s, 2.39 s | 73 allowed, 1,927 refused; ceiling 50 + 10 × 2.39 = 73 |
| Budget | 2,000 requests against a budget covering 200, 2 ms provider delay | 205 allowed (5 over; the documented ceiling is 40, one per worker thread), then refused |
| Failed logins | 2,000 bad keys from one address, limit 10 | 10 looked at, 1,990 refused |

All 22 checks passed. Latency is high next to throughput because 64 requests share one
Python process: each waits its turn. Against 0.2.0 the same script managed 342 and 348
requests/s; write-ahead logging in 0.3.0 is the one change made because of it.

**Streaming (0.4.0).** A run of the whole script on the same machine, with other work
running on it, gave 484 requests/s in the throughput phase (p50 116 ms) and all 30 checks
passed. Its streaming phase: 2,000 replies from `POST /v1/messages`, 64 in flight, 13
events each, the mock pausing 2 ms before every word.

| | p50 | p90 | p99 | max |
|---|---|---|---|---|
| Time to first event | 38 ms | 57 ms | 100 ms | 130 ms |
| Time to the last event | 124 ms | 161 ms | 197 ms | 227 ms |
| The same replies fetched whole (provider takes 26 ms) | 85 ms | 98 ms | 134 ms | 158 ms |

493 streams/s. A streamed reply starts arriving in under half the time the whole one
takes, and finishes later: relaying 13 events costs more than sending one body.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest --cov=llm_gateway     # tests with coverage
ruff check .                           # lint
mypy src                               # types
python -m build && twine check dist/*  # packaging
```

The suite is fully offline. It covers the HTTP API through FastAPI's `TestClient`, unit
tests for each component, property-based tests (hypothesis, with a fixed seed so runs are
repeatable) for settings parsing, the rate limiter, the cache key, request validation and
the proxy rule, a small run of the load script, and the documentation itself: the `curl`
examples above and in the tutorial are replayed and compared, and the examples in the
integration page are checked against real output. `/v1/messages` is driven by the real
`anthropic` SDK (a development dependency) in-process, and over a real socket on
`127.0.0.1` for the tests that hang up mid-stream. The Anthropic adapter is tested with a
stub client and against a stand-in server.

GitHub Actions runs the tests with a coverage floor on Python 3.11 to 3.14 (Linux) and
3.13 (Windows), `ruff`, `mypy`, a package build, the SDK adapter tests and the Docker build. A `v*` tag
builds the release files and publishes them on the Releases page.

## Limitations

- **Single process only.** Rate-limit buckets, lock-outs and the cache live in memory.
  Several workers or replicas each get their own.
- **Streaming is on `/v1/messages` only**; `/v1/chat` answers whole. Streams are not cut
  by a budget, an abandoned stream is billed only what the upstream had reported, and
  identical streams are not merged; see [Streaming](docs/claude-base-url.md#streaming).
- **Only `POST /v1/messages` of the Anthropic API is served.** No token counting, batches,
  files or models list, and the caller's `anthropic-beta` header is not passed on.
- **Non-streaming provider calls are synchronous.** They run in FastAPI's thread pool (40
  threads), so that bounds concurrency. Identical requests that arrive together each hold
  a thread while they wait for the first one's answer, and for their own if it is not cached.
- **Token budgets are soft**: requests in flight can overshoot them ([details](docs/reference.md#per-key-limits)).
- **A power cut can lose the last few usage rows** ([details](docs/reference.md#usage-database)).
- **One cache size limit for all clients.** A busy client can evict the entries of others.
- **A wrong `GATEWAY_TRUSTED_PROXIES`** lets callers choose their own source address.
- **The body limit is checked before the key**, so anyone can make the gateway hold up to
  `GATEWAY_MAX_BODY_BYTES` of a body, or read and throw away 32 MiB of a refused one.
- **Metrics reset on restart** and were not checked with a real Prometheus server.
  Cache hits still spend a rate-limit token, and `/v1/usage` is not rate limited.
- **Keys are static.** No rotation, expiry or admin API; secrets are held in memory.
- **A failed usage write fails the request** after the provider has been paid for the
  call. That is deliberate: the alternative is answers nobody is charged for.
- **The mock provider counts words, not real tokens**, and cost figures are estimates
  from prices you configure.
- **The Anthropic provider has not been run against the live API** (Claude paths are
  tested against local stubs only), and the Docker image has only ever run in CI.
- **No TLS.** Run it behind a reverse proxy.

## Stability

This is 0.x software. What `docs/integration.md` describes — the JSON shapes (marked
`schema_version` 1), the Messages error shape and the exit codes — will not change inside
0.4.x. Everything else may: settings, log lines, metrics, headers not listed there, and
any Python name outside the five the integration page lists.

## Roadmap

- Shared rate-limit and cache backends for multi-replica deployments
- A second real provider, to prove the abstraction holds

## License

MIT. See [LICENSE](LICENSE).
