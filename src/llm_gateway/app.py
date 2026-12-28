"""FastAPI application factory and HTTP endpoints."""

from __future__ import annotations

import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .auth import KeyAuthenticator, extract_key
from .cache import TTLCache, request_hash
from .config import Settings
from .logging_setup import configure_logging
from .metrics import CONTENT_TYPE, GatewayMetrics
from .middleware import request_context_middleware
from .providers import Provider, ProviderError, ProviderMessage, ProviderRequest, build_provider
from .providers.base import ProviderResult
from .ratelimit import TokenBucketLimiter
from .schemas import BudgetStatus, ChatRequest, ChatResponse, ModelUsage, Usage, UsageResponse
from .usage import UsageStore, month_bounds

# Only complete answers are worth replaying; truncated or refused ones are not.
_CACHEABLE_FINISH_REASONS = frozenset({"end_turn", "stop_sequence"})


def _json_safe(value: Any) -> Any:
    """Replace what strict JSON cannot carry: lone surrogates and non-finite floats.

    Python's JSON parser accepts both in a request body, and validation errors
    echo the offending input back.
    """
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {_json_safe(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


async def _validation_error_handler(_: Request, exc: Exception) -> JSONResponse:
    """FastAPI's default 422 body, made safe to serialise."""
    assert isinstance(exc, RequestValidationError)
    detail = _json_safe(jsonable_encoder(exc.errors()))
    return JSONResponse(status_code=422, content={"detail": detail})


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
    usage_store = UsageStore(settings.db_path, clock=wall_clock)

    if len(authenticator) == 0:
        logger.warning("startup.no_api_keys_configured")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "startup", extra={"provider": backend.name, "model": backend.model}
        )
        yield
        usage_store.close()

    app = FastAPI(title="llm-gateway", version=__version__, lifespan=lifespan)
    app.state.metrics = metrics
    app.middleware("http")(request_context_middleware)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)

    def require_client(
        request: Request,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> str:
        """Authenticate the caller and return its configured client name."""
        client = authenticator.authenticate(extract_key(authorization, x_api_key))
        if client is None:
            raise HTTPException(
                status_code=401,
                detail="Missing or invalid API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.client = client
        return client

    def require_allowed_model(client: str) -> None:
        """Refuse clients whose allow-list does not include the configured model."""
        allowed = settings.key_models.get(client)
        if allowed is not None and backend.model not in allowed:
            logger.warning(
                "chat.model_not_allowed", extra={"client": client, "model": backend.model}
            )
            raise HTTPException(
                status_code=403,
                detail=f"API key is not allowed to use model {backend.model!r}",
            )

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
                headers={"Retry-After": str(max(1, math.ceil(end - now)))},
            )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness probe. Unauthenticated and free of side effects."""
        return {"status": "ok", "provider": backend.name, "version": __version__}

    @app.get("/metrics")
    def metrics_endpoint(authorization: str | None = Header(default=None)) -> Response:
        """Gateway-wide metrics for Prometheus. Needs ``GATEWAY_METRICS_TOKEN``."""
        if metrics_authenticator.authenticate(extract_key(authorization, None)) is None:
            raise HTTPException(
                status_code=401,
                detail="Missing or invalid metrics token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return Response(metrics.render(), headers={"Content-Type": CONTENT_TYPE})

    @app.post("/v1/chat", response_model=ChatResponse)
    def chat(
        body: ChatRequest,
        request: Request,
        response: Response,
        client: str = Depends(require_client),
    ) -> ChatResponse:
        """Answer a chat request through the configured provider."""
        request_id: str = request.state.request_id

        decision = limiter.check(client)
        if not decision.allowed:
            metrics.rate_limited.inc()
            headers = {}
            if math.isfinite(decision.retry_after):
                headers["Retry-After"] = str(max(1, math.ceil(decision.retry_after)))
            raise HTTPException(status_code=429, detail="Rate limit exceeded", headers=headers)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        require_allowed_model(client)

        provider_request = ProviderRequest(
            messages=tuple(ProviderMessage(m.role, m.content) for m in body.messages),
            max_tokens=body.max_tokens or settings.default_max_tokens,
        )
        cache_key = request_hash(
            backend.name,
            backend.model,
            provider_request,
            client=client if settings.cache_scope == "client" else None,
        )

        result = cache.get(cache_key) if body.cache else None
        cached = result is not None
        if body.cache:
            metrics.cache_lookups.inc("hit" if cached else "miss")
        if result is None:
            # Checked only when tokens are about to be spent: cache hits are free.
            require_budget(client)
            try:
                result = backend.complete(provider_request)
            except ProviderError as exc:
                logger.warning(
                    "chat.provider_error",
                    extra={"client": client, "status": exc.status_code, "error": exc.message},
                )
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
            if body.cache and result.finish_reason in _CACHEABLE_FINISH_REASONS:
                cache.set(cache_key, result)

        # A cache hit costs nothing upstream, so it is recorded with zero tokens.
        billed_input = 0 if cached else result.input_tokens
        billed_output = 0 if cached else result.output_tokens
        usage_store.record(
            request_id=request_id,
            client=client,
            provider=backend.name,
            model=result.model,
            input_tokens=billed_input,
            output_tokens=billed_output,
            cached=cached,
        )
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

    @app.get("/v1/usage", response_model=UsageResponse, response_model_exclude_none=True)
    def usage(client: str = Depends(require_client)) -> UsageResponse:
        """Return accumulated usage for the calling key only."""
        rows = usage_store.totals(client)
        budget: BudgetStatus | None = None
        monthly_tokens = settings.key_monthly_tokens.get(client)
        if monthly_tokens is not None:
            start, end = month_bounds(wall_clock())
            budget = BudgetStatus(
                monthly_tokens=monthly_tokens,
                used_tokens=usage_store.tokens_between(client, start, end),
                resets_at=datetime.fromtimestamp(end, tz=timezone.utc).isoformat(),
            )
        return UsageResponse(
            client=client,
            requests=sum(r.requests for r in rows),
            cache_hits=sum(r.cache_hits for r in rows),
            input_tokens=sum(r.input_tokens for r in rows),
            output_tokens=sum(r.output_tokens for r in rows),
            by_model=[ModelUsage(**vars(r)) for r in rows],
            budget=budget,
        )

    return app
