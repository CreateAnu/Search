"""Baseline anti-XSS headers applied to every response.

This app has no template engine and no route that builds HTML out of
user input (see routes/ + controllers/ — every route returns
JSONResponse or FileResponse from an allow-listed path/mime table, see
services/media_service.py's _DOC_MIME_TYPES). That already rules out
classic stored/reflected XSS at the source. What's left is the
defense-in-depth layer for the failure modes that don't depend on this
app having a bug: a browser MIME-sniffing a response into something
executable despite the Content-Type this app sent, or a token leaking
via Referer. These headers close that off for every route at once
instead of relying on each one to remember.

Only fills in a header a route hasn't already set itself — e.g.
routes/admin_routes.py sets its own (differently-tuned) CSP and
X-Frame-Options on the login page, and that takes priority over the
defaults below.
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# GET /doc/raw (routes/media_routes.py) is deliberately loaded inside an
# <iframe>/<embed> by the frontend to preview TXT/MD/PDF files inline
# (see services/media_service.py's docstring) — an anti-framing header
# here would break that legitimate, intended use, so this route is
# excluded from X-Frame-Options / frame-ancestors specifically. It still
# gets nosniff and every other default below; the MIME type it can ever
# serve is a small extension-keyed allow-list (_DOC_MIME_TYPES), not
# anything attacker-chosen.
_FRAMEABLE_PATHS = {"/doc/raw"}

# Safe for every response, including /doc/raw: neither header affects
# whether the browser will render/frame the content, only how it's typed
# and what it reveals in Referer.
_ALWAYS_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

# No route here is supposed to ever execute as script or sit in someone
# else's frame — appropriate for every route except the deliberately-
# framed exception above.
_ANTI_FRAMING_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        headers = dict(_ALWAYS_HEADERS)
        if request.url.path not in _FRAMEABLE_PATHS:
            headers.update(_ANTI_FRAMING_HEADERS)
        for key, value in headers.items():
            if key not in response.headers:
                response.headers[key] = value
        return response


def register_security_headers(app) -> None:
    app.add_middleware(SecurityHeadersMiddleware)
