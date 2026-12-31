"""CORS — permissive by default for local dev, allow-listed once configured.

Browsers send `Origin: null` for file:// pages, and a bare `*` wildcard
does not reliably satisfy that per spec/browser behavior, so with no
ALLOWED_ORIGINS configured, the request's own origin is echoed back —
fine for a local tool served to a handful of trusted clients on a
machine you control.

Once ALLOWED_ORIGINS is set (a comma-separated list — see config.py's
Settings.allowed_origins_list), this switches to fail-closed: only an
Origin actually on that list gets echoed back; anything else gets no
Access-Control-Allow-Origin header at all, which makes the browser
itself refuse the response to the calling page's JS (the server still
processed the request — CORS is a browser-enforced boundary, not a
server one — but the attacker page never gets to read the result).
Same fail-open-for-dev/fail-closed-once-configured posture as
config.py's admin_configured/drive_configured checks.

FastAPI's built-in CORSMiddleware doesn't do the echo-back-including-null
trick dev mode needs, so this keeps the original hand-rolled behavior via
a plain ASGI middleware instead of `fastapi.middleware.cors.CORSMiddleware`.
"""
from __future__ import annotations

import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger("cors")

_CORS_HEADERS = {
    # Range is needed so the frontend's PDF.js viewer (a cross-origin
    # fetch to /doc/raw) can request just the bytes for the visible page
    # instead of the whole file; the three Expose-Headers entries let that
    # same JS actually read back whether the server honored it. Authorization
    # is needed for the admin-upload page's bearer token (routes/admin_routes.py) —
    # it's just an allow-listed header here, not credentials/cookies, so this
    # doesn't need Access-Control-Allow-Credentials alongside it.
    "Access-Control-Allow-Headers": "Content-Type, Range, Authorization",
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS,PUT",
    "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
}


class CORSEchoMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, allowed_origins: list[str] | None = None) -> None:
        super().__init__(app)
        # None/empty = dev mode (echo any origin back); a non-empty list
        # = prod mode (allow-list only). Kept as a set for O(1) lookup —
        # this runs on every single request.
        self._allowed = set(allowed_origins) if allowed_origins else None

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            response = Response(status_code=200)
        else:
            response = await call_next(request)

        origin = request.headers.get("origin", "")
        allowed_specific_origin = False
        if self._allowed is None:
            # Dev mode: echo back whatever origin asked, "*" if none
            # (a same-origin request, or a non-browser client like curl).
            response.headers["Access-Control-Allow-Origin"] = origin or "*"
            allowed_specific_origin = bool(origin)
        elif origin in self._allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            allowed_specific_origin = True
        # else: no Origin header set at all — the fail-closed case above.

        # Only meaningful (and only spec-legal) alongside a specific
        # echoed-back origin, never the bare "*" fallback above — a
        # wildcard Allow-Origin combined with Allow-Credentials is
        # rejected by browsers outright, so there's no reason to send it
        # for the no-Origin-header case (that's a non-browser caller
        # anyway; this header exists purely so a browser will let
        # routes/signin_routes.py's session cookie ride along on a
        # fetch(..., {credentials:'include'}) from the frontend's own
        # subdomain — see that file's _SESSION_COOKIE).
        if allowed_specific_origin:
            response.headers["Access-Control-Allow-Credentials"] = "true"

        for key, value in _CORS_HEADERS.items():
            response.headers[key] = value
        return response


def register_cors(app, allowed_origins: list[str] | None = None) -> None:
    if not allowed_origins:
        logger.warning(
            "ALLOWED_ORIGINS is not set — CORS will echo back any requesting origin. "
            "Fine for local dev; set ALLOWED_ORIGINS (comma-separated) before deploying "
            "this behind a public URL."
        )
    app.add_middleware(CORSEchoMiddleware, allowed_origins=allowed_origins)
