"""Request-ID, access-log and request-metrics middleware."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from .logging_setup import LOGGER_NAME, request_id_var
from .metrics import UNMATCHED_ROUTE, GatewayMetrics

REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

logger = logging.getLogger(LOGGER_NAME)


def resolve_request_id(incoming: str | None) -> str:
    """Reuse a caller-supplied request ID if it is well-formed, else mint one.

    Caller IDs are restricted to a short safe alphabet so they cannot be used
    to inject content into logs or response headers.
    """
    if incoming and _SAFE_REQUEST_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


async def request_context_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Assign a request ID, time the request, count it and emit one access-log line."""
    request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
    request.state.request_id = request_id
    token = request_id_var.set(request_id)
    started = time.perf_counter()
    try:
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("request.unhandled_error")
            response = JSONResponse(
                status_code=500,
                content={"detail": "Internal server error", "request_id": request_id},
            )
        response.headers[REQUEST_ID_HEADER] = request_id
        elapsed = time.perf_counter() - started
        # The router stores the matched route in the scope; its template is a
        # safe label, the raw path is not.
        route = getattr(request.scope.get("route"), "path", UNMATCHED_ROUTE)
        metrics: GatewayMetrics = request.app.state.metrics
        metrics.requests.inc(route, str(response.status_code))
        metrics.latency.observe(route, elapsed)
        logger.info(
            "request.completed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round(elapsed * 1000, 2),
                "client": getattr(request.state, "client", None),
            },
        )
        return response
    finally:
        request_id_var.reset(token)
