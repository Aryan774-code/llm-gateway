"""FastAPI application factory and HTTP endpoints."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from . import __version__
from .auth import KeyAuthenticator, extract_key
from .cache import KeyedLocks, TTLCache, request_hash
from .config import Settings
from .logging_setup import configure_logging
from .metrics import CONTENT_TYPE, GatewayMetrics
from .middleware import BodyLimitMiddleware, request_context_middleware
from .providers import Provider, ProviderError, ProviderMessage, ProviderRequest, build_provider
from .providers.base import ProviderResult
from .proxy import client_address
from .ratelimit import TokenBucketLimiter
from .schemas import BudgetStatus, ChatRequest, ChatResponse, ModelUsage, Usage, UsageResponse
from .usage import UsageStore, month_bounds

# Only complete answers are worth replaying; truncated or refused ones are not.
_CACHEABLE_FINISH_REASONS = frozenset({"end_turn", "stop_sequence"})

#: How many distinct sources the failed-login limiter remembers at once.
_AUTH_FAILURE_SOURCES = 10_000
_PRUNE_INTERVAL_SECONDS = 3600.0
_SECONDS_PER_DAY = 86_400.0


def _json_safe(value: Any) -> Any:
    """Replace what strict JSON cannot carry: lone surrogates and non-finite floats.

    Error locations can contain caller-supplied field names.
    """
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {_json_safe(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


async def _validation_error_handler(_: Request, exc: Exception) -> JSONResponse:
    """A 422 body with where and why, but without the rejected input.

    FastAPI's default echoes the whole offending value back, which for a chat
    body can be megabytes of somebody's prompt.
    """
    assert isinstance(exc, RequestValidationError)
    detail = [
        {
            "type": str(error.get("type", "value_error")),
            "loc": _json_safe(list(error.get("loc", ()))),
            "msg": _json_safe(str(error.get("msg", "Invalid value"))),
        }
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


def _parse_chat_body(raw: bytes) -> ChatRequest:
    """Validate a ``POST /v1/chat`` body, reporting problems as a 422."""
    try:
        return ChatRequest.model_validate_json(raw)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        raise RequestValidationError(
            [{**error, "loc": ("body", *error["loc"])} for error in errors]
        ) from None


def _parse_since(raw: str) -> datetime:
    """Read an ISO 8601 date or time as an aware UTC moment; no offset means UTC."""
    try:
        moment = datetime.fromisoformat(raw.strip())
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC)
    except (ValueError, OverflowError):
        raise HTTPException(
            status_code=422,
            detail="since must be an ISO 8601 date or time, such as 2026-12-01"
            " or 2026-12-01T09:30:00Z",
        ) from None


def _cost(prices: tuple[float, float], input_tokens: int, output_tokens: int) -> float:
    """Price a token count; ``prices`` are per million input and output tokens."""
    return round((input_tokens * prices[0] + output_tokens * prices[1]) / 1_000_000, 6)


def _retry_after_header(seconds: float | None) -> dict[str, str]:
    if seconds is None or not math.isfinite(seconds):
        return {}
    return {"Retry-After": str(max(1, math.ceil(seconds)))}


def create_app(
    settings: Settings | None = None,
    *,
    provider: Provider | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> FastAPI:
    """Build a gateway application.

    Args:
        settings: Configuration; read from the environment when omitted.
        provider: Backend to use instead of the one named in ``settings``.
        clock: Monotonic time source shared by the rate limiter and the cache,
            injectable so tests can move time forward deterministically.
        wall_clock: Unix time source for usage records and monthly budgets.
    """
    settings = settings or Settings.from_env()
    logger = configure_logging(settings.log_level)
    backend = provider if provider is not None else build_provider(settings)
    authenticator = KeyAuthenticator(settings.api_keys)
    metrics_authenticator = KeyAuthenticator(
        {"metrics": settings.metrics_token} if settings.metrics_token else {}
    )
    metrics = GatewayMetrics()
    limiter = TokenBucketLimiter(
        settings.rate_limit_capacity, settings.rate_limit_refill_per_sec, clock=clock
    )
    cache: TTLCache[ProviderResult] = TTLCache(
        settings.cache_ttl_seconds, settings.cache_max_entries, clock=clock
    )
    in_flight = KeyedLocks()
    # Bad keys are counted per source address. The table is bounded so that a
    # flood of sources cannot grow it without limit.
    auth_failures: TokenBucketLimiter | None = None
    if settings.auth_failure_limit > 0:
        auth_failures = TokenBucketLimiter(
            settings.auth_failure_limit,
            settings.auth_failure_limit / settings.auth_failure_window_seconds,
            clock=clock,
            max_buckets=_AUTH_FAILURE_SOURCES,
        )
    auth_lock = threading.Lock()
    usage_store = UsageStore(settings.db_path, clock=wall_clock)
    prune_lock = threading.Lock()
    next_prune = -math.inf

    if len(authenticator) == 0:
        logger.warning("startup.no_api_keys_configured")

    def prune_usage() -> None:
        """Drop usage rows past the retention period, at most once an hour."""
        nonlocal next_prune
        if settings.usage_retention_days is None:
            return
        now = wall_clock()
        with prune_lock:
            if now < next_prune:
                return
            next_prune = now + _PRUNE_INTERVAL_SECONDS
        removed = usage_store.prune(now - settings.usage_retention_days * _SECONDS_PER_DAY)
        if removed:
            logger.info("usage.pruned", extra={"rows": removed})

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal next_prune
        logger.info(
            "startup", extra={"provider": backend.name, "model": backend.model}
        )
        next_prune = -math.inf
        prune_usage()
        try:
            yield
        finally:
            # The store reopens on next use, so the same app can be started again.
            usage_store.close()

    docs = settings.docs_enabled
    app = FastAPI(
        title="llm-gateway",
        version=__version__,
        lifespan=lifespan,
        # The schema describes the whole API to anyone who can reach the port,
        # so it is opt-in.
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.metrics = metrics
    app.state.usage_store = usage_store
    # Added first so it sits inside the request-context middleware: a 413
    # still gets a request ID, a metric and an access-log line.
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.middleware("http")(request_context_middleware)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)

    def check_key(
        request: Request, checker: KeyAuthenticator, presented: str | None, what: str
    ) -> str:
        """Return the name ``presented`` belongs to, or refuse with 401 or 429.

        Every refused key costs its source address one token. A source with no
        tokens left is refused with ``429`` before its key is even looked at,
        which bounds how fast keys can be guessed.
        """
        if auth_failures is None:
            name = checker.authenticate(presented)
        else:
            source = client_address(
                request.client.host if request.client else None,
                request.headers.getlist("x-forwarded-for"),
                settings.trusted_proxies,
            )
            # One key is looked at at a time. Otherwise a burst of guesses would
            # all pass the "any allowance left?" test before any was counted.
            with auth_lock:
                state = auth_failures.peek(source)
                name = checker.authenticate(presented) if state.allowed else None
                if state.allowed and name is None:
                    auth_failures.check(source)
            if not state.allowed:
                metrics.auth_failures.inc("locked_out")
                logger.warning("auth.locked_out", extra={"source": source})
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed authentication attempts",
                    headers=_retry_after_header(state.retry_after),
                )
        if name is None:
            metrics.auth_failures.inc("invalid_key")
            raise HTTPException(
                status_code=401,
                detail=f"Missing or invalid {what}",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return name

    def require_client(
        request: Request,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> str:
        """Authenticate the caller and return its configured client name."""
        client = check_key(
            request, authenticator, extract_key(authorization, x_api_key), "API key"
        )
        request.state.client = client
        return client

    def resolve_model(client: str, requested: str | None) -> str:
        """Return the model to use, or refuse with 403.

        A request may name the configured model or one from ``GATEWAY_MODELS``.
        Whatever model results must also be on the key's allow-list, if it has one.
        """
        model = requested or backend.model
        if model != backend.model and model not in settings.models:
            logger.warning("chat.model_not_offered", extra={"client": client, "model": model})
            raise HTTPException(
                status_code=403, detail=f"Model {model!r} is not offered by this gateway"
            )
        allowed = settings.key_models.get(client)
        if allowed is not None and model not in allowed:
            logger.warning("chat.model_not_allowed", extra={"client": client, "model": model})
            raise HTTPException(
                status_code=403, detail=f"API key is not allowed to use model {model!r}"
            )
        return model

    def require_budget(client: str) -> None:
        """Refuse clients that have used up their tokens for this UTC month."""
        budget = settings.key_monthly_tokens.get(client)
        if budget is None:
            return
        now = wall_clock()
        start, end = month_bounds(now)
        used = usage_store.tokens_between(client, start, end)
        if used >= budget:
            logger.warning(
                "chat.budget_exceeded",
                extra={"client": client, "used_tokens": used, "monthly_tokens": budget},
            )
            raise HTTPException(
                status_code=429,
                detail="Monthly token budget exceeded",
                headers=_retry_after_header(end - now),
            )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness probe. Unauthenticated and free of side effects."""
        return {"status": "ok", "provider": backend.name, "version": __version__}

    @app.get("/metrics")
    def metrics_endpoint(
        request: Request, authorization: str | None = Header(default=None)
    ) -> Response:
        """Gateway-wide metrics for Prometheus. Needs ``GATEWAY_METRICS_TOKEN``."""
        check_key(
            request, metrics_authenticator, extract_key(authorization, None), "metrics token"
        )
        return Response(metrics.render(), headers={"Content-Type": CONTENT_TYPE})

    def handle_chat(
        body: ChatRequest, request_id: str, client: str, response: Response
    ) -> ChatResponse:
        """Rate limit, then answer from the cache or the provider. Runs in a worker thread."""
        decision = limiter.check(client)
        if not decision.allowed:
            metrics.rate_limited.inc()
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded",
                headers=_retry_after_header(decision.retry_after),
            )
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        model = resolve_model(client, body.model)
        prune_usage()

        provider_request = ProviderRequest(
            messages=tuple(ProviderMessage(m.role, m.content) for m in body.messages),
            max_tokens=body.max_tokens or settings.default_max_tokens,
            model=None if model == backend.model else model,
        )
        cache_key = request_hash(
            backend.name,
            model,
            provider_request,
            client=client if settings.cache_scope == "client" else None,
        )

        def record(result: ProviderResult, *, cached: bool) -> None:
            # A cache hit costs nothing upstream, so it is recorded with zero tokens.
            usage_store.record(
                request_id=request_id,
                client=client,
                provider=backend.name,
                model=result.model,
                input_tokens=0 if cached else result.input_tokens,
                output_tokens=0 if cached else result.output_tokens,
                cached=cached,
            )

        def call_provider() -> ProviderResult:
            # Checked only when tokens are about to be spent: cache hits are free.
            require_budget(client)
            try:
                result = backend.complete(provider_request)
            except ProviderError as exc:
                logger.warning(
                    "chat.provider_error",
                    extra={"client": client, "status": exc.status_code, "error": exc.message},
                )
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=exc.message,
                    headers=_retry_after_header(exc.retry_after),
                ) from exc
            # Recorded before the answer can be cached or returned. If the
            # write fails the request fails, and nothing unbilled is left
            # behind to be replayed for free.
            record(result, cached=False)
            return result

        cached = False
        if body.cache and cache.ttl_seconds > 0:
            # Identical requests queue here, so only the first reaches the
            # provider and the rest are answered from what it cached.
            with in_flight.holding(cache_key):
                hit = cache.get(cache_key)
                cached = hit is not None
                metrics.cache_lookups.inc("hit" if cached else "miss")
                if hit is None:
                    result = call_provider()
                    if result.finish_reason in _CACHEABLE_FINISH_REASONS:
                        cache.set(cache_key, result)
                else:
                    result = hit
            if cached:
                record(result, cached=True)
        else:
            if body.cache:
                metrics.cache_lookups.inc("miss")
            result = call_provider()

        billed_input = 0 if cached else result.input_tokens
        billed_output = 0 if cached else result.output_tokens
        metrics.tokens.inc(backend.name, result.model, "input", amount=billed_input)
        metrics.tokens.inc(backend.name, result.model, "output", amount=billed_output)
        logger.info(
            "chat.completed",
            extra={
                "client": client,
                "provider": backend.name,
                "model": result.model,
                "cached": cached,
                "finish_reason": result.finish_reason,
                "input_tokens": billed_input,
                "output_tokens": billed_output,
            },
        )
        response.headers["X-Cache"] = "HIT" if cached else "MISS"
        return ChatResponse(
            id=request_id,
            provider=backend.name,
            model=result.model,
            content=result.content,
            finish_reason=result.finish_reason,
            usage=Usage(input_tokens=result.input_tokens, output_tokens=result.output_tokens),
            cached=cached,
        )

    @app.post(
        "/v1/chat",
        response_model=ChatResponse,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": ChatRequest.model_json_schema()}},
            }
        },
    )
    async def chat(
        request: Request,
        response: Response,
        client: str = Depends(require_client),
    ) -> ChatResponse:
        """Answer a chat request through the configured provider.

        The body is read and parsed here, not declared as a parameter, so that
        the key is checked first: a caller without a valid key gets ``401``
        whatever it sent.
        """
        body = _parse_chat_body(await request.body())
        return await run_in_threadpool(
            handle_chat, body, request.state.request_id, client, response
        )

    @app.get("/v1/usage", response_model=UsageResponse, response_model_exclude_none=True)
    def usage(
        client: str = Depends(require_client),
        since: str | None = Query(
            default=None,
            max_length=64,
            description="Only count usage from this ISO 8601 date or time onwards (UTC"
            " unless it carries an offset).",
        ),
    ) -> UsageResponse:
        """Return accumulated usage for the calling key only."""
        # Kept as a datetime: turning an early date back from a timestamp fails on Windows.
        window_start = None if since is None else _parse_since(since)
        rows = usage_store.totals(
            client, since=None if window_start is None else window_start.timestamp()
        )
        budget: BudgetStatus | None = None
        monthly_tokens = settings.key_monthly_tokens.get(client)
        if monthly_tokens is not None:
            start, end = month_bounds(wall_clock())
            budget = BudgetStatus(
                monthly_tokens=monthly_tokens,
                used_tokens=usage_store.tokens_between(client, start, end),
                resets_at=datetime.fromtimestamp(end, tz=UTC).isoformat(),
            )
        by_model: list[ModelUsage] = []
        unpriced: set[str] = set()
        total_cost = 0.0
        for row in rows:
            price = settings.prices.get(row.model)
            cost = None if price is None else _cost(price, row.input_tokens, row.output_tokens)
            if cost is None:
                unpriced.add(row.model)
            else:
                total_cost += cost
            by_model.append(ModelUsage(**vars(row), estimated_cost=cost))
        priced = bool(settings.prices)
        return UsageResponse(
            client=client,
            requests=sum(r.requests for r in rows),
            cache_hits=sum(r.cache_hits for r in rows),
            input_tokens=sum(r.input_tokens for r in rows),
            output_tokens=sum(r.output_tokens for r in rows),
            by_model=by_model,
            budget=budget,
            since=None if window_start is None else window_start.isoformat(),
            estimated_cost=round(total_cost, 6) if priced else None,
            unpriced_models=sorted(unpriced) if priced and unpriced else None,
        )

    return app
