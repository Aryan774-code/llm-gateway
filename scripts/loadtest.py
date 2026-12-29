"""Load-test the gateway in-process against the mock provider.

No socket is opened and no network call is made: requests go straight into the
ASGI application through ``httpx2.ASGITransport``. The figures therefore show
what the gateway's own code costs (authentication, rate limiting, cache,
SQLite usage rows, metrics, JSON), not what uvicorn or a network would add.

Four phases, each against a fresh application and a fresh SQLite file:

1. throughput: several clients send a mix of new and repeated prompts;
2. rate limit: one client sends far more than its bucket allows;
3. budget: one client with a monthly token budget sends far more than it covers;
4. failed logins: one address sends a burst of bad keys.

Each phase checks its numbers against what the settings promise and the script
exits with status 1 if any check fails.

    python scripts/loadtest.py
    python scripts/loadtest.py --requests 20000 --concurrency 64 --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import random
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio.to_thread
import httpx2

from llm_gateway import __version__
from llm_gateway.app import create_app
from llm_gateway.config import Settings
from llm_gateway.providers import MockProvider, ProviderRequest, ProviderResult

#: Tokens the mock provider reports for one ``prompt()``: 10 words in, 13 out.
TOKENS_PER_REQUEST = 23


class CountingProvider(MockProvider):
    """The mock provider with a thread-safe call count and an optional delay."""

    def __init__(self, delay_seconds: float = 0.0) -> None:
        super().__init__()
        self._delay = delay_seconds
        self._count_lock = threading.Lock()
        self.count = 0

    def complete(self, request: ProviderRequest) -> ProviderResult:
        with self._count_lock:
            self.count += 1
        if self._delay:
            time.sleep(self._delay)
        return super().complete(request)


def prompt(number: int) -> dict[str, object]:
    """A chat body of exactly ten words, different for every ``number``."""
    text = f"load test prompt number {number} with ten words in total"
    return {"messages": [{"role": "user", "content": text}]}


def percentile(sorted_values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile of an already sorted list."""
    if not sorted_values:
        return math.nan
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


async def run_jobs(
    jobs: Sequence[Callable[[], Awaitable[httpx2.Response]]], concurrency: int
) -> tuple[list[httpx2.Response], list[float], float]:
    """Run ``jobs`` with at most ``concurrency`` in flight; return responses, latencies, elapsed."""
    responses: list[httpx2.Response | None] = [None] * len(jobs)
    latencies = [0.0] * len(jobs)
    position = 0

    async def worker() -> None:
        nonlocal position
        while position < len(jobs):
            index = position
            position += 1
            started = time.perf_counter()
            responses[index] = await jobs[index]()
            latencies[index] = time.perf_counter() - started

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    elapsed = time.perf_counter() - started
    return [r for r in responses if r is not None], latencies, elapsed


@asynccontextmanager
async def gateway(settings: Settings, provider: MockProvider) -> AsyncIterator[httpx2.AsyncClient]:
    """An HTTP client wired straight into a fresh application.

    The application's limiters read ``time.perf_counter``, the clock the phases
    time themselves with, so "allowed in this many seconds" can be checked
    exactly. The usage database is closed afterwards so its file can be removed.
    """
    app = create_app(settings, provider=provider, clock=time.perf_counter)  # type: ignore[arg-type]
    transport = httpx2.ASGITransport(app=app, client=("192.0.2.1", 50000))
    try:
        async with httpx2.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
            yield client
    finally:
        app.state.usage_store.close()


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


async def throughput_phase(args: argparse.Namespace, db: str) -> dict[str, Any]:
    keys = {f"client-{n}": f"secret-{n}" for n in range(args.clients)}
    provider = CountingProvider()
    settings = Settings(
        api_keys=keys,
        db_path=db,
        log_level="ERROR",
        rate_limit_capacity=float(args.requests + 1),
        cache_ttl_seconds=3600.0,
        cache_max_entries=args.requests + 1,
    )
    rng = random.Random(args.seed)
    names = list(keys)
    # Half as many distinct prompts per client as it sends requests, so that
    # roughly half of the requests repeat an earlier one.
    distinct_per_client = max(1, args.requests // args.clients // 2)
    plan = [
        (rng.choice(names), rng.randrange(distinct_per_client)) for _ in range(args.requests)
    ]
    async with gateway(settings, provider) as client:
        jobs = [
            lambda name=name, number=number: client.post(  # type: ignore[misc]
                "/v1/chat", json=prompt(number), headers=bearer(keys[name])
            )
            for name, number in plan
        ]
        responses, latencies, elapsed = await run_jobs(jobs, args.concurrency)
        usage = [
            (await client.get("/v1/usage", headers=bearer(secret))).json()
            for secret in keys.values()
        ]
    statuses = Counter(r.status_code for r in responses)
    hits = sum(1 for r in responses if r.headers.get("X-Cache") == "HIT")
    distinct = len(set(plan))
    latencies.sort()
    checks = {
        "every request answered 200": statuses == {200: args.requests},
        "provider called once per distinct request": provider.count == distinct,
        "cache hits = requests - distinct requests": hits == args.requests - distinct,
        "usage rows = requests": sum(u["requests"] for u in usage) == args.requests,
        "usage cache hits = cache hits": sum(u["cache_hits"] for u in usage) == hits,
        "billed tokens = provider calls x tokens per call": sum(
            u["input_tokens"] + u["output_tokens"] for u in usage
        )
        == distinct * TOKENS_PER_REQUEST,
    }
    return {
        "requests": args.requests,
        "clients": args.clients,
        "concurrency": args.concurrency,
        "seconds": round(elapsed, 3),
        "requests_per_second": round(args.requests / elapsed, 1),
        "latency_ms": {
            "p50": round(percentile(latencies, 0.50) * 1000, 2),
            "p90": round(percentile(latencies, 0.90) * 1000, 2),
            "p99": round(percentile(latencies, 0.99) * 1000, 2),
            "max": round(latencies[-1] * 1000, 2),
        },
        "cache_hits": hits,
        "cache_hit_rate": round(hits / args.requests, 4),
        "provider_calls": provider.count,
        "checks": checks,
    }


async def rate_limit_phase(args: argparse.Namespace, db: str) -> dict[str, Any]:
    capacity, refill = 50, 10.0
    burst = max(args.burst, capacity * 2)
    provider = CountingProvider()
    settings = Settings(
        api_keys={"one": "secret-one", "two": "secret-two"},
        db_path=db,
        log_level="ERROR",
        rate_limit_capacity=float(capacity),
        rate_limit_refill_per_sec=refill,
        cache_ttl_seconds=0.0,
    )
    async with gateway(settings, provider) as client:
        jobs = [
            lambda number=number: client.post(  # type: ignore[misc]
                "/v1/chat", json=prompt(number), headers=bearer("secret-one")
            )
            for number in range(burst)
        ]
        responses, _, elapsed = await run_jobs(jobs, args.concurrency)
        provider_calls = provider.count
        other = await client.post("/v1/chat", json=prompt(0), headers=bearer("secret-two"))
    statuses = Counter(r.status_code for r in responses)
    allowed = statuses[200]
    # The most a token bucket may let through in a window of this length.
    ceiling = capacity + refill * elapsed
    refused = [r for r in responses if r.status_code == 429]
    checks = {
        "only 200 and 429 answers": set(statuses) <= {200, 429},
        "at least the burst capacity allowed": allowed >= capacity,
        "never more than capacity + refill x elapsed": allowed <= math.floor(ceiling),
        "provider calls = allowed requests": provider_calls == allowed,
        "every refusal carries Retry-After": all("Retry-After" in r.headers for r in refused),
        "another client is not affected": other.status_code == 200,
    }
    return {
        "capacity": capacity,
        "refill_per_second": refill,
        "requests": burst,
        "concurrency": args.concurrency,
        "seconds": round(elapsed, 3),
        "allowed": allowed,
        "refused_429": statuses[429],
        "ceiling": math.floor(ceiling),
        "checks": checks,
    }


async def budget_phase(args: argparse.Namespace, db: str) -> dict[str, Any]:
    budget = 200 * TOKENS_PER_REQUEST
    burst = max(args.burst, 400)
    threads = int(anyio.to_thread.current_default_thread_limiter().total_tokens)
    in_flight = min(args.concurrency, threads)
    provider = CountingProvider(delay_seconds=args.upstream_delay_ms / 1000)
    settings = Settings(
        api_keys={"capped": "secret-capped"},
        db_path=db,
        log_level="ERROR",
        rate_limit_capacity=float(burst + 10),
        cache_ttl_seconds=0.0,
        key_monthly_tokens={"capped": budget},
    )
    async with gateway(settings, provider) as client:
        jobs = [
            lambda number=number: client.post(  # type: ignore[misc]
                "/v1/chat", json=prompt(number), headers=bearer("secret-capped")
            )
            for number in range(burst)
        ]
        responses, _, elapsed = await run_jobs(jobs, args.concurrency)
        after = await client.post("/v1/chat", json=prompt(-1), headers=bearer("secret-capped"))
        usage = (await client.get("/v1/usage", headers=bearer("secret-capped"))).json()
    statuses = Counter(r.status_code for r in responses)
    allowed = statuses[200]
    used = usage["budget"]["used_tokens"]
    covered = budget // TOKENS_PER_REQUEST
    checks = {
        "only 200 and 429 answers": set(statuses) <= {200, 429},
        "the budget is reached": used >= budget,
        "recorded tokens = allowed requests x tokens per request": used
        == allowed * TOKENS_PER_REQUEST,
        "provider calls = allowed requests": provider.count == allowed,
        # Documented: requests already past the check when the budget fills still run.
        "overshoot is at most the requests in flight": allowed - covered <= in_flight,
        "refused once the burst is over": after.status_code == 429,
    }
    return {
        "budget_tokens": budget,
        "tokens_per_request": TOKENS_PER_REQUEST,
        "requests_the_budget_covers": covered,
        "requests": burst,
        "concurrency": args.concurrency,
        "worker_threads": threads,
        "upstream_delay_ms": args.upstream_delay_ms,
        "seconds": round(elapsed, 3),
        "allowed": allowed,
        "refused_429": statuses[429],
        "used_tokens": used,
        "overshoot_requests": allowed - covered,
        "overshoot_tokens": used - budget,
        "overshoot_ceiling_requests": in_flight,
        "checks": checks,
    }


async def failed_login_phase(args: argparse.Namespace, db: str) -> dict[str, Any]:
    limit, window = 10, 60.0
    burst = max(args.burst, 100)
    settings = Settings(
        api_keys={"real": "secret-real"},
        db_path=db,
        log_level="ERROR",
        auth_failure_limit=limit,
        auth_failure_window_seconds=window,
    )
    async with gateway(settings, CountingProvider()) as client:
        jobs = [
            lambda number=number: client.get(  # type: ignore[misc]
                "/v1/usage", headers=bearer(f"guess-{number}")
            )
            for number in range(burst)
        ]
        responses, _, elapsed = await run_jobs(jobs, args.concurrency)
        real = await client.get("/v1/usage", headers=bearer("secret-real"))
    statuses = Counter(r.status_code for r in responses)
    ceiling = math.floor(limit + limit / window * elapsed)
    checks = {
        "only 401 and 429 answers": set(statuses) <= {401, 429},
        "at least the limit were looked at": statuses[401] >= limit,
        "never more keys looked at than the limit allows": statuses[401] <= ceiling,
        "the address stays locked out, valid key included": real.status_code == 429,
    }
    return {
        "limit": limit,
        "window_seconds": window,
        "bad_keys_sent": burst,
        "concurrency": args.concurrency,
        "seconds": round(elapsed, 3),
        "keys_looked_at_401": statuses[401],
        "refused_429": statuses[429],
        "ceiling": ceiling,
        "checks": checks,
    }


PHASES: dict[str, Callable[[argparse.Namespace, str], Awaitable[dict[str, Any]]]] = {
    "throughput": throughput_phase,
    "rate_limit": rate_limit_phase,
    "budget": budget_phase,
    "failed_logins": failed_login_phase,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Load-test llm-gateway in-process against the mock provider."
    )
    parser.add_argument("--requests", type=int, default=20000, help="throughput requests")
    parser.add_argument("--clients", type=int, default=8, help="gateway keys in the throughput phase")
    parser.add_argument("--concurrency", type=int, default=64, help="requests in flight at once")
    parser.add_argument("--burst", type=int, default=2000, help="requests in each limit phase")
    parser.add_argument(
        "--upstream-delay-ms",
        type=float,
        default=2.0,
        help="pretend provider latency in the budget phase, to make requests overlap",
    )
    parser.add_argument("--seed", type=int, default=1, help="seed for the request mix")
    parser.add_argument(
        "--memory-db", action="store_true", help="use an in-memory database, not a file"
    )
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def render(report: dict[str, Any]) -> str:
    lines = [
        f"llm-gateway {report['version']} load test, in-process, mock provider",
        f"Python {report['python']} on {report['platform']}; database: {report['database']}",
    ]
    for name, phase in report["phases"].items():
        lines.append("")
        lines.append(f"[{name}]")
        for key, value in phase.items():
            if key == "checks":
                continue
            if isinstance(value, dict):
                value = "  ".join(f"{k}={v}" for k, v in value.items())
            lines.append(f"  {key:<28} {value}")
        for check, passed in phase["checks"].items():
            lines.append(f"  {'ok  ' if passed else 'FAIL'} {check}")
    lines.append("")
    lines.append("All checks passed." if report["ok"] else "SOME CHECKS FAILED.")
    return "\n".join(lines)


async def run(args: argparse.Namespace) -> dict[str, Any]:
    phases: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        for name, phase in PHASES.items():
            db = ":memory:" if args.memory_db else str(Path(folder) / f"{name}.db")
            phases[name] = await phase(args, db)
    return {
        "version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "database": "in memory" if args.memory_db else "SQLite file in a temporary folder",
        "phases": phases,
        "ok": all(all(phase["checks"].values()) for phase in phases.values()),
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if min(args.requests, args.clients, args.concurrency, args.burst) < 1:
        print("loadtest: counts must be at least 1", file=sys.stderr)
        return 2
    report = asyncio.run(run(args))
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
