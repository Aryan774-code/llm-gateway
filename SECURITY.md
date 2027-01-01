# Security

## Reporting a problem

Please report security problems privately, not in a public issue. On the repository page
open **Security → Report a vulnerability** (GitHub's private vulnerability reporting):
<https://github.com/Aryan774-code/llm-gateway/security/advisories/new>

Say which version you used (`llm-gateway --version`), what you did and what happened. A
small reproduction against the mock provider is ideal. Please do not include real API
keys or real prompts.

This is a personal learning and portfolio project with one maintainer. There is no
guaranteed response time and no bounty. Only the latest release gets fixes.

## What the gateway protects against

- **The provider key stays in one process.** Clients hold gateway keys, never the
  provider's. Upstream error bodies are not passed on to callers.
- **Key checks are constant-time.** Presented keys are hashed and compared against every
  configured key with `hmac.compare_digest`.
- **Key guessing is rate limited** per source address (10 bad keys a minute by default).
  Keys are looked at one at a time, so a burst cannot exceed the limit.
- **`X-Forwarded-For` is not believed** unless the connection comes from an address in
  `GATEWAY_TRUSTED_PROXIES`, and then only the entry that proxy added.
- **Clients are separated.** Usage is reported per key, and cached answers are per client
  by default, so one client cannot learn from `X-Cache` what another one asked.
- **Request bodies are bounded** (`413` over 1 MiB by default), and validation errors do
  not echo the input. The rest of a refused body is thrown away as it arrives, for at most
  32 MiB or 15 seconds.
- **Logs and metrics carry no prompts, answers or keys.** Request IDs supplied by callers
  are restricted to a safe alphabet. Metric labels come from fixed sets.
- **Nothing is open by default except `/healthz`.** `/metrics` needs its own token;
  `/docs` and the OpenAPI schema are off until enabled.
- **The Docker image runs as an unprivileged user** on a base image pinned by digest.

## What it does not protect against

- **No TLS.** Keys and prompts cross the network in the clear unless a reverse proxy
  terminates HTTPS in front of the gateway. Do not expose the port directly.
- **Keys are static and held in memory in plain form.** There is no rotation, expiry or
  revocation short of changing `GATEWAY_API_KEYS` and restarting. Anyone who can read the
  process environment can read every key.
- **The usage database is not encrypted** and holds client names, models, token counts
  and times (no prompts). Protect the file with file-system permissions.
- **Budgets are a brake, not a cap.** Concurrent requests can overshoot one; see the
  reference.
- **Limits are per process.** Several workers or replicas each have their own rate
  limits, lock-outs and cache.
- **It is not a denial-of-service shield.** Anyone who can reach the port can make it read
  up to `GATEWAY_MAX_BODY_BYTES` per request before the key is checked, or receive and
  throw away up to 32 MiB of a body it has refused, and the
  failed-login table forgets the least recently seen of more than 10,000 addresses.
- **A wrongly configured `GATEWAY_TRUSTED_PROXIES` defeats the failed-login limit.** If a
  listed address can be used by untrusted parties, or the proxy forwards the client's
  header unchanged, callers can pick their own source address.
- **Prompt content is not inspected.** There is no filtering, redaction or injection
  defence; requests are forwarded as they are.
- **The Anthropic provider has not been run against the live API**, and the project has
  had no independent security review.
