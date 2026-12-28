"""FastAPI application factory and HTTP endpoints."""

from __future__ import annotations

import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response

from . import __version__
from .auth import KeyAuthenticator, extract_key
from .cache import TTLCache, request_hash
from .config import Settings
from .logging_setup import configure_logging
from .middleware import request_context_middleware
from .providers import Provider, ProviderError, ProviderMessage, ProviderRequest, build_provider
from .providers.base import ProviderResult
from .ratelimit import TokenBucketLimiter
from .schemas import ChatRequest, ChatResponse, ModelUsage, Usage, UsageResponse
from .usage import UsageStore

# Only complete answers are worth replaying; truncated or refused ones are not.
_CACHEABLE_FINISH_REASONS = frozenset({"end_turn", "stop_sequence"})


def create_app(
    settings: Settings | None = None,
    *,
    provider: Provider | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """Build a gateway application.

    Args:
        settings: Configuration; read from the environment when omitted.
        provider: Backend to use instead of the one named in ``settings``.
        clock: Monotonic time source shared by the rate limiter and the cache,
            injectable so tests can move time forward deterministically.
    """
    settings = settings or Settings.from_env()
    logger = configure_logging(settings.log_level)
    backend = provider if provider is not None else build_provider(settings)
    authenticator = KeyAuthenticator(settings.api_keys)
    limiter = TokenBucketLimiter(
        settings.rate_limit_capacity, settings.rate_limit_refill_per_sec, clock=clock
    )
    cache: TTLCache[ProviderResult] = TTLCache(
        settings.cache_ttl_seconds, settings.cache_max_entries, clock=clock
    )
    usage_store = UsageStore(settings.db_path)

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
    app.middleware("http")(request_context_middleware)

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

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness probe. Unauthenticated and free of side effects."""
        return {"status": "ok", "provider": backend.name, "version": __version__}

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
            headers = {}
            if math.isfinite(decision.retry_after):
                headers["Retry-After"] = str(max(1, math.ceil(decision.retry_after)))
            raise HTTPException(status_code=429, detail="Rate limit exceeded", headers=headers)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)

        provider_request = ProviderRequest(
            messages=tuple(ProviderMessage(m.role, m.content) for m in body.messages),
            max_tokens=body.max_tokens or settings.default_max_tokens,
        )
        cache_key = request_hash(backend.name, backend.model, provider_request)

        result = cache.get(cache_key) if body.cache else None
        cached = result is not None
        if result is None:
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

    @app.get("/v1/usage", response_model=UsageResponse)
    def usage(client: str = Depends(require_client)) -> UsageResponse:
        """Return accumulated usage for the calling key only."""
        rows = usage_store.totals(client)
        return UsageResponse(
            client=client,
            requests=sum(r.requests for r in rows),
            cache_hits=sum(r.cache_hits for r in rows),
            input_tokens=sum(r.input_tokens for r in rows),
            output_tokens=sum(r.output_tokens for r in rows),
            by_model=[ModelUsage(**vars(r)) for r in rows],
        )

    return app
