# Reference

Everything the gateway accepts and returns: the command line, settings, endpoints, status
codes, metrics and the load-test script.

## Command line

```
llm-gateway [--host HOST] [--port PORT] [--json] [--version] [-h]     # start the server
llm-gateway [--host HOST] [--port PORT] check [--json]                # check the settings
llm-gateway usage [--json] [--db PATH] [--client NAME] [--since WHEN] # read usage totals
python -m llm_gateway ...                                             # the same command
```

| Option | Default | Meaning |
|---|---|---|
| `--host HOST` | `GATEWAY_HOST`, else `127.0.0.1` | Interface to bind. Use `0.0.0.0` to accept connections from other machines. |
| `--port PORT` | `GATEWAY_PORT`, else `8000` | Port to bind, 0 to 65535. With `0` the operating system picks a free one. |
| `--json` | off | When starting the server: print one JSON line on stdout once it is listening, with the address, port and process ID. See [the ready line](integration.md#the-ready-line). Before `check` or `usage` it means the same as their own `--json`. |
| `--version` | | Print `llm-gateway <version>` and exit. |
| `-h`, `--help` | | Print the options and exit. |

| Command | Options | What it does |
|---|---|---|
| *(none)* | | Start the server. |
| `check` | `--json` | Validate the configuration as start-up does, print what would be served, and exit without starting. Creates the usage database file if it is missing, as start-up does. |
| `usage` | `--json`, `--db PATH`, `--client NAME`, `--since WHEN` | Print usage totals for every client, read straight from the database file (read-only; no key needed; never creates a file). `--db` defaults to `GATEWAY_DB_PATH`, then `gateway_usage.db`. `--client` keeps one client. `--since` is an ISO 8601 date or time, UTC unless it has an offset. |

With `--json` a command prints one JSON object on one line and nothing else on stdout. The
shapes are in the [integration page](integration.md#commands-with-json-output).

On Windows, output that goes to a file or a pipe is UTF-8, unless `PYTHONIOENCODING` names
another encoding.

Everything else is set with environment variables. The gateway does not read `.env` files
itself; `.env.example` lists the common variables for tools that do.

### Exit codes

| Code | When |
|---|---|
| `0` | `--version`, `--help`, `check` or `usage` succeeded, or the server shut down cleanly after Ctrl+C, `SIGINT`, `SIGTERM` or (Windows) Ctrl+Break. [Stopping](integration.md#stopping) lists the cases. |
| `1` | `usage` could not read the database: no such file, not a usage database, or unreadable. |
| `2` | An unknown option or command, a `--since` that is not a date, a port that is not a number from 0 to 65535, or a configuration error: a setting with an unusable value, a usage database that cannot be opened, or the `anthropic` provider without its package or key. One line on stderr says which. |
| other | The server could not start for another reason, such as the port being in use. The message and the code come from uvicorn (`3` with the version tested: `[Errno 98] ... address already in use`). A server ended without a shutdown (`SIGKILL`, or terminated on Windows) has the code that ending gave it. |

## Settings

Numbers must be finite and counts must be whole. A value that is not valid UTF-8, or that
contains a NUL character, is refused without being repeated in the error. Any unusable
value stops the gateway at start-up with exit code 2.

### Clients and access

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_API_KEYS` | *(none)* | Comma-separated `name:secret` pairs; each secret must be unique. With none set, every `/v1` request gets `401`. A secret without a name is called `key-` plus a hash prefix. |
| `GATEWAY_KEY_MODELS` | *(none)* | Model allow-lists: `team-a:model-1\|model-2,team-b:model-1`. |
| `GATEWAY_KEY_MONTHLY_TOKENS` | *(none)* | Monthly token budgets: `team-a:1000000,team-b:250000`. |
| `GATEWAY_METRICS_TOKEN` | *(none)* | Bearer token for `GET /metrics`. While unset, `/metrics` answers `401`. |
| `GATEWAY_AUTH_FAILURE_LIMIT` | `10` | Bad keys one source address may send per window before it gets `429`. `0` turns the limit off. |
| `GATEWAY_AUTH_FAILURE_WINDOW_SECONDS` | `60` | Length of that window, at least 1. |
| `GATEWAY_TRUSTED_PROXIES` | *(none)* | Comma-separated IP addresses or CIDR networks of reverse proxies whose `X-Forwarded-For` entry is believed, e.g. `10.0.0.5,172.16.0.0/12`. Empty: the header is ignored. Host names are not accepted. |
| `GATEWAY_DOCS` | off | `1`/`true`/`yes`/`on` serves `/docs`, `/redoc` and `/openapi.json`. They need no key. |

### Provider and models

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_PROVIDER` | `mock` | `mock` or `anthropic`. |
| `ANTHROPIC_API_KEY` | *(none)* | Required when the provider is `anthropic`. |
| `GATEWAY_MODEL` | `claude-sonnet-5-6` | Model the Anthropic provider uses when a request names none. The mock provider's model is always `mock-1`. |
| `GATEWAY_MODELS` | *(none)* | Other models a request may ask for, separated by commas or `\|`. |
| `GATEWAY_PRICES` | *(none)* | Prices per million tokens as `model:input\|output`, e.g. `claude-sonnet-5-6:2\|10`. |
| `GATEWAY_MAX_TOKENS` | `1024` | `max_tokens` when the request does not set it. |
| `GATEWAY_EFFORT` | `medium` | `output_config.effort` for the Anthropic provider: `low`, `medium`, `high`, `xhigh` or `max`; an empty string omits it. |
| `GATEWAY_REFUSAL_FALLBACK` | off | On: Anthropic calls go through the beta endpoint with server-side refusal fallbacks. |
| `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` | `120` | How long the Anthropic provider waits for one upstream attempt. |
| `GATEWAY_UPSTREAM_MAX_RETRIES` | `2` | How often the Anthropic SDK retries. Worst-case wait is roughly timeout × (retries + 1). |

### Limits, cache and storage

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_RATE_LIMIT_CAPACITY` | `10` | Bucket size (burst) per key, at least 1. |
| `GATEWAY_RATE_LIMIT_REFILL_PER_SEC` | `1` | Tokens added per second per key. `0` never refills. |
| `GATEWAY_CACHE_TTL_SECONDS` | `60` | Cache entry lifetime. `0` disables caching. |
| `GATEWAY_CACHE_MAX_ENTRIES` | `1024` | Cache size bound; the oldest entry is evicted. |
| `GATEWAY_CACHE_SCOPE` | `client` | `client` keeps cached answers separate per client; `shared` lets clients reuse each other's. |
| `GATEWAY_MAX_BODY_BYTES` | `1048576` | Largest request body accepted; bigger ones get `413`. |
| `GATEWAY_DB_PATH` | `gateway_usage.db` | SQLite file for usage records. `:memory:` keeps them only until the process stops. |
| `GATEWAY_USAGE_RETENTION_DAYS` | *(keep forever)* | Delete usage rows older than this many days, at start-up and hourly. Must be at least 31 when any key has a monthly budget. |
| `GATEWAY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| `GATEWAY_HOST` | `127.0.0.1` | Bind address; `--host` overrides it. |
| `GATEWAY_PORT` | `8000` | Bind port; `--port` overrides it. |

### Per-key limits

`GATEWAY_KEY_MODELS` and `GATEWAY_KEY_MONTHLY_TOKENS` refer to clients by the names in
`GATEWAY_API_KEYS`. A key that is not listed is unrestricted. Naming an unknown client is
a start-up error, so a typo cannot leave a key unrestricted by accident.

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
  by its own size, and requests running at the same time do not see each other's cost.
  The overshoot is at most one request for each one in flight when the budget fills,
  however many arrive: at most 40 whole answers (the worker thread pool) and 40 streams
  (further streams of that client wait, and the budget is checked again after the wait).
  The load test measures it; see the README. Treat a budget as a brake, not a hard spending cap.
- Usage comes from the SQLite file, so it survives restarts, includes earlier usage from
  the current month, and follows the client name: renaming a client starts it from zero.

### Choosing a model

A request may carry `"model": "..."`. Without it the gateway uses `GATEWAY_MODEL` (the mock
provider's model is `mock-1`). A named model is accepted when both of these hold:

1. it is the configured model or is listed in `GATEWAY_MODELS`;
2. the calling key has no allow-list, or the model is on it.

Otherwise the answer is `403` and the provider is not called. The response's `model` field
and the usage records carry the model that was used. The gateway does not check that a
listed model exists upstream; a wrong name shows up as `502` on the first request that
uses it. A request can only name models made of letters, digits and `._:@/-`, so a
`GATEWAY_MODELS` entry with other characters can never be asked for.

### Cost estimates

With `GATEWAY_PRICES` set, `GET /v1/usage` adds `estimated_cost` to the total and to each
priced model. Models that were used but have no price are listed in `unpriced_models` and
add nothing to the total. The figure is an estimate, not a bill:

- prices are whatever you typed, in whatever currency you meant; the gateway knows no
  prices of its own and does not update them;
- every stored token is priced at today's `GATEWAY_PRICES`, including usage from before a
  price change;
- it uses the plain input and output counts, so prompt-cache discounts, batch discounts,
  long-prompt surcharges and the like are not reflected;
- gateway cache hits cost nothing, as they did upstream.

### Failed logins and reverse proxies

Each source address may send `GATEWAY_AUTH_FAILURE_LIMIT` bad or missing keys per
`GATEWAY_AUTH_FAILURE_WINDOW_SECONDS` (10 per minute by default). After that it gets `429`
with `Retry-After` until its allowance refills, and during that time its keys are not
looked at, so a correct guess does not get through either. Requests with a valid key never
use up the allowance. `/metrics` is covered by the same limit. Keys are looked at one at a
time, so a burst of guesses sent together cannot exceed the limit. The gateway remembers
at most 10,000 sources and forgets the least recently seen first.

The source is the address of the connection. Behind a reverse proxy that is the proxy, so
every caller would share one allowance and one misbehaving client could lock all of them
out. Name the proxy in `GATEWAY_TRUSTED_PROXIES` to count callers separately:

```bash
export GATEWAY_TRUSTED_PROXIES="10.0.0.5"            # one proxy
export GATEWAY_TRUSTED_PROXIES="10.0.0.5,172.16.0.0/12,::1"
```

- `X-Forwarded-For` is read only when the connection comes from a listed address. From
  anywhere else the header is ignored, so a caller cannot invent a new address for each
  guess.
- The list is read from the right, skipping listed proxies; the first other entry is the
  caller. Entries further left were supplied by that caller and are not believed.
- Your proxy must append the address it saw (nginx: `proxy_add_x_forwarded_for`; most
  proxies do by default). If it passes the client's header through unchanged, do not list
  it.
- Only list addresses that nobody else can connect from. Listing a whole network trusts
  every machine on it to tell the truth.
- The header is used for the failed-login limit only. Rate limits, budgets and usage go by
  the API key.
- An IPv4 address may be written as IPv6, as some servers report it: `::ffff:10.0.0.5` is
  `10.0.0.5`, and `::ffff:10.0.0.0/120` is `10.0.0.0/24`. Either form matches both.
- When started with `llm-gateway`, uvicorn's own `--forwarded-allow-ips` handling is
  switched off, so this setting is the only rule. If you run the application under another
  ASGI server, turn its proxy-header handling off as well.

### Cache scope

By default a client only ever receives cached answers to its own requests. With one cache
for everyone, `X-Cache: HIT` would tell a client that somebody else had sent exactly the
same prompt. `GATEWAY_CACHE_SCOPE=shared` accepts that in exchange for more hits, which is
reasonable when every key belongs to the same trust domain.

### Usage database

Usage rows go to one SQLite file. Since 0.3.0 it is opened in write-ahead-logging mode
with `synchronous=NORMAL`, because the default mode forced a disk sync for every request.
What that means:

- two more files, `<name>-wal` and `<name>-shm`, sit beside the database while the gateway
  runs. Back up or move all three together, or stop the gateway first;
- rows survive a crash of the gateway. After a power cut or an operating-system crash the
  last few rows can be missing; the file is not corrupted;
- on a file system that cannot do write-ahead logging (some network shares) the gateway
  falls back to SQLite's default, slower and fully synced mode without saying so.

## Endpoints

| Endpoint | Key | Purpose |
|---|---|---|
| `POST /v1/chat` | client key | Answer a chat request through the provider. |
| `POST /v1/messages` | client key | The same, in the Anthropic Messages API format, with streaming. |
| `GET /v1/usage` | client key | Usage totals for the calling key. `?since=` limits the window. |
| `GET /healthz` | none | Liveness: `{"status","provider","version","schema_version"}`. |
| `GET /metrics` | `GATEWAY_METRICS_TOKEN` | Prometheus text format. |
| `GET /docs`, `/redoc`, `/openapi.json` | none | Only with `GATEWAY_DOCS=1`. |

A client key is sent as `Authorization: Bearer <key>` or `X-API-Key: <key>`. Every response
carries `X-Request-ID`; a caller-supplied one is echoed if it is 1 to 64 characters of
letters, digits and `._-`.

### `POST /v1/chat`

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

| Field | Required | Rules |
|---|---|---|
| `messages` | yes | 1 to 200 items. `role` is `system`, `user` or `assistant`; `content` is 1 to 200,000 characters. |
| `max_tokens` | no | 1 to 64,000. Default: `GATEWAY_MAX_TOKENS`. |
| `model` | no | See [Choosing a model](#choosing-a-model). |
| `cache` | no | `false` bypasses the response cache. Default `true`. |

Unknown fields are rejected with `422`. There are no sampling parameters such as
`temperature`. The body is parsed as JSON whatever `Content-Type` says.

The answer has `id` (the request ID), `provider`, `model`, `content`, `finish_reason`,
`usage` (`input_tokens`, `output_tokens`), `cached` and `schema_version`. Response headers:
`X-RateLimit-Remaining` and `X-Cache` (`HIT` or `MISS`). Only complete answers
(`end_turn`, `stop_sequence`) are cached.

A request goes through these steps, and stops at the first that refuses it:

1. A body larger than `GATEWAY_MAX_BODY_BYTES` is refused with `413`.
2. The key is matched to a client. No match: `401`. Too many bad keys from the address: `429`.
3. The body is validated: `422`.
4. The client's bucket is charged one token. Empty: `429` with `Retry-After`.
5. The model is worked out. Not offered, or not on the key's allow-list: `403`.
6. A live cache entry is returned (`X-Cache: HIT`). Identical requests that arrive
   together wait for the first, so the provider is called once. If the first one fails, or
   its answer is not one that is cached, the others then call the provider side by side.
7. A used-up monthly budget: `429` with `Retry-After`.
8. The provider is called, a usage row is written, and a complete answer is cached. If
   the row cannot be written the request fails with `500` and nothing is cached.

### `POST /v1/messages`

The Anthropic Messages API: the request body, the answer, the stream events and the error
body follow that API's wire format. [Use it as your Claude base URL](claude-base-url.md)
explains how to point an SDK at it and what is passed on;
the [integration page](integration.md#post-v1messages) shows real output.

| Field | Required | Rules |
|---|---|---|
| `model` | yes | A model the gateway offers; see [Choosing a model](#choosing-a-model). Unlike `/v1/chat` there is no default. |
| `max_tokens` | yes | 1 to 128,000. |
| `messages` | yes | At least one. `role` is `user`, `assistant` or `system`; `content` is a string or a list of content blocks. |
| `system` | no | A string or a list of text blocks. |
| `stream` | no | `true` answers with server-sent events. |
| anything else | no | Not checked by the gateway. Passed to the Anthropic provider as written; ignored by the mock. |

The steps are those of `POST /v1/chat` with these differences:

- an unusable body is `400`, not `422`, and every error has the Messages shape
  `{"type":"error","error":{"type","message"},"request_id"}`;
- there is no `cache` field: send the header `X-Gateway-Cache: bypass` to skip the cache
  for one request (any other value is a `400`);
- the cache key covers the whole body except `stream`, so a streamed and a whole request
  for the same thing share an entry;
- `GATEWAY_EFFORT` is not applied and `GATEWAY_MAX_TOKENS` is not used;
- `cache_creation_input_tokens` and `cache_read_input_tokens` reported by the upstream are
  billed as input tokens;
- responses carry `request-id` as well as `X-Request-ID`, and the message `id` is `msg_`
  plus that ID;
- an answer with a `container` is not cached;
- a spent budget's `429` carries `x-should-retry: false` (on `/v1/chat` too);
- a client with a budget that has 40 unfinished streams waits before step 7 of a further
  one. Nothing is sent to it meanwhile.

With `"stream": true`: the reply is billed from its final usage event when `message_stop`
arrives; a client that hangs up, also before the first event, cancels the upstream call and
is billed what the upstream had reported; a failure after the first event ends the stream
with an `error` event under status `200`; a stream that is silent for 15 seconds gets a
`ping`; only complete, fully understood streams are cached; a cache hit is replayed
as a whole event stream. The [base URL page](claude-base-url.md#streaming) has the detail.

### `GET /v1/usage`

Returns `client`, `requests`, `cache_hits`, `input_tokens`, `output_tokens`, `by_model`
and `schema_version`.
`budget` appears for keys with a monthly budget and is always for the current month.
`estimated_cost` and `unpriced_models` appear when prices are set.

`since` takes an ISO 8601 date or time (`2026-12-01`, `2026-12-01T09:30:00Z`,
`2026-12-01T09:30:00+02:00`); without an offset it is read as UTC, and the start is
inclusive. Anything else is a `422`. A `+` typed straight into a URL arrives as a space;
the gateway reads a space before a trailing offset as that `+`, so the third form works
as written (`%2B` works too).

### Status codes

On `/v1/messages` the body is the Messages error shape and `error.type` follows the
[table in the integration page](integration.md#errors); elsewhere it is `{"detail": ...}`.

| Status | Meaning |
|---|---|
| `200` | Answered. A stream that fails part-way keeps this status and ends with an `error` event. |
| `400` | The upstream provider rejected the request as invalid; on `/v1/messages`, also an invalid body or `X-Gateway-Cache` value. |
| `401` | Missing or wrong key (or metrics token). |
| `403` | Model not offered, or not on the key's allow-list. |
| `404` | Unknown path; also `/docs` while `GATEWAY_DOCS` is off. |
| `413` | Body over `GATEWAY_MAX_BODY_BYTES`, or the upstream called it too large. The connection is closed after the rest of the body was thrown away (at most 32 MiB or 15 seconds of it). The rest of the body is thrown away in the same way after any other refusal that comes before the body was read, such as a `401`, `404` or `429`. |
| `422` | Invalid `/v1/chat` body or `since`. Each error has `type`, `loc` and `msg`, never the input. |
| `429` | One of four things, told apart by `detail`: `Rate limit exceeded`, `Monthly token budget exceeded`, `Too many failed authentication attempts`, or `Upstream provider rate limit reached.` |
| `500` | A fault in the gateway, such as a usage row that could not be written. The body carries the request ID. |
| `502` | The upstream rejected the gateway's own key or model name, or failed. |
| `503` | The upstream is unreachable or overloaded. |
| `504` | The upstream did not answer in time. |

### Upstream errors (Anthropic provider)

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

The access log and the metrics also show `499` for a caller that hung up before its stream
began, while it waited for its turn or for the first event; nobody receives it.

The message never includes the upstream's response body. An `error` event inside an
upstream stream is mapped by its type the same way (`overloaded_error` as `503`,
`rate_limit_error` as `429`, `timeout_error` as `504`, anything else as `502`) and reaches
a streaming caller as an `error` event with the matching type.

## Metrics

| Metric | Labels |
|---|---|
| `gateway_http_requests_total` | `route`, `status` |
| `gateway_http_request_duration_seconds` (histogram) | `route` |
| `gateway_cache_requests_total` | `result` (`hit` or `miss`; requests with `"cache": false` are not counted) |
| `gateway_rate_limited_total` | none; budget refusals are not included |
| `gateway_auth_failures_total` | `result` (`invalid_key`, or `locked_out` for a source over the failed-login limit) |
| `gateway_tokens_total` | `provider`, `model`, `type` (`input` or `output`) |
| `gateway_streams_total` | `outcome`: `completed`, `replayed` (sent in one burst: a cache hit, or a provider that cannot stream), `client_disconnected`, `upstream_error`, or `error` (a fault in the gateway) |

`route` is the route template, or `unmatched` for unknown URLs, so callers cannot create
new series. No label contains a client name or key. In Prometheus, set the token as
`authorization: {credentials: ...}` in the scrape config. Metrics reset on restart.

## Logs

One JSON object per line on stdout, each with `ts`, `level`, `logger`, `event` and
`request_id`. Events: `startup`, `request.completed` (method, path, status, duration,
client), `chat.completed` (model, cached, finish reason, billed tokens; for a stream also
`stream` and `outcome`),
`chat.provider_error`, `chat.budget_exceeded`, `chat.model_not_offered`,
`chat.model_not_allowed`, `auth.locked_out` (with the `source` address),
`usage.pruned`, `startup.no_api_keys_configured` and `request.unhandled_error`. Prompts,
answers and keys are never logged.

## Load test script

```
python scripts/loadtest.py [--requests N] [--clients N] [--concurrency N] [--burst N]
                           [--upstream-delay-ms MS] [--seed N] [--memory-db] [--json]
                           [--stream-requests N] [--stream-delay-ms MS] [--only PHASE]
```

| Option | Default | Meaning |
|---|---|---|
| `--requests` | `20000` | Requests in the throughput phase. |
| `--clients` | `8` | Gateway keys in the throughput phase. |
| `--concurrency` | `64` | Requests in flight at once. |
| `--burst` | `2000` | Requests in each of the three limit phases. |
| `--upstream-delay-ms` | `2.0` | Pretend provider latency in the budget phase, so that requests overlap. |
| `--seed` | `1` | Seed for the mix of new and repeated prompts. |
| `--memory-db` | off | Use an in-memory usage database instead of a temporary file. |
| `--json` | off | Print one JSON object instead of the table. |
| `--stream-requests` | `2000` | Replies in the streaming phase. |
| `--stream-delay-ms` | `2.0` | Pause before each streamed word, standing in for a model writing. |
| `--only` | all | Run only this phase (`throughput`, `rate_limit`, `budget`, `failed_logins`, `streaming`); may be repeated. |

It needs the `dev` extra. It opens no socket: requests go straight into the application,
so the figures leave out uvicorn and the network. Five phases, each on a fresh application:

1. **throughput**: about half of the requests repeat an earlier one. Checks that the
   provider is called exactly once per distinct request, that cache hits equal the rest,
   and that usage rows and billed tokens add up.
2. **rate limit**: one key with a bucket of 50 refilling 10 a second sends the burst.
   Checks that no more than 50 + 10 × elapsed seconds are allowed.
3. **budget**: one key whose budget covers 200 requests sends the burst. Checks that the
   overshoot is at most one request per request in flight, and that the key is refused
   afterwards.
4. **failed logins**: one address sends the burst of bad keys with a limit of 10. Checks
   that no more than the limit are looked at.
5. **streaming**: one key streams replies from `POST /v1/messages` while the mock provider
   pauses before each of the 13 words. Reports the time to the first event and to the
   last, beside the same replies fetched whole from a provider that takes 13 pauses to
   answer. Checks that every stream is complete and that usage rows and tokens add up.

Exit code `0` when every check passes, `1` when one fails, `2` for bad arguments.
