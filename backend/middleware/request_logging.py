"""Structured access logging — one JSON line per request, replacing
uvicorn's default access log (see utils/logging_config.py's docstring
for why).

Also the one place a per-request `request_id` is minted and attached —
to the logging contextvar (so every log line emitted anywhere while this
request is being handled carries it, with no plumbing required at each
call site), to `request.state.request_id` (for route/controller code
that wants it directly off the Request object rather than relying on
contextvar propagation), and to the `X-Request-ID` response header (so a
report of "it broke" can come with the one ID that finds every server
log line for that exact request — the alternative is grepping by
timestamp and hoping nothing else logged in the same second).
"""
from __future__ import annotations

import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from utils.logging_config import request_id_ctx

logger = logging.getLogger("access")

# A caller-supplied X-Request-ID (e.g. from an upstream reverse proxy
# that already minted one) is honored so a request can be traced
# end-to-end across hops — but only if it looks like a plausible ID.
# Never logged/echoed unbounded: an attacker-controlled header is a log-
# injection vector (newlines, absurd length) otherwise, same category of
# risk as any other unsanitized user input reaching a log line.
_MAX_INCOMING_ID_LEN = 64


def _client_ip(request: Request, behind_proxy: bool) -> str:
    if behind_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            # Leftmost entry is the original client per the usual
            # X-Forwarded-For convention (each proxy appends its own
            # hop) — only trust this at all when BEHIND_PROXY says a
            # reverse proxy actually sits in front of this process and
            # is the one setting it, never from an arbitrary client.
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "-"


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, behind_proxy: bool = False) -> None:
        super().__init__(app)
        self._behind_proxy = behind_proxy

    async def dispatch(self, request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = (
            incoming[:_MAX_INCOMING_ID_LEN] if incoming.isascii() and incoming.isalnum() and incoming
            else uuid.uuid4().hex
        )
        # Deliberately NOT reset in a finally: Starlette special-cases a
        # handler registered for the bare `Exception` type (see
        # register_error_handlers' catch-all in middleware/error_handler.py)
        # — it becomes ServerErrorMiddleware's handler, which wraps
        # OUTSIDE every user middleware including this one, not inside
        # it like every other exception_handler. A reset-in-finally here
        # would fire (as this frame unwinds while the exception
        # propagates past it) before that outer handler ever runs,
        # clearing the very request_id it needs to log/report. Safe to
        # leave set: uvicorn/Starlette gives each incoming request its
        # own asyncio Task, and a child Task's context mutations never
        # leak back into the parent context new sibling tasks are
        # spawned from — so this can't bleed into a *different*
        # request's logs, only ever this one's, for its own lifetime.
        request_id_ctx.set(request_id)
        request.state.request_id = request_id
        client_ip = _client_ip(request, self._behind_proxy)

        start = time.perf_counter()
        try:
            response: Response = await call_next(request)
        except Exception:
            # Should be rare — register_error_handlers' catch-all
            # Exception handler (middleware/error_handler.py) normally
            # turns this into a 500 JSONResponse before it ever gets
            # here. This is the last line of defense for something that
            # escapes even that (a bug in the handler itself, or a
            # BaseException FastAPI's ExceptionMiddleware doesn't
            # catch) — log it with full context, then let it propagate
            # so Starlette's own fallback still returns *something*
            # instead of the connection just dying.
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.error(
                "request failed unhandled",
                exc_info=True,
                extra={
                    "method": request.method, "path": request.url.path,
                    "client_ip": client_ip, "duration_ms": duration_ms,
                },
            )
            raise

        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        level = logging.WARNING if response.status_code >= 400 else logging.INFO
        logger.log(
            level, "request",
            extra={
                "method": request.method, "path": request.url.path,
                "status_code": response.status_code, "duration_ms": duration_ms,
                "client_ip": client_ip,
            },
        )
        return response


def register_request_logging(app, *, behind_proxy: bool = False) -> None:
    app.add_middleware(RequestLoggingMiddleware, behind_proxy=behind_proxy)
