"""FastAPI application factory and HTTP endpoints."""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Message, Receive, Scope, Send

from . import __version__
from .auth import KeyAuthenticator, extract_key
from .cache import KeyedLocks, TTLCache, request_hash
from .config import Settings
from .logging_setup import configure_logging
from .messages_api import (
    MessagesRequest,
    StreamAccumulator,
    encode_event,
    error_body,
    error_event,
    message_body,
    passthrough_params,
    replay_events,
    text_messages,
    with_message_id,
)
from .metrics import CONTENT_TYPE, GatewayMetrics
from .middleware import (
    MESSAGES_PATH,
    BodyLimitMiddleware,
    request_context_middleware,
)
from .providers import (
    AsyncProvider,
    Provider,
    ProviderError,
    ProviderMessage,
    ProviderRequest,
    StreamEvent,
    build_provider,
)
from .providers.base import ProviderResult
from .proxy import client_address
from .ratelimit import Places, TokenBucketLimiter
from .schemas import (
    SCHEMA_VERSION,
    BudgetStatus,
    ChatRequest,
    ChatResponse,
    ModelUsage,
    Usage,
    UsageResponse,
)
from .usage import UsageStore, month_bounds

# Only complete answers are worth replaying; truncated or refused ones are not.
_CACHEABLE_FINISH_REASONS = frozenset({"end_turn", "stop_sequence"})

#: How many unfinished streams a client with a token budget may have. Usage is
#: known when a stream ends, so this is what bounds how far a budget is passed.
_STREAMS_PER_BUDGET = 40

#: A stream that has said nothing for this long gets a ``ping``. Proxies and clients
#: often give up on a connection after 30 or 60 seconds without a byte.
_PING_SECONDS = 15.0
_PING = encode_event({"type": "ping"})
#: What the last event of a stream starts with. Nothing is sent after it.
_LAST_EVENTS = (b"event: message_stop\n", b"event: error\n")

#: How many distinct sources the failed-login limiter remembers at once.
_AUTH_FAILURE_SOURCES = 10_000
_PRUNE_INTERVAL_SECONDS = 3600.0
#: Logged and counted for a caller that hung up before its answer began; it is never received.
_CLIENT_CLOSED_REQUEST = 499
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


#: Header a ``POST /v1/messages`` caller sends to skip the response cache.
CACHE_HEADER = "X-Gateway-Cache"
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
#: ``since`` with its ``+`` read as a space, which is what an unescaped ``+``
#: in a query string turns into.
_SPACE_BEFORE_OFFSET = re.compile(r"^(.*T\d{2}(?::?\d{2}){0,2}(?:\.\d+)?) (\d{2}(?::?\d{2})?)$")


def _messages_error(
    request: Request, status: int, message: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """An error on ``POST /v1/messages``, in the Messages API error shape."""
    request_id = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=status, content=error_body(status, message, request_id), headers=headers
    )


async def _http_error_handler(request: Request, exc: Exception) -> Response:
    """Answer in the shape of the API the caller is using."""
    assert isinstance(exc, StarletteHTTPException)
    if request.url.path == MESSAGES_PATH:
        return _messages_error(request, exc.status_code, str(exc.detail), exc.headers)
    return await http_exception_handler(request, exc)


async def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """A 422 body with where and why, but without the rejected input.

    FastAPI's default echoes the whole offending value back, which for a chat
    body can be megabytes of somebody's prompt. On ``POST /v1/messages`` the
    same information is a ``400`` in the Messages API error shape.
    """
    assert isinstance(exc, RequestValidationError)
    if request.url.path == MESSAGES_PATH:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        why = _json_safe(str(first.get("msg", "Invalid value")))
        message = f"{_json_safe(where)}: {why}" if where else why
        return _messages_error(request, 400, message)
    detail = [
        {
            "type": str(error.get("type", "value_error")),
            "loc": _json_safe(list(error.get("loc", ()))),
            "msg": _json_safe(str(error.get("msg", "Invalid value"))),
        }
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


def _body_errors(exc: ValidationError) -> RequestValidationError:
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    return RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in errors])


def _parse_chat_body(raw: bytes) -> ChatRequest:
    """Validate a ``POST /v1/chat`` body, reporting problems as a 422."""
    try:
        return ChatRequest.model_validate_json(raw)
    except ValidationError as exc:
        raise _body_errors(exc) from None


def _parse_messages_body(raw: bytes) -> tuple[MessagesRequest, dict[str, Any]]:
    """Validate a ``POST /v1/messages`` body; return it and the fields to pass on."""
    try:
        body = MessagesRequest.model_validate_json(raw)
    except ValidationError as exc:
        raise _body_errors(exc) from None
    try:
        return body, passthrough_params(raw)
    except ValueError:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body",), "msg": "The body is not valid JSON text"}]
        ) from None


@dataclass(frozen=True)
class _Admitted:
    """A request that passed the rate limit and the model rules."""

    request: ProviderRequest
    cache_key: str
    remaining: int


def _cacheable(result: ProviderResult) -> bool:
    """Whether an answer may be given to somebody else who asks the same.

    One with a ``container`` may not: it names a sandbox of the upstream that
    belongs to this conversation, holds its files and stops existing after a while.
    """
    container = (result.extra or {}).get("container")
    return result.finish_reason in _CACHEABLE_FINISH_REASONS and container is None


class _LiveResponse(StreamingResponse):
    """A stream that is wound up before ``on_end`` is called, however it ends.

    While the provider says nothing, a ``ping`` is sent now and then. That
    happens here, beside the generator and not in it: waiting for the next event
    is never interrupted, and a ping is no part of the reply.
    """

    def __init__(
        self, content: AsyncGenerator[bytes, None], on_end: Callable[[], None], headers: dict[str, str]
    ) -> None:
        super().__init__(content, media_type="text/event-stream", headers=headers)
        self._content = content
        self._on_end = on_end

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        failure: Exception | None = None
        sender = _PingingSender(send)
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(sender.ping_while_silent)
                try:
                    await super().__call__(scope, receive, sender.send)
                except Exception as exc:  # noqa: BLE001 - raised below, where no task group wraps it
                    failure = exc
                group.cancel_scope.cancel()
            if failure is not None:
                raise failure
        finally:
            try:
                # When the client goes away while an event is being sent, the
                # generator is left waiting. Closing it writes its usage row.
                with anyio.CancelScope(shield=True):
                    await self._content.aclose()
            finally:
                self._on_end()


class _PingingSender:
    """Passes the messages of one response on, with a ``ping`` after each long silence."""

    def __init__(self, send: Send) -> None:
        self._send = send
        self._one_at_a_time = anyio.Lock()
        self._last_sent: float | None = None  # unknown until the response has started
        self._ended = False

    async def send(self, message: Message) -> None:
        async with self._one_at_a_time:
            if message.get("body", b"").startswith(_LAST_EVENTS) or (
                message["type"] == "http.response.body" and not message.get("more_body", False)
            ):
                self._ended = True
            await self._send(message)
            self._last_sent = anyio.current_time()

    async def ping_while_silent(self) -> None:
        """Runs beside the response until it is cancelled or the last event is sent."""
        while not self._ended:
            if self._last_sent is None:
                await anyio.sleep(_PING_SECONDS)
                continue
            wait = self._last_sent + _PING_SECONDS - anyio.current_time()
            if wait > 0:
                await anyio.sleep(wait)
                continue
            async with self._one_at_a_time:  # a slow reader may still be taking an event
                if self._ended or self._last_sent + _PING_SECONDS > anyio.current_time():
                    continue
                try:
                    await self._send(
                        {"type": "http.response.body", "body": _PING, "more_body": True}
                    )
                except Exception:  # noqa: BLE001 - the next event finds out that the client has gone
                    return
                self._last_sent = anyio.current_time()


async def _cancel_when_gone(request: Request, scope: anyio.CancelScope) -> None:
    """Cancel ``scope`` once the caller has hung up. The body must have been read."""
    while (await request.receive())["type"] != "http.disconnect":
        pass
    scope.cancel()


async def _place_or_gone(places: Places, request: Request, client: str) -> bool:
    """Take a place for ``client``, waiting if need be; false if the caller hung up first."""
    if places.take(client):
        return True
    taken = False
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(_cancel_when_gone, request, group.cancel_scope)
            await places.wait(client)
            taken = True
            group.cancel_scope.cancel()
    except BaseException:
        if taken:
            places.release(client)
        raise
    return taken


async def _first_or_gone(
    events: AsyncIterator[StreamEvent], request: Request
) -> StreamEvent | None:
    """Wait for the first event of a stream; ``None`` if the caller hung up first.

    An event that arrives at the same moment as the hang-up is returned: it
    carries the tokens the caller is billed for.
    """
    first: StreamEvent | None = None
    failure: Exception | None = None
    async with anyio.create_task_group() as group:
        group.start_soon(_cancel_when_gone, request, group.cancel_scope)
        try:
            first = await anext(events)
        except Exception as exc:  # noqa: BLE001 - raised below, where no task group wraps it
            failure = exc
        group.cancel_scope.cancel()
    if failure is not None:
        raise failure
    return first


def _parse_since(raw: str) -> datetime:
    """Read an ISO 8601 date or time as an aware UTC moment; no offset means UTC."""
    try:
        moment = datetime.fromisoformat(_SPACE_BEFORE_OFFSET.sub(r"\1+\2", raw.strip()))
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
    stream_places = Places(_STREAMS_PER_BUDGET)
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
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)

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
                # The wait is until next month. The Anthropic SDK sleeps for
                # whatever Retry-After says before it tries again, so it is
                # told not to retry this one by itself.
                headers={**_retry_after_header(end - now), "x-should-retry": "false"},
            )

    @app.get("/healthz")
    def healthz() -> dict[str, str | int]:
        """Liveness probe. Unauthenticated and free of side effects."""
        return {
            "status": "ok",
            "provider": backend.name,
            "version": __version__,
            "schema_version": SCHEMA_VERSION,
        }

    @app.get("/metrics")
    def metrics_endpoint(
        request: Request, authorization: str | None = Header(default=None)
    ) -> Response:
        """Gateway-wide metrics for Prometheus. Needs ``GATEWAY_METRICS_TOKEN``."""
        check_key(
            request, metrics_authenticator, extract_key(authorization, None), "metrics token"
        )
        return Response(metrics.render(), headers={"Content-Type": CONTENT_TYPE})

    def admit(
        client: str,
        requested_model: str | None,
        messages: tuple[ProviderMessage, ...],
        max_tokens: int,
        params: Mapping[str, Any] | None = None,
    ) -> _Admitted:
        """Charge the rate limit and work out the model and the cache key."""
        decision = limiter.check(client)
        if not decision.allowed:
            metrics.rate_limited.inc()
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded",
                headers=_retry_after_header(decision.retry_after),
            )
        model = resolve_model(client, requested_model)
        prune_usage()
        provider_request = ProviderRequest(
            messages=messages,
            max_tokens=max_tokens,
            model=None if model == backend.model else model,
            params=params,
        )
        cache_key = request_hash(
            backend.name,
            model,
            provider_request,
            client=client if settings.cache_scope == "client" else None,
        )
        return _Admitted(provider_request, cache_key, decision.remaining)

    def record(result: ProviderResult, client: str, request_id: str, *, cached: bool) -> None:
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

    def provider_failure(client: str, exc: ProviderError) -> HTTPException:
        logger.warning(
            "chat.provider_error",
            extra={"client": client, "status": exc.status_code, "error": exc.message},
        )
        return HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
            headers=_retry_after_header(exc.retry_after),
        )

    def complete(
        admitted: _Admitted, client: str, request_id: str, use_cache: bool
    ) -> tuple[ProviderResult, bool]:
        """Answer from the cache or the provider. Runs in a worker thread."""

        def call_provider() -> ProviderResult:
            # Checked only when tokens are about to be spent: cache hits are free.
            require_budget(client)
            try:
                result = backend.complete(admitted.request)
            except ProviderError as exc:
                raise provider_failure(client, exc) from exc
            # Recorded before the answer can be cached or returned. If the
            # write fails the request fails, and nothing unbilled is left
            # behind to be replayed for free.
            record(result, client, request_id, cached=False)
            return result

        cached = False
        if use_cache and cache.ttl_seconds > 0:
            # Identical requests wait here for the first one. Only that one
            # reaches the provider if its answer can be cached; otherwise the
            # rest call the provider too, all at the same time.
            with in_flight.holding(admitted.cache_key):
                hit = cache.get(admitted.cache_key)
                cached = hit is not None
                metrics.cache_lookups.inc("hit" if cached else "miss")
                if hit is None:
                    result = call_provider()
                    if _cacheable(result):
                        cache.set(admitted.cache_key, result)
                else:
                    result = hit
            if cached:
                record(result, client, request_id, cached=True)
        else:
            if use_cache:
                metrics.cache_lookups.inc("miss")
            result = call_provider()
        return result, cached

    def finish(
        result: ProviderResult, client: str, *, cached: bool, **extra: object
    ) -> None:
        """Count the billed tokens and write the ``chat.completed`` log line."""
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
                **extra,
            },
        )

    def handle_chat(
        body: ChatRequest, request_id: str, client: str, response: Response
    ) -> ChatResponse:
        """Rate limit, then answer from the cache or the provider. Runs in a worker thread."""
        admitted = admit(
            client,
            body.model,
            tuple(ProviderMessage(m.role, m.content) for m in body.messages),
            body.max_tokens or settings.default_max_tokens,
        )
        response.headers["X-RateLimit-Remaining"] = str(admitted.remaining)
        result, cached = complete(admitted, client, request_id, body.cache)
        finish(result, client, cached=cached)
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

    def handle_messages(
        admitted: _Admitted, request_id: str, client: str, use_cache: bool
    ) -> tuple[ProviderResult, bool]:
        """The whole of a non-streaming Messages request. Runs in a worker thread."""
        result, cached = complete(admitted, client, request_id, use_cache)
        finish(result, client, cached=cached)
        return result, cached

    def lookup_for_stream(
        admitted: _Admitted, request_id: str, client: str, use_cache: bool
    ) -> ProviderResult | None:
        """Return the cached answer to a streamed request, if any. Runs in a worker thread."""
        if use_cache:
            hit = cache.get(admitted.cache_key) if cache.ttl_seconds > 0 else None
            metrics.cache_lookups.inc("miss" if hit is None else "hit")
            if hit is not None:
                record(hit, client, request_id, cached=True)
                finish(hit, client, cached=True, stream=True, outcome="replayed")
                return hit
        return None

    def replayed_stream(
        result: ProviderResult, request_id: str, headers: dict[str, str], *, cached: bool
    ) -> StreamingResponse:
        """A whole answer sent as one well-formed event stream."""
        metrics.streams.inc("replayed")
        chunks = [encode_event(event) for event in replay_events(result, request_id)]
        return StreamingResponse(
            iter(chunks),
            media_type="text/event-stream",
            headers={**headers, **_SSE_HEADERS, "X-Cache": "HIT" if cached else "MISS"},
        )

    async def close_upstream(events: AsyncIterator[StreamEvent]) -> None:
        """End a provider's stream, and with it the upstream call."""
        # Shielded: when the client has gone the request is being cancelled,
        # and the upstream call still has to be closed.
        with anyio.CancelScope(shield=True):
            close = getattr(events, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    logger.exception("stream.close_failed")

    async def live_stream(
        events: AsyncIterator[StreamEvent],
        first: StreamEvent,
        admitted: _Admitted,
        request_id: str,
        client: str,
        use_cache: bool,
    ) -> AsyncGenerator[bytes, None]:
        """Pass a provider's events on, then bill and cache the reply.

        The usage row is written when ``message_stop`` arrives, before that
        event is sent on. A stream that ends any other way (the client went
        away, the upstream failed) is billed for the tokens reported so far.
        """
        collected = StreamAccumulator(admitted.request.model or backend.model)
        recorded = False
        outcome = "client_disconnected"
        try:
            event = first
            while True:
                collected.feed(event)
                if collected.complete:
                    result = collected.result()
                    record(result, client, request_id, cached=False)
                    recorded = True
                    if use_cache and collected.replayable and _cacheable(result):
                        cache.set(admitted.cache_key, result)
                    outcome = "completed"
                    yield encode_event(event)
                    break
                yield encode_event(with_message_id(event, request_id))
                try:
                    event = await anext(events)
                except StopAsyncIteration:
                    raise ProviderError(
                        "The upstream provider ended the stream early."
                    ) from None
        except ProviderError as exc:
            outcome = "upstream_error"
            logger.warning(
                "chat.provider_error",
                extra={"client": client, "status": exc.status_code, "error": exc.message},
            )
            yield encode_event(error_event(exc.status_code, exc.message))
        except Exception:
            outcome = "error"
            logger.exception("request.unhandled_error")
            yield encode_event(error_event(500, "Internal server error"))
        finally:
            await close_upstream(events)
            result = collected.result()
            if not recorded and collected.started:
                try:
                    record(result, client, request_id, cached=False)
                    recorded = True
                except Exception:
                    logger.exception("stream.usage_not_recorded")
            metrics.streams.inc(outcome)
            if recorded:
                finish(result, client, cached=False, stream=True, outcome=outcome)

    @app.post(MESSAGES_PATH)
    async def messages(request: Request, client: str = Depends(require_client)) -> Response:
        """The Anthropic Messages API, served by the configured provider.

        Takes the same body the Anthropic API takes and answers in the same
        shape, as one JSON object or, with ``"stream": true``, as server-sent
        events. The same rate limit, model rules, cache, budget and usage
        records apply as on ``POST /v1/chat``.
        """
        body, params = _parse_messages_body(await request.body())
        cache_choice = request.headers.get(CACHE_HEADER, "").strip().lower()
        if cache_choice not in ("", "bypass"):
            raise HTTPException(
                status_code=400, detail=f"{CACHE_HEADER} must be 'bypass' when it is sent"
            )
        use_cache = cache_choice != "bypass"
        request_id: str = request.state.request_id
        admitted = await run_in_threadpool(
            admit, client, body.model, text_messages(body), body.max_tokens, params
        )
        headers = {"X-RateLimit-Remaining": str(admitted.remaining)}
        if not body.stream:
            result, cached = await run_in_threadpool(
                handle_messages, admitted, request_id, client, use_cache
            )
            headers["X-Cache"] = "HIT" if cached else "MISS"
            return JSONResponse(message_body(result, request_id), headers=headers)
        if not isinstance(backend, AsyncProvider):
            # A provider that cannot stream answers whole, and the answer is
            # sent as one burst of events.
            result, cached = await run_in_threadpool(
                handle_messages, admitted, request_id, client, use_cache
            )
            return replayed_stream(result, request_id, headers, cached=cached)
        hit = await run_in_threadpool(lookup_for_stream, admitted, request_id, client, use_cache)
        if hit is not None:
            return replayed_stream(hit, request_id, headers, cached=True)
        has_budget = client in settings.key_monthly_tokens
        if has_budget and not await _place_or_gone(stream_places, request, client):
            return Response(status_code=_CLIENT_CLOSED_REQUEST)

        def leave() -> None:
            if has_budget:
                stream_places.release(client)

        try:
            if has_budget:
                # After the wait: the streams waited for have been billed by now.
                await run_in_threadpool(require_budget, client)
            events = backend.stream(admitted.request)
            try:
                # Fetched before the response starts, so that an upstream that
                # refuses the call outright is an HTTP error, not a broken stream.
                first = await _first_or_gone(events, request)
            except ProviderError as exc:
                raise provider_failure(client, exc) from exc
            except StopAsyncIteration:
                raise provider_failure(
                    client, ProviderError("The upstream provider sent an empty stream.")
                ) from None
            except BaseException:
                await close_upstream(events)
                raise
            if first is None:
                await close_upstream(events)
                metrics.streams.inc("client_disconnected")
                leave()
                return Response(status_code=_CLIENT_CLOSED_REQUEST)
            return _LiveResponse(
                live_stream(events, first, admitted, request_id, client, use_cache),
                on_end=leave,
                headers={**headers, **_SSE_HEADERS, "X-Cache": "MISS"},
            )
        except BaseException:
            leave()
            raise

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
