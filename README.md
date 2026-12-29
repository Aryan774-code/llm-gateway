# llm-gateway

A small FastAPI service that puts one internal HTTP API in front of LLM providers.
Applications call `POST /v1/chat` with a gateway key; the gateway handles
authentication, per-key rate limits, model allow-lists and token budgets, response
caching, usage accounting and metrics, then forwards the request to whichever provider
the operator has configured.

It ships with a deterministic mock provider, so it runs and is fully testable
offline with no accounts or API keys.

**Documentation:**
[Tutorial](docs/tutorial.md) ·
[Reference](docs/reference.md) ·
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
| `auth.py` | Extracts the key and checks it in constant time against SHA-256 digests of every configured key |
| `proxy.py` | Works out the caller's address behind trusted reverse proxies |
| `ratelimit.py` | Token buckets: one per client for requests, one per source address for failed logins |
| `cache.py` | The cache key (canonical JSON, SHA-256), an in-memory TTL cache, and per-key locks so identical concurrent requests share one provider call |
| `usage.py` | SQLite log of requests; totals per client and model; optional retention |
| `metrics.py` | Thread-safe counters and a histogram in the Prometheus text format |
| `middleware.py` | Request ID, request metrics, one access-log line per request, and the body size limit |
| `logging_setup.py` | JSON-lines log formatter that stamps every record with the request ID |
| `providers/` | The `Provider` protocol, the offline mock provider, and a thin adapter over the `anthropic` SDK (optional extra) |

The steps a request goes through, and the status each can answer with, are listed in the
[reference](docs/reference.md#post-v1chat). Adding a provider means writing a class with
`name`, `model` and `complete(request) -> ProviderResult`, and registering it in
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
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install ./llm_gateway-0.3.0-py3-none-any.whl
```

A release contains the gateway only. The tests, `scripts/loadtest.py` and the docs are in
the repository.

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
{"status":"ok","provider":"mock","version":"0.3.0"}
```

A chat request:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
content-type: application/json
x-ratelimit-remaining: 9
x-cache: MISS
x-request-id: 8f3838ff297f4cc78b1cd747e58858f7

{"id":"8f3838ff297f4cc78b1cd747e58858f7","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":false}
```

Sent again, it is served from the cache:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
content-type: application/json
x-ratelimit-remaining: 8
x-cache: HIT
x-request-id: 4d4b1193d4a44321ad8ecc52b9cc63aa

{"id":"4d4b1193d4a44321ad8ecc52b9cc63aa","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":true}
```

Usage for the calling key (the cache hit cost no tokens):

```
$ curl -s http://127.0.0.1:8765/v1/usage -H "Authorization: Bearer demo-secret-123"
{"client":"demo","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8,"by_model":[{"provider":"mock","model":"mock-1","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8}]}
```

The [tutorial](docs/tutorial.md) goes on from here: models, rate limits, cost estimates,
metrics and lock-outs, all with the mock provider.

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

The failed-login limit counts bad keys per source address. Behind a proxy every caller
arrives from the proxy's address, so they would share one allowance. List the proxy to
count them separately:

```bash
export GATEWAY_TRUSTED_PROXIES="10.0.0.5"     # addresses or networks, comma-separated
```

`X-Forwarded-For` is believed only on connections from a listed address, and only the
entry that proxy added. It is empty by default, so a caller cannot forge a new address for
each guess. [Details and caveats](docs/reference.md#failed-logins-and-reverse-proxies).

### Anthropic provider

```bash
pip install -e ".[anthropic]"
export GATEWAY_PROVIDER=anthropic
export ANTHROPIC_API_KEY=...        # your own key; never commit it
llm-gateway
```

The adapter calls `client.messages.create(...)` from the official SDK and passes the key
to the client explicitly. `system` messages are joined into the top-level `system`
parameter. Calls are not streamed, so a long answer has to arrive within
`GATEWAY_UPSTREAM_TIMEOUT_SECONDS`. Upstream failures are mapped to statuses that say
whose problem it is; see the [reference](docs/reference.md#upstream-errors-anthropic-provider).

**This path has not been exercised against the live API.** It is covered by unit tests
that inject a stub client, and by a CI job that installs the real SDK and checks the error
mapping against its exception classes without making a network call.

### Docker

```bash
docker build -t llm-gateway .
docker run --rm -p 8000:8000 -e GATEWAY_API_KEYS="demo:demo-secret-123" -v gateway-data:/data llm-gateway
```

The base image is pinned to an exact Python release and digest. The container runs as an
unprivileged user, keeps the usage database in the `/data` volume, and has a health check
that follows `GATEWAY_PORT` (so `-e GATEWAY_PORT=9000 -p 9000:9000` works).

The image is built and exercised by the `docker` job in CI on every push: it builds the
image, starts it on two ports, curls `/healthz`, sends a chat request, checks the usage
row and waits for Docker to report both containers healthy. That job passed for 0.2.0.
Docker is not installed on the development machine, so CI is the only place the image has
run; look at the latest run before relying on it. The image has no `anthropic` extra, so
it runs only the mock provider unless you change its `pip install` line to
`".[anthropic]"`.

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
Python process: each waits its turn.

**Before and after.** The first run of this script, against 0.2.0, managed 342 and 348
requests/s (p50 164 ms) in two runs, against 733 with an in-memory database: every usage
row forced a disk sync. 0.3.0 opens the database in write-ahead-logging mode, which is the
one change made because of these measurements; three runs afterwards gave 703, 704 and
the 629 in the table (other work was running on the machine during all of them). The
limit checks passed before and after. The failed-login race fixed in 0.3.0 did not show up
in this script against 0.2.0 (10 keys looked at in both runs); it needed a slowed-down key
check to reproduce, which `tests/test_round3_review.py` does.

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
examples above and in the tutorial are replayed and compared. The Anthropic adapter is
tested with a stub client; `tests/test_anthropic_sdk_errors.py` needs the optional SDK
(`pip install -e ".[dev,anthropic]"`) and is skipped without it.

GitHub Actions runs the tests with a coverage floor on Python 3.11 to 3.14 (Linux) and
3.13 (Windows), `ruff`, `mypy`, a package build, the SDK error-mapping tests and the Docker
build. Pushing a `v*` tag builds the release files and publishes them on the Releases page.

## Limitations

- **Single process only.** Rate-limit buckets, lock-outs and the cache live in memory.
  Several workers or replicas each get their own.
- **No streaming.** Responses are returned whole.
- **Synchronous provider calls.** Endpoints run in FastAPI's thread pool (40 threads), so
  that bounds concurrency. Identical cacheable requests that arrive together each hold a
  thread while they wait for the first one's answer.
- **Token budgets are soft.** They can be overshot by the requests in flight; see
  [Per-key limits](docs/reference.md#per-key-limits).
- **The last few usage rows can be lost in a power cut** (not in a crash of the gateway);
  see [Usage database](docs/reference.md#usage-database).
- **One cache size limit for all clients.** A busy client can evict the entries of others.
- **Failed-login limiting trusts what you tell it.** A wrong `GATEWAY_TRUSTED_PROXIES`
  lets callers choose their own source address.
- **The body limit is checked before the key**, so anyone can make the gateway read up to
  `GATEWAY_MAX_BODY_BYTES` of a body.
- **Metrics reset on restart** and were not checked with a real Prometheus server.
- **Cache hits still spend a rate-limit token**, and `/v1/usage` is not rate limited.
- **Keys are static.** No rotation, expiry or admin API; secrets are held in memory in
  plain form.
- **Cost figures are estimates** from prices you configure.
- **A failed usage write fails the request** after the provider has been paid for the
  call. That is deliberate: the alternative is answers nobody is charged for.
- **The mock provider counts words, not real tokens.**
- **The Anthropic provider has not been run against the live API**, and the Docker image
  has only ever run in CI.
- **No TLS.** Run it behind a reverse proxy.

## Roadmap

- Streaming responses (server-sent events)
- Shared rate-limit and cache backends for multi-replica deployments
- Async provider interface
- A second real provider, to prove the abstraction holds

## License

MIT. See [LICENSE](LICENSE).
