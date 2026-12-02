"""Turns custom exceptions into consistent JSON error responses.

Kept separate from app.py so that adding auth/logging middleware later
(the other reason this package exists) doesn't have to touch error
handling, and vice versa.

Two layers handle a genuinely unexpected exception (a bug — not
AppError/HTTPException, which every route already raises deliberately):

1. UnhandledErrorMiddleware below — registered FIRST in app.py (innermost
   among this app's user middleware, right next to Starlette's own
   ExceptionMiddleware/the router). This is the one that actually runs
   for the overwhelming majority of cases (any bug in a route, dependency,
   or service). Being innermost means the JSONResponse it builds still
   flows back out through every other middleware's normal call_next
   return path — CORS, security headers, and X-Request-ID all still get
   attached, exactly as they would for any other response.
2. The `@app.exception_handler(Exception)` handler at the bottom of
   register_error_handlers — a second, outer safety net for the rare
   case something escapes even #1 (a bug inside a middleware layer
   itself, e.g. above the innermost one). FastAPI/Starlette special-cases
   a bare-Exception handler: it becomes ServerErrorMiddleware's handler,
   the true outermost layer, wrapping even this app's own middleware. Its
   response is sent directly and does NOT pass through CORS/security-
   headers/request-ID middleware (they're all inside it) — an accepted
   trade-off for a backstop that by definition should almost never fire.

Both share `_log_and_build_response` below so the log shape and response
body are identical no matter which one actually catches a given error —
the person debugging a 500 shouldn't have to care which layer caught it.
"""
from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from utils.exceptions import (
    AppError,
    EmbeddingError,
    EmbeddingServiceUnavailableError,
    EmptyCollectionError,
    NotFoundError,
    ValidationError,
)
from utils.logging_config import request_id_ctx

logger = logging.getLogger("errors")


def _log_and_build_response(request: Request, err: Exception) -> JSONResponse:
    # request.state.request_id (set unconditionally at the very start of
    # middleware/request_logging.py's dispatch) rather than the
    # request_id_ctx contextvar directly — whichever layer catches this,
    # request.state survives regardless of where in the middleware stack
    # it runs; the contextvar's propagation into an outer scope (layer 2
    # above) is less guaranteed. See request_logging.py's comment on why
    # it no longer resets the contextvar in a finally, for the same
    # underlying reason.
    request_id = getattr(request.state, "request_id", None) or request_id_ctx.get()
    logger.exception(
        "unhandled exception",
        extra={"method": request.method, "path": request.url.path, "request_id": request_id},
    )
    # Never the exception's own str() — that can leak internal details
    # (a file path, a query fragment, a library's own error format). The
    # client gets a generic message plus the request_id to hand back
    # when reporting the problem; the actual detail lives only in this
    # server-side log line, correlated by that same request_id.
    return JSONResponse({"error": "internal server error", "request_id": request_id}, status_code=500)


class UnhandledErrorMiddleware(BaseHTTPMiddleware):
    """Layer 1 — see module docstring. Registered innermost so its
    response still picks up every other middleware's headers normally."""

    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as err:
            return _log_and_build_response(request, err)


def register_unhandled_error_middleware(app: FastAPI) -> None:
    app.add_middleware(UnhandledErrorMiddleware)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ValidationError)
    async def _handle_validation_error(request: Request, err: ValidationError):
        return JSONResponse({"error": str(err)}, status_code=400)

    @app.exception_handler(EmptyCollectionError)
    async def _handle_empty_collection(request: Request, err: EmptyCollectionError):
        return JSONResponse({"error": str(err)}, status_code=400)

    @app.exception_handler(EmbeddingError)
    async def _handle_embedding_error(request: Request, err: EmbeddingError):
        return JSONResponse({"error": str(err)}, status_code=400)

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(request: Request, err: NotFoundError):
        return JSONResponse({"error": str(err)}, status_code=404)

    @app.exception_handler(EmbeddingServiceUnavailableError)
    async def _handle_embedding_unavailable(request: Request, err: EmbeddingServiceUnavailableError):
        return JSONResponse({"error": str(err)}, status_code=503)

    # Registered last (and matched by exact type first by Starlette, then
    # falls back up the MRO) so any AppError subclass not called out above
    # still gets a clean JSON body instead of an unhandled-exception 500.
    @app.exception_handler(AppError)
    async def _handle_generic_app_error(request: Request, err: AppError):
        logger.warning(
            "app error", extra={"method": request.method, "path": request.url.path, "error_type": type(err).__name__},
        )
        return JSONResponse({"error": str(err)}, status_code=500)

    # FastAPI/Starlette's own HTTPException (raise HTTPException(status_code=...))
    # is how most of routes/ and dependencies.py (see dependencies.py's
    # require_tenant_user, get_tenant_context, etc.) already signal 401/
    #403/404/503 — Starlette has a default handler for this already, but
    # registering our own means every error path in this app, including
    # this one, gets a *consistently shaped* JSON body ({"error": ...})
    # instead of Starlette's default {"detail": ...} for this one category
    # and {"error": ...} for every AppError subclass above.
    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, err: StarletteHTTPException):
        if err.status_code >= 500:
            logger.error(
                "http exception", extra={
                    "method": request.method, "path": request.url.path, "status_code": err.status_code,
                },
            )
        return JSONResponse({"error": err.detail}, status_code=err.status_code, headers=err.headers)

    # The true catch-all: anything raised anywhere in a route/dependency/
    # service that ISN'T one of the above (a genuine bug — a None where an
    # object was expected, a third-party library raising something this
    # app never anticipated, etc.). In practice UnhandledErrorMiddleware
    # above catches this first for almost every request — see its class
    # docstring; this registration is layer 2, the outer backstop for
    # whatever (rarely) escapes even that.
    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, err: Exception):
        return _log_and_build_response(request, err)
