"""Request-ID and access-log middleware (pure ASGI, so it doesn't buffer streaming responses)."""

import json
import logging
import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nexus.core.logging import request_id_ctx
from nexus.observability.metrics import HTTP_DURATION, HTTP_REQUESTS

REQUEST_ID_HEADER = "X-Request-ID"
# Accept a caller-supplied ID only if it's short and harmless, so it can't inject into logs.
_VALID_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")

# Scraped every few seconds; logging each scrape would drown the access log.
_UNLOGGED_PATHS = frozenset({"/metrics"})

access_log = logging.getLogger("nexus.access")
error_log = logging.getLogger("nexus.error")


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = (
            dict(scope["headers"]).get(REQUEST_ID_HEADER.lower().encode(), b"").decode("latin-1")
        )
        request_id = incoming if _VALID_ID.fullmatch(incoming) else uuid.uuid4().hex
        token = request_id_ctx.set(request_id)

        status_code = 500
        response_started = False
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_started = True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            # Log here, while the request ID is still in context. Starlette's own error
            # handler sits outside this middleware and would answer without the header.
            error_log.exception("unhandled exception", extra={"request_id": request_id})
            if response_started:
                raise  # Too late to send a clean 500; let the server drop the connection.
            status_code = 500
            await _send_500(send, request_id)
        finally:
            elapsed = time.perf_counter() - start
            # The route *template* (/v1/documents/{document_id}), never the raw
            # path: one series per endpoint, not one per document id.
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            HTTP_REQUESTS.labels(scope["method"], route, f"{status_code // 100}xx").inc()
            HTTP_DURATION.labels(scope["method"], route).observe(elapsed)
            if scope["path"] not in _UNLOGGED_PATHS:
                access_log.info(
                    "request",
                    extra={
                        # Explicit so the field survives deferred formatting (e.g. queued handlers).
                        "request_id": request_id,
                        "method": scope["method"],
                        "path": scope["path"],
                        "status": status_code,
                        "duration_ms": round(elapsed * 1000, 2),
                    },
                )
            request_id_ctx.reset(token)


async def _send_500(send: Send, request_id: str) -> None:
    # No exception details in the body: they can leak internals. The ID links to the log.
    body = json.dumps({"detail": "Internal Server Error", "request_id": request_id}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 500,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (REQUEST_ID_HEADER.lower().encode(), request_id.encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
