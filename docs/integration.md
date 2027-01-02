# Integration

How another program starts the gateway, talks to it and reads what it prints. The shapes
and exit codes on this page are the contract: they do not change inside 0.4.x (see
[Stability](../README.md#stability)). Everything not on this page may.

Every JSON object described here except the Anthropic-shaped ones carries
`"schema_version": 1`. The number changes only when a field is removed, renamed or
changes meaning; new fields can appear without it changing, so ignore fields you do not
know. `POST /v1/messages` follows the Anthropic Messages wire format instead and carries
no `schema_version`.

Each example below was captured from a real run of 0.4.5 with the mock provider, and
`tests/test_integration_doc.py` checks the real output against it on every test run.

## Starting and stopping

```bash
export GATEWAY_API_KEYS="demo:demo-secret-123"
export GATEWAY_DB_PATH="/some/folder/usage.db"
llm-gateway --host 127.0.0.1 --port 8765
```

- Pass the command as an argument list (`["llm-gateway", "--port", "8765"]`), not through a
  shell. On Windows the installed command is `llm-gateway.exe`; `python -m llm_gateway`
  works everywhere.
- **Ready** when `GET /healthz` answers `200`. Poll it, or start the server with `--json`
  and wait for the [ready line](#the-ready-line); there is no ready file.
- **Output while serving.** stdout carries the gateway's log, one JSON object per line.
  stderr carries uvicorn's own start-up and shutdown lines. Neither is part of this
  contract, apart from the ready line and the fact that keys, prompts and answers are
  never written to them.
- **Stop** it as [Stopping](#stopping) describes. A stopped gateway leaves a complete
  usage database behind.
- With the mock provider the model is `mock-1`. To let callers ask for other names, list
  them: `GATEWAY_MODELS="claude-opus-5-6,claude-haiku-5-5"`. The mock answers under
  whatever listed name was asked for.

### The ready line

With `--json` (before any command: `llm-gateway --port 0 --json`), the server prints one
line on stdout once it is listening, and flushes it:

<!-- ready-line -->
```json
{"schema_version": 1, "ready": true, "url": "http://127.0.0.1:43641", "host": "127.0.0.1", "port": 43641, "pid": 51234}
```

| Field | Meaning |
|---|---|
| `ready` | Always `true`. No other line on stdout has this field. |
| `url` | Where the server answers, without a trailing slash. An IPv6 address is in brackets. |
| `host`, `port` | The address and port actually bound. With `--port 0` this is the port the operating system picked. |
| `pid` | The server's process ID. |

- A request sent after this line is answered; there is no need to poll `/healthz` as well.
- It is printed once. It is not always the first line on stdout: log lines can come before
  it and do come after it. Read stdout line by line and take the line whose `ready` is
  `true`; keep reading or discard stdout afterwards so the pipe does not fill up.
- If the server cannot start, no ready line is printed and the process exits with a code
  other than `0`.
- `host` is the bound address, so `--host localhost` reports `127.0.0.1` or `::1`. A host
  name that resolves to more than one address is bound once per address, and with
  `--port 0` each gets its own port; the line reports the first. Give an IP address when
  you use `--port 0`.
- Without `--json` nothing is added to stdout, and a port chosen with `--port 0` is then
  only in uvicorn's log line on stderr.

### Stopping

| How | What happens | Exit code |
|---|---|---|
| `SIGTERM` (`kill PID`, `docker stop`, `Popen.terminate()` on Linux and macOS) | Clean shutdown: requests in flight are finished, the database is closed. | `0` |
| Ctrl+C or `SIGINT` | The same. | `0` |
| Windows: Ctrl+Break, or `CTRL_BREAK_EVENT` sent to a server started in its own process group (`CREATE_NEW_PROCESS_GROUP`) | The same. | `0` |
| Windows: `Popen.terminate()`, `TerminateProcess`, `taskkill /F` | The process is ended at once, with no shutdown. | Set by whoever ended it: `1` from `Popen.terminate()` and `taskkill /F`. |
| `SIGKILL` (`kill -9`, `Popen.kill()`) | The process is ended at once, with no shutdown. | Ended by the signal: `-9` from Python's `subprocess`, `137` in a shell. |

Up to 0.4.0 a server stopped with `SIGTERM` shut down cleanly and then ended by the
signal (`-15` from `subprocess`, `143` in a shell) instead of `0`.

A request is committed to the usage database when it is recorded, so a process that is
ended at once loses at most the requests that were in flight.

Windows has no `SIGTERM` that one process can send to another: Python's
`Popen.terminate()` and `os.kill(pid, signal.SIGTERM)` both end the process at once there.
To stop the server cleanly from another program on Windows, start it with
`creationflags=subprocess.CREATE_NEW_PROCESS_GROUP` and send
`signal.CTRL_BREAK_EVENT`.

## Exit codes

| Code | Meaning | When |
|---|---|---|
| `0` | Success | `check` found a usable configuration, `usage` printed its totals, `--version`, `--help`, or the server shut down cleanly after `SIGTERM`, `SIGINT`, Ctrl+C or Ctrl+Break (see [Stopping](#stopping)). |
| `1` | Input error | `usage` could not read the database: no such file, not a usage database, unreadable. One line on stderr says which. |
| `2` | Bad usage | An unknown option or command, a value that cannot be parsed, or a configuration error (`GATEWAY_*` setting with an unusable value, a database that cannot be opened, the `anthropic` provider without its package or key). One line on stderr. |
| other | | The server could not start for another reason, such as the port being in use; the code comes from uvicorn. Or the server was ended without a shutdown; see [Stopping](#stopping). |

There is no "partial result" code: no command processes a batch, so each either succeeds
or fails as a whole.

## Commands with JSON output

With `--json`, stdout holds exactly one JSON object on one line, ASCII-only, and nothing
else. Messages for people go to stderr.

### `llm-gateway check --json`

Validates the configuration exactly as start-up does, without starting the server. Like
start-up, it creates the usage database file if it does not exist. Put `--host` and
`--port` before `check` to have them reported.

<!-- example: check -->
```json
{"schema_version": 1, "ok": true, "version": "0.4.5", "provider": "mock", "model": "mock-1", "models": ["claude-opus-5-6", "mock-1"], "host": "127.0.0.1", "port": 8765, "clients": ["demo"], "database": "cap.db", "endpoints": ["/healthz", "/metrics", "/v1/chat", "/v1/messages", "/v1/usage"]}
```

| Field | Meaning |
|---|---|
| `ok` | `true` here; `false` with exit code 2. |
| `version` | The gateway's version. |
| `provider`, `model` | The provider and its default model. |
| `models` | Every model name a request may use, sorted. |
| `host`, `port` | Where the server would bind. |
| `clients` | Client names from `GATEWAY_API_KEYS`, sorted. Never the secrets. |
| `database` | `GATEWAY_DB_PATH` as configured. |
| `endpoints` | The paths the server answers on. |

On a configuration error the object is the one below, the same message is on stderr, and
the exit code is 2:

<!-- example: check-error -->
```json
{"schema_version": 1, "ok": false, "error": "GATEWAY_LOG_LEVEL must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL, got 'LOUD'"}
```

### `llm-gateway usage --json`

Reads usage totals for every client straight from the database file, read-only. It works
while a gateway is running on the same file and after it has stopped, needs no key, and
never creates a file.

```
llm-gateway usage [--json] [--db PATH] [--client NAME] [--since WHEN]
```

`--db` defaults to `GATEWAY_DB_PATH`, then `gateway_usage.db`. `--since` takes an ISO 8601
date or time, UTC unless it carries an offset. Without `--json` it prints a small table.

<!-- example: usage-command -->
```json
{"schema_version": 1, "database": "cap.db", "since": null, "clients": [{"client": "demo", "requests": 3, "cache_hits": 0, "input_tokens": 8, "output_tokens": 17, "by_model": [{"provider": "mock", "model": "claude-opus-5-6", "requests": 2, "cache_hits": 0, "input_tokens": 3, "output_tokens": 9}, {"provider": "mock", "model": "mock-1", "requests": 1, "cache_hits": 0, "input_tokens": 5, "output_tokens": 8}]}], "totals": {"requests": 3, "cache_hits": 0, "input_tokens": 8, "output_tokens": 17}}
```

| Field | Meaning |
|---|---|
| `database` | The path that was read. |
| `since` | Start of the window as a UTC ISO 8601 time, or `null` for everything. |
| `clients` | One entry per client with usage, sorted by name; empty when there is none. |
| `clients[].requests` | Requests answered, cache hits included. |
| `clients[].cache_hits` | How many of them were cache hits. |
| `clients[].input_tokens`, `output_tokens` | Tokens billed. Cache hits add nothing. |
| `clients[].by_model` | The same four counts per `provider` and `model`. |
| `totals` | The four counts summed over the clients listed. |

## HTTP endpoints

### `GET /healthz`

No key. Use it to wait for the server.

<!-- example: healthz -->
```json
{"status":"ok","provider":"mock","version":"0.4.5","schema_version":1}
```

### `POST /v1/chat`

The gateway's own request shape; see the [reference](reference.md#post-v1chat).

<!-- example: chat -->
```json
{"id":"efa0eb2f727547549a9ad47faa3d6f20","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":false,"schema_version":1}
```

### `GET /v1/usage`

Totals for the calling key. `since`, `estimated_cost`, `unpriced_models` and `budget`
appear only when they apply; see the [reference](reference.md#get-v1usage).

<!-- example: usage -->
```json
{"client":"demo","requests":3,"cache_hits":0,"input_tokens":8,"output_tokens":17,"by_model":[{"provider":"mock","model":"claude-opus-5-6","requests":2,"cache_hits":0,"input_tokens":3,"output_tokens":9},{"provider":"mock","model":"mock-1","requests":1,"cache_hits":0,"input_tokens":5,"output_tokens":8}],"schema_version":1}
```

### `POST /v1/messages`

The Anthropic Messages API. The request and the answer follow that API's wire format, so
the official SDKs work against it; [Use it as your Claude base URL](claude-base-url.md)
shows how. The key goes in `x-api-key` or `Authorization: Bearer`.

```
$ curl -s -X POST http://127.0.0.1:8765/v1/messages -H "x-api-key: demo-secret-123" -H "content-type: application/json" -d '{"model":"claude-opus-5-6","max_tokens":64,"messages":[{"role":"user","content":"Hello, gateway"}]}'
```

<!-- example: message -->
```json
{"id":"msg_93342d98394a4b87b4d9b33d050271dd","type":"message","role":"assistant","model":"claude-opus-5-6","content":[{"type":"text","text":"[mock] You said: Hello, gateway"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":2,"output_tokens":5}}
```

`id` is `msg_` plus the request ID, which is also in the `request-id` and `X-Request-ID`
response headers. `X-Cache` is `HIT` or `MISS` and `X-RateLimit-Remaining` is the caller's
remaining burst.

With `"stream": true` the answer is `text/event-stream`. The events come in the order the
Messages API documents: `message_start`, then for each content block
`content_block_start`, any number of `content_block_delta` and `content_block_stop`, then
`message_delta` and `message_stop`. `ping` events may appear anywhere; the gateway sends
one after 15 seconds of silence. The mock provider
sends one `content_block_delta` per word:

<!-- example: stream -->
```
event: message_start
data: {"type":"message_start","message":{"id":"msg_bb8ae679e12e47648798999849c00694","type":"message","role":"assistant","model":"claude-opus-5-6","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":1,"output_tokens":0}}}

event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[mock]"}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" You"}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" said:"}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" Hi"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":4}}

event: message_stop
data: {"type":"message_stop"}
```

A stream that fails after it has started ends with an `error` event in place of
`message_stop`, and the HTTP status stays `200`:

<!-- example: stream-error -->
```
event: error
data: {"type":"error","error":{"type":"overloaded_error","message":"The upstream provider is overloaded."}}
```

### Errors

`/v1/messages` answers errors in the Messages API shape, with `request_id` matching the
response headers:

<!-- example: message-error -->
```json
{"type":"error","error":{"type":"authentication_error","message":"Missing or invalid API key"},"request_id":"647606d4afaa4baaae69527bf3a1eddf"}
```

| Status | `error.type` | When |
|---|---|---|
| `400` | `invalid_request_error` | The body is not usable, or the upstream rejected it. The message names the field. |
| `401` | `authentication_error` | Missing or wrong key. |
| `403` | `permission_error` | The model is not offered, or not on the key's allow-list. |
| `413` | `request_too_large` | Body over `GATEWAY_MAX_BODY_BYTES`. |
| `429` | `rate_limit_error` | Rate limit, spent monthly budget, too many bad keys, or the upstream's own limit. `retry-after` says how long to wait. A spent budget also sends `x-should-retry: false`. |
| `500`, `502` | `api_error` | A fault in the gateway, or an upstream failure. |
| `503` | `overloaded_error` | The upstream is unreachable or overloaded. |
| `504` | `timeout_error` | The upstream did not answer in time. |

A number that is too large for a computer, such as `1e999`, makes a body unusable too, as
`NaN` does.

Every other endpoint answers errors as `{"detail": ...}`: a string, or for `422` a list of
`{"type","loc","msg"}` objects.

<!-- example: chat-error -->
```json
{"detail":"Missing or invalid API key"}
```

## From Python

For a program that would rather import than run a command:

```python
import uvicorn
from llm_gateway import Settings, create_app, read_usage

settings = Settings(api_keys={"demo": "demo-secret-123"}, db_path="usage.db")
app = create_app(settings)          # an ASGI application; the mock provider by default
uvicorn.run(app, host="127.0.0.1", port=8765)

totals = read_usage("usage.db")     # {"demo": [ModelTotals(provider=..., model=..., ...)]}
```

| Name | What it is |
|---|---|
| `create_app(settings=None, *, provider=None)` | Builds the application. Without `settings` they are read from the environment. `provider` replaces the configured backend. |
| `Settings(...)` / `Settings.from_env()` | The configuration; one field per setting in the [reference](reference.md#settings). |
| `MockProvider()` | The offline provider. |
| `read_usage(path, *, since=None, client=None)` | What `llm-gateway usage` reads: a dict of client name to a list of `ModelTotals` (`provider`, `model`, `requests`, `cache_hits`, `input_tokens`, `output_tokens`). Raises `llm_gateway.usage.UsageReadError`. |
| `__version__` | The version string. |

These five names are the supported Python surface. Other modules can be imported but may
change in any release.
