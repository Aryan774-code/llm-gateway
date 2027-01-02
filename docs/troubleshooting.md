# Troubleshooting

The problems a new user is most likely to meet, by what you see.

## At start-up

**`llm-gateway: command not found`**
The virtual environment is not active, or the package is not installed in it. Activate it
(`source .venv/bin/activate`, or `.venv\Scripts\activate` on Windows) and run
`pip install -e ".[dev]"`. `python -m llm_gateway` works wherever the package is importable.

**`llm-gateway: configuration error: ...` and exit code 2**
A setting has a value the gateway cannot use. The line names the variable. Common ones:

| Message | Fix |
|---|---|
| `GATEWAY_LOG_LEVEL must be one of DEBUG, INFO, ...` | Use one of the listed levels. |
| `GATEWAY_RATE_LIMIT_CAPACITY must be a finite number, got 'nan'` | Numbers must be finite; counts must be whole. |
| `GATEWAY_API_KEYS has a duplicate client name` / `the same secret` | Every name and every secret must be unique. |
| `GATEWAY_KEY_MODELS names clients missing from GATEWAY_API_KEYS: 'nobody'` | The name before the colon must match a name in `GATEWAY_API_KEYS`. |
| `GATEWAY_TRUSTED_PROXIES entries must be IP addresses or networks` | Host names are not accepted. Use `10.0.0.5` or `10.0.0.0/24`; a network must not have host bits set (`10.0.0.5/24` is refused). |
| `GATEWAY_DB_PATH: cannot open the usage database '...'` | The folder does not exist or is not writable. Create it, or point the variable somewhere else. |
| `ANTHROPIC_API_KEY must be set when GATEWAY_PROVIDER=anthropic` | Export your key, or go back to `GATEWAY_PROVIDER=mock`. |
| `The 'anthropic' package is not installed` | `pip install -e ".[anthropic]"` from the clone. |
| `... is not valid UTF-8` / `contains a NUL character` | The variable holds bytes that are not text. Check how it was exported. |

**`[Errno 98] address already in use`** (Windows: `[WinError 10048]`)
Another process has the port. Pick another with `--port`, or stop the other process.

**`startup.no_api_keys_configured` in the log**
`GATEWAY_API_KEYS` is empty in the environment the gateway was started from, so every
`/v1` request will get `401`. The gateway does not read `.env` files; export the variable
in the same shell, or load the file with your process manager.

## Answers you did not expect

**`401 Missing or invalid API key`**
Send the secret, not the client name: for `GATEWAY_API_KEYS="demo:demo-secret-123"` the
header is `Authorization: Bearer demo-secret-123`. `X-API-Key: demo-secret-123` works too.

**`429 Too many failed authentication attempts`, even with the right key**
The address sent too many bad keys (10 a minute by default) and is locked out until the
`Retry-After` time has passed; restarting the gateway also clears it. If this happens to
all your callers at once, they are probably behind a reverse proxy and share its address:
see [Failed logins and reverse proxies](reference.md#failed-logins-and-reverse-proxies).

**`X-Forwarded-For` is ignored behind my proxy**
It is ignored unless the proxy's address is in `GATEWAY_TRUSTED_PROXIES`. Up to 0.2.0,
uvicorn believed the header from `127.0.0.1` by itself; from 0.3.0 you must list
`127.0.0.1` (or `::1`) if your proxy runs on the same machine.

**`429 Rate limit exceeded`**
The key's bucket is empty. Wait for `Retry-After`, or raise
`GATEWAY_RATE_LIMIT_CAPACITY` and `GATEWAY_RATE_LIMIT_REFILL_PER_SEC`. Cache hits spend a
token too.

**`429 Monthly token budget exceeded`**
The key has used its `GATEWAY_KEY_MONTHLY_TOKENS` for this UTC month. `GET /v1/usage` shows
`budget.used_tokens` and `budget.resets_at`. Cached answers are still served.

**`403 Model '...' is not offered by this gateway`**
Add the model to `GATEWAY_MODELS`. With the mock provider the default model is `mock-1`,
whatever `GATEWAY_MODEL` says.

**`422` for a body that looks right**
Read `loc` in the answer: it is the path to the field. Usual causes are an unknown field
(`temperature`, `stream`), an empty `content`, or shell quoting that broke the JSON. In
PowerShell and `cmd.exe` single quotes do not protect double quotes the way they do in
bash; put the body in a file and use `curl -d @body.json`.

**The Anthropic SDK raises `PermissionDeniedError` for a model name**
The gateway only answers for models it offers. Add the name the program asks for to
`GATEWAY_MODELS`. With the mock provider any listed name is answered by the mock.

**The Anthropic SDK seems to hang on a `429`**
It waits as long as `retry-after` says, then retries (twice by default). A rate-limit
refusal means a wait of a few seconds. Pass `max_retries=0` to see the error at once.

**The gateway calls itself, or answers `502`/`503` with the `anthropic` provider**
`ANTHROPIC_BASE_URL` is set in the gateway's own environment, so its upstream calls go to
that address. Unset it there; set it only for the programs that call the gateway.

**A streamed reply arrives all at once**
Either it was a cache hit (`X-Cache: HIT`; send `X-Gateway-Cache: bypass`), or a proxy in
between is buffering. The gateway sends `X-Accel-Buffering: no` and `Cache-Control:
no-cache`; check the proxy's own buffering setting.

**A stream is cut off while the model is thinking**
Something between the gateway and the client closes connections that are silent. The
gateway sends a `ping` event every 15 seconds once the reply has started (from 0.4.5 on),
so a limit of 30 seconds is enough there. Before the first event it cannot send anything;
if the connection is cut then, raise the limit of the proxy or the client.

**`413 Request body is larger than ... bytes`**
Raise `GATEWAY_MAX_BODY_BYTES`. For a body of more than 32 MiB, or one that takes more than
15 seconds to send, the client may report a connection error instead of the `413`; the
access log of the gateway shows the `413` in any case. The same goes for a large body sent
with a wrong key (`401`) or to a wrong path (`404`).

**A stream takes long to start, and the client has a monthly budget**
Such a client may have 40 unfinished streams. Further ones wait until one of them ends.

**`404` on `/docs`**
The interactive documentation is off by default. Set `GATEWAY_DOCS=1`.

**`401` on `/metrics` with a client key**
`/metrics` takes `GATEWAY_METRICS_TOKEN`, not a client key, and stays closed until one is set.

**The same prompt is not served from the cache**
Entries live for `GATEWAY_CACHE_TTL_SECONDS` (60 by default) and are per client unless
`GATEWAY_CACHE_SCOPE=shared`. A different `max_tokens` or `model` is a different request,
and truncated answers (`finish_reason: "max_tokens"`) are never cached. Nor are answers
with a `container`, which come from the code execution tool.

**`500 Internal server error`**
Look for the response's `request_id` in the gateway's log; the `request.unhandled_error`
line has the traceback. A full disk or a read-only usage database is the usual cause: a
request fails if its usage row cannot be written.

## Files and upgrades

**`gateway_usage.db-wal` and `gateway_usage.db-shm` appeared**
They belong to the usage database since 0.3.0 and are folded back into it when the
gateway stops. Do not delete them while it runs. See
[Usage database](reference.md#usage-database).

**Windows: "the process cannot access the file" when deleting the database**
The gateway holds the file open while it runs. Stop it first.

**Usage totals are zero after a restart**
`GATEWAY_DB_PATH` is relative to the folder the gateway was started from. Start it from
the same folder, or use an absolute path. In Docker, mount a volume on `/data`.

**The tests skip one file**
`tests/test_anthropic_sdk_errors.py` needs the optional SDK: `pip install -e ".[dev,anthropic]"`.
