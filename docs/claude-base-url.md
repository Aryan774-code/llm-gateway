# Use it as your Claude base URL

The gateway serves the Anthropic Messages API on `POST /v1/messages`. A program that uses
an official Anthropic SDK can therefore be pointed at the gateway instead of at
`api.anthropic.com`, with no code change: it gets the gateway's rate limits, budgets,
cache and usage records, and it no longer needs the real Anthropic key.

**This has only been run against local stand-ins.** The tests point the real `anthropic`
SDK at the gateway with the mock provider, and run the Anthropic provider against a local
stub that speaks the Messages format. No request has been sent to the live API.

## The two settings

Every official SDK reads two environment variables. Set them in the environment of the
program that calls Claude, **not** in the gateway's:

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8000"   # the gateway; no /v1 at the end
export ANTHROPIC_API_KEY="demo-secret-123"          # a gateway key, not an Anthropic key
```

In PowerShell: `$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8000"`. In code the same two
values are the client's `base_url` and `api_key`:

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8000", api_key="demo-secret-123")
message = client.messages.create(
    model="claude-opus-5-6",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello"}],
)
with client.messages.stream(
    model="claude-opus-5-6", max_tokens=1024, messages=[{"role": "user", "content": "Hello"}]
) as stream:
    for text in stream.text_stream:
        print(text, end="")
```

The gateway accepts the key in either `x-api-key: <key>`, the header the Messages API
documents, or `Authorization: Bearer <key>`, which is what version 2.25.0 of the Python
SDK was seen to send. A wrong key in either is a `401`.

The gateway side, with the real key in one place only:

```bash
export GATEWAY_API_KEYS="docuquery:key-one,eval-bench:key-two,mini-agent:key-three,inbox-triage:key-four"
export GATEWAY_PROVIDER=anthropic
export ANTHROPIC_API_KEY=...                         # the real key; only the gateway has it
export GATEWAY_MODELS="claude-opus-5-6,claude-haiku-5-5"   # every model the tools ask for
llm-gateway
```

> **Do not export `ANTHROPIC_BASE_URL` in the shell that starts the gateway.** The
> gateway's own SDK client reads that variable too, and would send its upstream calls to
> itself. Use a separate shell, or set the variable only for the calling program
> (`ANTHROPIC_BASE_URL=... docuquery ask ...`).

## The four sibling tools

Each of these calls Claude through the official Python SDK, so the two variables above
are all it takes. Give each tool its own gateway key and its usage is reported separately
(`llm-gateway usage`, or `GET /v1/usage` with that key).

| Tool | What it calls Claude for | Set in its environment |
|---|---|---|
| `docuquery-rag` | Writing the answer in `docuquery ask` | `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` |
| `llm-eval-bench` | Running a Claude model under test, and the `llm_judge` metric | `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` |
| `mini-agent` | Every step of the agent loop | `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` |
| `inbox-triage` | Its optional Claude step | `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` |

Each tool's own README says whether it also has a command-line option for the base URL;
the environment variables are the route this page promises. The model each tool asks for
must be `GATEWAY_MODEL` or listed in `GATEWAY_MODELS`, or the gateway answers `403`.
None of the four has been run against this gateway as part of its tests.

## Trying it offline with the mock provider

```bash
export GATEWAY_API_KEYS="demo:demo-secret-123"
export GATEWAY_MODELS="claude-opus-5-6"
llm-gateway
```

The mock provider answers `[mock] You said: <the last user message>` under whatever listed
model name was asked for. It reads the text of `messages` and `system` and ignores every
other field. That is enough to check that a tool reaches the gateway, authenticates and is
counted, but not to see the tool work:

- a tool that asks for JSON or a structured verdict (`llm-eval-bench`'s judge) gets the
  echo instead and will report a malformed answer;
- a tool that offers Claude tools (`mini-agent`) gets a text answer and no tool call, so
  its loop ends after one step.

## What is passed on, and what is not

The gateway reads `model`, `max_tokens`, `messages`, `system` and `stream` from the body.

| | |
|---|---|
| **Passed to the Anthropic provider unchanged** | Every other body field: `tools`, `tool_choice`, `thinking`, `output_config`, `metadata`, `stop_sequences`, content blocks of any type (images, documents, `tool_result`, `cache_control` markers), mid-conversation `system` messages. The gateway does not check them; the upstream does, and its `400` comes back as a `400`. They are sent as body fields and as nothing else: a field named `extra_body`, `extra_headers`, `extra_query` or `timeout` is not read as an option of the gateway's SDK call, so it cannot change the model, the token cap, the headers or the URL of the upstream request. |
| **Refused** | `fallbacks`, with a `400`. It names other models to answer the request; only `GATEWAY_REFUSAL_FALLBACK` sets it. |
| **Not checked** | A model named anywhere but in the body's top-level `model`, such as a tool definition that carries a `model` of its own. Allow-lists cover the top-level `model` only. |
| **Returned unchanged** | The answer's content blocks (`thinking`, `text`, `tool_use` and any other type), `stop_reason`, `stop_sequence`, the upstream's `usage` object and every other field of the message, such as `stop_details` and `container`. In a stream, every event as the upstream sent it, except `ping`: the gateway sends its own. |
| **Replaced** | The message `id`: it is `msg_` plus the gateway's request ID. |
| **Not passed on** | The caller's `anthropic-version` and `anthropic-beta` headers. The gateway's SDK sets its own version, so features that need a beta header are refused by the upstream. `client.beta.messages` requests reach the same endpoint and are treated as ordinary ones. |
| **Not added** | `GATEWAY_EFFORT`. It applies to `POST /v1/chat` only; a Messages request says what it wants itself. `GATEWAY_REFUSAL_FALLBACK` does apply. |
| **Not served** | Everything but `POST /v1/messages`: token counting, batches, files and the models list answer `404`, in FastAPI's `{"detail":"Not Found"}` shape. |

## What the gateway adds

- **Limits and budgets** exactly as on `POST /v1/chat`: one rate-limit token per request,
  model allow-lists, monthly token budgets. Prompt-cache reads and writes
  (`cache_read_input_tokens`, `cache_creation_input_tokens`) are counted as input tokens.
- **The response cache.** An identical request (same body, same client) inside
  `GATEWAY_CACHE_TTL_SECONDS` is answered from memory at no cost, with `X-Cache: HIT`.
  Only complete answers (`end_turn`, `stop_sequence`) are stored, so replies that call a
  tool never are. An answer with a `container` is not stored either: it names a sandbox
  with the files of one conversation, which the upstream deletes after a while. Send the header `X-Gateway-Cache: bypass` to skip it for one request
  (`extra_headers={"X-Gateway-Cache": "bypass"}` in the SDK), or set
  `GATEWAY_CACHE_TTL_SECONDS=0` to turn it off.
- **Errors in the Messages shape**, so the SDK raises its usual exception classes:
  `AuthenticationError` for a bad key, `RateLimitError` for a limit, and so on. The
  [integration page](integration.md#errors) has the table.

## Streaming

With `stream=True` (or the SDK's `messages.stream(...)`) the reply arrives as server-sent
events while it is written. These are the rules:

- **Billing.** A streamed reply is counted against the budget from its final usage event,
  when `message_stop` arrives. The budget is checked before the stream starts and a
  stream is never cut short by it: the request that crosses the line finishes, and the
  next one is refused with `429`. A client with a budget may have 40 unfinished streams at
  a time. Further ones wait for one of them to end, and the budget is checked after the
  wait. Clients without a budget, and cache hits, never wait.
- **Silence.** When nothing has been sent for 15 seconds, because the model is thinking
  or a tool runs at the upstream, the gateway sends a `ping` event, so that proxies and
  clients with an idle limit of 30 or 60 seconds do not give up. The SDK skips such events.
  Before the first event nothing can be sent, because the status of the answer is not
  known yet. That wait is usually short, but it can be long when the upstream is slow to
  accept the call, when a client with a budget waits for its turn, and with a provider
  that cannot stream. A client or a proxy needs a limit that is longer than that.
- **Hanging up.** When the client disconnects, before the first event or later, the gateway
  cancels the upstream call and still records a usage row for what had been used. "Used"
  is what the upstream had reported by then: before the first event that is nothing, and
  no row is written. The Anthropic API reports input tokens at the start and the full
  output count only at the end, so an abandoned stream is billed its input tokens and
  whatever output count had arrived, which is usually less than was generated. A request
  without `"stream": true` is not cancelled: it runs to its end and is billed in full.
- **Caching.** A streamed reply is stored only when it completes, and only when the
  gateway understood every event in it. A cache hit on a streaming request is replayed as
  a complete, well-formed event stream: the same blocks, one delta for the text, one
  for each citation and one for the input of each tool call, arriving at once. Streamed and
  non-streamed requests share entries.
- **Failures.** If the upstream refuses the call before the reply starts, the answer is a
  normal HTTP error. If it fails afterwards, the stream ends with an `error` event (the
  SDK raises `APIStatusError`), the HTTP status stays `200`, and the reply is billed like
  an abandoned one and not cached.
- **Identical streams are not merged.** Identical non-streaming requests that arrive
  together share one upstream call if its answer can be cached; identical streaming requests that arrive together
  each make their own.
- **A provider without streaming** (a custom one written for 0.3.0) still answers a
  streaming request: the whole reply is fetched, then sent as one burst of events.

## Things to know

- **Retries.** The SDK retries `429` and `5xx` answers twice by default and waits as long
  as `retry-after` says. The gateway's rate-limit `429` carries a wait of a few seconds.
  A spent budget would mean waiting until next month, so that `429` carries
  `x-should-retry: false` and the SDK raises `RateLimitError` at once.
- **Long replies.** A non-streaming request has to finish within
  `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` (60 by default). Stream long replies, or raise it.
- **Body size.** Requests over `GATEWAY_MAX_BODY_BYTES` (1 MiB by default) get `413`.
  Raise it for images, documents or long agent transcripts. To let the client finish
  sending and see that answer, the gateway reads on and throws the rest away, up to 32 MiB
  or 15 seconds. A body larger or slower than that can look like a dropped connection.
  Other requests that are refused before their body was read, such as a `401`, are
  treated the same way.
- **`max_tokens`** is required, as in the Messages API, and may be 1 to 128,000.
