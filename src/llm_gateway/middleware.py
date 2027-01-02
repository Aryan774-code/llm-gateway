"""Request-ID, access-log and request-metrics middleware."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable

import anyio
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .logging_setup import LOGGER_NAME, request_id_var
from .messages_api import error_body
from .metrics import UNMATCHED_ROUTE, GatewayMetrics

REQUEST_ID_HEADER = "X-Request-ID"
#: The Anthropic-compatible endpoint. Errors on it use the Messages API shape,
#: and its responses also carry the ``request-id`` header that API uses.
MESSAGES_PATH = "/v1/messages"
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

#: How much of the body of a refused request is still read, and for how long, so
#: that the client gets to see the answer.
DISCARD_MAX_BYTES = 32 * 1024 * 1024
DISCARD_MAX_SECONDS = 15.0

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
            content: dict[str, object] = {
                "detail": "Internal server error",
                "request_id": request_id,
            }
            if request.url.path == MESSAGES_PATH:
                content = error_body(500, "Internal server error", request_id)
            response = JSONResponse(status_code=500, content=content)
        response.headers[REQUEST_ID_HEADER] = request_id
        if request.url.path == MESSAGES_PATH:
            response.headers["request-id"] = request_id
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


class _BodyTooLarge(Exception):
    """Raised from ``receive`` once a request body passes the configured limit."""


class BodyLimitMiddleware:
    """Refuse request bodies larger than ``max_bytes`` with ``413``, and read refused bodies.

    A declared ``Content-Length`` over the limit is refused before any of the
    body is read. A body with no declared length (chunked) is counted as it
    arrives and refused as soon as it passes the limit, so the gateway never
    holds more than ``max_bytes`` of one request in memory.

    The answer is sent at once. What the client is still sending is then read
    and thrown away, up to ``DISCARD_MAX_BYTES`` and ``DISCARD_MAX_SECONDS``:
    closing a connection with unread data on it resets it, and most clients
    would report that instead of the ``413``. The same is done for every other
    answer with a status of 300 or more, such as a ``401``, that the
    application gives before it has read the body.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _over_limit(self, digits: str) -> bool:
        """Compare a declared length with the limit without converting absurd ones.

        ``int()`` refuses strings of more than a few thousand digits, so a very
        long number is judged by its length alone.
        """
        digits = digits.lstrip("0")
        limit = str(self.max_bytes)
        if len(digits) != len(limit):
            return len(digits) > len(limit)
        return int(digits) > self.max_bytes

    async def _refuse(self, scope: Scope, receive: Receive, send: Send, *, unread: bool) -> None:
        message = f"Request body is larger than {self.max_bytes} bytes"
        content: dict[str, object] = {"detail": message}
        if scope.get("path") == MESSAGES_PATH:
            # Set by ``request_context_middleware``, which runs around this one.
            content = error_body(413, message, scope.get("state", {}).get("request_id"))
        response = JSONResponse(
            status_code=413, content=content, headers={"Connection": "close"}
        )
        # The response is complete for the client: it has its Content-Length. It
        # is only ended here, which closes the connection, after the discarding.
        await send(
            {"type": "http.response.start", "status": 413, "headers": response.raw_headers}
        )
        await send({"type": "http.response.body", "body": response.body, "more_body": True})
        if unread:
            await self._discard(receive)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _discard(self, receive: Receive) -> None:
        """Read the rest of a body without keeping it, within the limits."""
        discarded = 0
        with anyio.move_on_after(DISCARD_MAX_SECONDS):
            while discarded < DISCARD_MAX_BYTES:
                message = await receive()
                if message["type"] != "http.request" or not message.get("more_body", False):
                    return
                discarded += len(message.get("body", b""))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers", ())
        # A client that asks first (curl does) sends nothing after a refusal.
        asks = any(name == b"expect" for name, _ in headers)
        announced = False
        for name, value in headers:
            if name == b"transfer-encoding":
                announced = True
            elif name == b"content-length":
                declared = value.decode("latin-1").strip()
                if declared.isascii() and declared.isdigit() and self._over_limit(declared):
                    await self._refuse(scope, receive, send, unread=not asks)
                    return
                announced = announced or bool(declared.strip("0"))
        received = 0
        # Whether the client is, or may be, sending a body that nobody has read yet.
        more_body = announced and not asks
        started = refused = False

        async def limited_receive() -> Message:
            nonlocal received, more_body
            message = await receive()
            more_body = message["type"] == "http.request" and message.get("more_body", False)
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started, refused
            if message["type"] == "http.response.start":
                started = True
                refused = message["status"] >= 300
            elif (
                message["type"] == "http.response.body"
                and not message.get("more_body", False)
                and refused
                and more_body
            ):
                # As in ``_refuse``: the client has its answer, which is ended
                # once the rest of the body has been read.
                await send({**message, "more_body": True})
                await self._discard(receive)
                message = {"type": "http.response.body", "body": b"", "more_body": False}
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if started:
                raise
            await self._refuse(scope, receive, send, unread=more_body)
