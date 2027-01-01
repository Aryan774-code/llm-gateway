# Tutorial: five minutes with the mock provider

This walk-through needs nothing but the installed package and `curl`. It uses the built-in
mock provider, so there is no account, no API key and no network call. Every block of
output below was captured from a real run on `127.0.0.1`; the `date`, `server` and
`content-length` response headers are left out, and your request IDs will differ.

`tests/test_docs.py` replays every `$ curl` command on this page against the application
and compares the answers, so the page cannot drift from the code.

## 1. Start the gateway

Install as described in the [README](../README.md#install), then, in one terminal:

```bash
export GATEWAY_API_KEYS="demo:demo-secret-123"
export GATEWAY_RATE_LIMIT_CAPACITY="4"
export GATEWAY_RATE_LIMIT_REFILL_PER_SEC="0.1"
export GATEWAY_MODELS="mock-2"
export GATEWAY_PRICES="mock-1:2|10"
export GATEWAY_METRICS_TOKEN="scrape-secret"
export GATEWAY_AUTH_FAILURE_LIMIT="2"
llm-gateway --port 8765
```

In PowerShell, write each line as `$env:GATEWAY_API_KEYS = "demo:demo-secret-123"`.

The settings mean: one client called `demo`; a bucket of 4 requests that refills one
every 10 seconds; a second model, `mock-2`, that callers may ask for; a price for
`mock-1`; a token for `/metrics`; and a lock-out after 2 bad keys. All of them are
described in the [reference](reference.md).

The gateway logs one JSON object per line and creates `gateway_usage.db` in the current
folder. In a second terminal:

```
$ llm-gateway --version
llm-gateway 0.4.3
```

```
$ curl -s -i http://127.0.0.1:8765/healthz
HTTP/1.1 200 OK
content-type: application/json
x-request-id: a16ac631a734490c99bfadf48055b7cd

{"status":"ok","provider":"mock","version":"0.4.3","schema_version":1}
```

## 2. Send a chat request

Without a key the answer is `401`, whatever the body says:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer
content-type: application/json
x-request-id: 3bef436ba7304d50a42c2551f563bdd2

{"detail":"Missing or invalid API key"}
```

With the key, the mock provider echoes the last user message. `x-ratelimit-remaining`
shows 3 of the 4 tokens left:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
content-type: application/json
x-ratelimit-remaining: 3
x-cache: MISS
x-request-id: cb5109180c5f4dfcac46a28542d03efc

{"id":"cb5109180c5f4dfcac46a28542d03efc","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":false,"schema_version":1}
```

## 3. See the cache work

The same request again is answered from the cache. It still spends a rate-limit token,
but the provider is not called and no tokens are billed:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"What is a token bucket?"}]}'
HTTP/1.1 200 OK
content-type: application/json
x-ratelimit-remaining: 2
x-cache: HIT
x-request-id: dd027222128442378b4c04a708c6f7b7

{"id":"dd027222128442378b4c04a708c6f7b7","provider":"mock","model":"mock-1","content":"[mock] You said: What is a token bucket?","finish_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":8},"cached":true,"schema_version":1}
```

## 4. Ask for a model

`mock-2` is on the operator's list (`GATEWAY_MODELS`), so it is accepted:

```
$ curl -s -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"hi"}],"model":"mock-2"}'
{"id":"b28b3170e6964f808db64ea7a8614df3","provider":"mock","model":"mock-2","content":"[mock] You said: hi","finish_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":4},"cached":false,"schema_version":1}
```

A model that is not on the list is refused with `403`, and the provider is not called:

```
$ curl -s -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"hi"}],"model":"gpt-9"}'
{"detail":"Model 'gpt-9' is not offered by this gateway"}
```

## 5. Make a mistake

An invalid body gets `422`. The answer names the field but does not repeat what was sent:

```
$ curl -s -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"robot","content":"hi"}]}'
{"detail":[{"type":"literal_error","loc":["body","messages",0,"role"],"msg":"Input should be 'system', 'user' or 'assistant'"}]}
```

## 6. Run out of rate limit

Four requests have now spent a token each: the two in steps 2 and 3 and the two in step 4
(a refused model still counts; the invalid body in step 5 did not). The fifth finds the
bucket empty:

```
$ curl -s -i -X POST http://127.0.0.1:8765/v1/chat -H "Authorization: Bearer demo-secret-123" -d '{"messages":[{"role":"user","content":"one more"}]}'
HTTP/1.1 429 Too Many Requests
retry-after: 10
content-type: application/json
x-request-id: c902c02fa46748cb9e7216a58c43bdab

{"detail":"Rate limit exceeded"}
```

## 7. Read your usage

Three requests were answered. One was a cache hit and cost nothing. Only `mock-1` has a
price, so `mock-2` is listed under `unpriced_models`:

```
$ curl -s http://127.0.0.1:8765/v1/usage -H "Authorization: Bearer demo-secret-123"
{"client":"demo","requests":3,"cache_hits":1,"input_tokens":6,"output_tokens":12,"by_model":[{"provider":"mock","model":"mock-1","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8,"estimated_cost":0.00009},{"provider":"mock","model":"mock-2","requests":1,"cache_hits":0,"input_tokens":1,"output_tokens":4}],"estimated_cost":0.00009,"unpriced_models":["mock-2"],"schema_version":1}
```

`since` limits the totals to a window:

```
$ curl -s "http://127.0.0.1:8765/v1/usage?since=2026-12-01" -H "Authorization: Bearer demo-secret-123"
{"client":"demo","requests":3,"cache_hits":1,"input_tokens":6,"output_tokens":12,"by_model":[{"provider":"mock","model":"mock-1","requests":2,"cache_hits":1,"input_tokens":5,"output_tokens":8,"estimated_cost":0.00009},{"provider":"mock","model":"mock-2","requests":1,"cache_hits":0,"input_tokens":1,"output_tokens":4}],"since":"2026-12-01T00:00:00+00:00","estimated_cost":0.00009,"unpriced_models":["mock-2"],"schema_version":1}
```

## 8. Scrape the metrics

`/metrics` has its own token, because the figures cover every client. The duration
histogram is filtered out here to keep the output short:

```
$ curl -s http://127.0.0.1:8765/metrics -H "Authorization: Bearer scrape-secret" | grep -E '^gateway_(http_requests|cache|rate_limited|auth|tokens)'
gateway_http_requests_total{route="/healthz",status="200"} 1
gateway_http_requests_total{route="/v1/chat",status="200"} 3
gateway_http_requests_total{route="/v1/chat",status="401"} 1
gateway_http_requests_total{route="/v1/chat",status="403"} 1
gateway_http_requests_total{route="/v1/chat",status="422"} 1
gateway_http_requests_total{route="/v1/chat",status="429"} 1
gateway_http_requests_total{route="/v1/usage",status="200"} 2
gateway_cache_requests_total{result="hit"} 1
gateway_cache_requests_total{result="miss"} 2
gateway_rate_limited_total 1
gateway_auth_failures_total{result="invalid_key"} 1
gateway_auth_failures_total{result="locked_out"} 0
gateway_tokens_total{provider="mock",model="mock-1",type="input"} 5
gateway_tokens_total{provider="mock",model="mock-1",type="output"} 8
gateway_tokens_total{provider="mock",model="mock-2",type="input"} 1
gateway_tokens_total{provider="mock",model="mock-2",type="output"} 4
```

## 9. Get locked out

The missing key in step 2 was this address's first bad key. One more uses up the
allowance of 2:

```
$ curl -s -i http://127.0.0.1:8765/v1/usage -H "Authorization: Bearer wrong" -H "X-Forwarded-For: 1.2.3.4"
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer
content-type: application/json
x-request-id: eee14b1b8ca24e4ea71f29c27ab28ad2

{"detail":"Missing or invalid API key"}
```

After that the address gets `429`. Pretending to be somebody else with a made-up
`X-Forwarded-For` does not help, because `GATEWAY_TRUSTED_PROXIES` is empty and the
header is ignored:

```
$ curl -s -i http://127.0.0.1:8765/v1/usage -H "Authorization: Bearer wrong" -H "X-Forwarded-For: 5.6.7.8"
HTTP/1.1 429 Too Many Requests
retry-after: 30
content-type: application/json
x-request-id: 7ff4f662110949e69e803495b701e47f

{"detail":"Too many failed authentication attempts"}
```

While locked out, the correct key is refused too. Wait 30 seconds, or restart the gateway.

## 10. Measure it

Stop the gateway with Ctrl+C. The load script drives the application in-process, with no
server and no network, and checks that the limits hold under concurrency. A short run
(the figures depend on your machine):

```
$ python scripts/loadtest.py --requests 2000 --burst 500
```

It prints requests per second, latency percentiles, the cache hit rate and one `ok` or
`FAIL` line per check, and exits with status 1 if any check fails. See
[Load test](reference.md#load-test-script) for what it measures.

## 11. Use it from the Anthropic SDK

Start the gateway again. `POST /v1/messages` speaks the Anthropic Messages API, so the
official SDK works against it once it is given the gateway's address and a gateway key.
`mock-1` is the mock provider's model; `pip install -e ".[dev]"` installed the SDK.

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8765", api_key="demo-secret-123")
with client.messages.stream(
    model="mock-1", max_tokens=100, messages=[{"role": "user", "content": "Hello there"}]
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

It prints `[mock] You said: Hello there`, one word at a time. `llm-gateway usage` in
another terminal (with the same `GATEWAY_DB_PATH`) shows the request counted.
[Use it as your Claude base URL](claude-base-url.md) covers the rest.

## Where next

- [Reference](reference.md): every setting, endpoint, status code and command-line option.
- [Integration](integration.md): JSON shapes, exit codes and the Python entry point.
- [Troubleshooting](troubleshooting.md): the errors you are most likely to meet.
- The Anthropic provider and Docker: see the [README](../README.md).
