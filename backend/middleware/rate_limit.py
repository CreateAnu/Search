"""Per-IP request rate limiting.

Only POST /admin/login had any throttling before this (utils/login_lockout.py) —
every other route, including the ones that call a paid, externally-rate-
limited API per request (SEARCH_EMBEDDING_BACKEND=hosted's Nomic Atlas
calls — see services/embedding_providers.py) or do real Postgres/disk
work, had none. A single misbehaving client (script, retry loop, or
someone deliberately hammering it) could otherwise run this app's hosted-
API bill up or starve every other client of the single-worker process's
one event loop (see server.py's docstring on why this is single-process).

In-memory, fixed-window counter — same tradeoff and same justification
as utils/login_lockout.py (not persisted, resets on restart, not safe
across multiple processes): this app is explicitly single-process/
single-worker already, so there is no "other worker" to be inconsistent
with. Not a replacement for a reverse proxy's own rate limiting (Caddy/
nginx can shed load before it ever reaches this process at all, and
should for a public deployment — see docker-compose.yml/Caddyfile) — this
is the inner, always-on backstop for whenever a request does get through.

Fails open, not closed, on misconfiguration (a limit of 0 disables it
entirely) so a bad RATE_LIMIT_PER_MINUTE value can't take a whole
deployment down — same posture as this app's other config, e.g.
drive_configured just disabling the Drive-specific routes rather than
refusing to start.

Two buckets, not one (see AGENTS.md's investigation into the "session
flickers to signed-out during bulk upload" bug this fixes): cheap
session-check routes (_SESSION_CHECK_PATHS below) get their own,
separately-configured ceiling, so a large bulk upload/import can't burn
through the same budget an unrelated /tenancy/me call needs to answer
"is this browser still signed in." Everything else keeps sharing the
one general-purpose bucket as before. Within a bucket, an authenticated
request (one carrying a Bearer token) is keyed on (ip, token) rather
than ip alone — a cheap header read, not a token *validation* (that
still happens downstream in dependencies.get_tenant_context and
friends) — so two different signed-in tenants behind the same NAT/
reverse-proxy IP don't share a budget either. Requests with no bearer
token (not signed in yet) still key on ip alone.

A third bucket, for a guest-role token specifically (see
GUEST_DEMO_MODE_PLAN.md §3.4) — kept separate from the two above for
the same reason session-check is separate from default: a demo visitor
clicking around shouldn't be able to crowd out a real signed-in
tenant's budget just by sharing that tenant's NAT/proxy IP, and vice
versa. Deliberately its own, longer rolling window (15 minutes, not the
60 seconds the other two buckets share) rather than a bigger number in
the same 60s window — a demo session is bursty in a way a real
tenant's steady usage generally isn't. Same cheap-peek approach as
_client_key above: the role is read straight off the token's plaintext
second segment (see utils/admin_auth.py's wire-format docstring — it's
never encrypted, only the signature is) without verifying it, purely to
pick a bucket; a forged or expired token still gets rejected downstream
in dependencies.py exactly like it always has, this only ever makes a
request's rate-limit budget *smaller*, never bypasses anything. Off
entirely (falls through to the default bucket, same as an unrecognized
role) when guest_limit_per_15min isn't given — same
"omit the kwarg, get the old behavior" fallback every other optional
constructor arg here already follows.
"""
from __future__ import annotations

import logging
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger("rate_limit")

_WINDOW_SECONDS = 60.0
# The guest bucket's own, longer rolling window — see module docstring.
# Kept as a separate constant (not folded into a per-bucket dict keyed
# by name) because _prune below needs "the largest window in play" as
# a single number, and two named constants make that trivial to see at
# a glance without reaching into a dict.
_GUEST_WINDOW_SECONDS = 900.0
_MAX_WINDOW_SECONDS = max(_WINDOW_SECONDS, _GUEST_WINDOW_SECONDS)
# Bounded so a burst of distinct client IPs (or a spoofed-IP flood, if
# BEHIND_PROXY is misconfigured against an untrusted network path) can't
# grow this dict without limit between prunes. Shared across both
# buckets below — each bucket's keys just get a distinguishing suffix
# (see RateLimitMiddleware._bucket_for), so this one cap still bounds
# total memory use regardless of how many buckets exist.
_MAX_TRACKED_KEYS = 10_000

# Routes that only ever do a cheap "is this session still alive" check —
# never bulk work — and so get their own bucket/ceiling. Keep this list
# short and deliberate; anything doing real work (Postgres/disk/paid API
# calls) belongs in the default bucket instead.
_SESSION_CHECK_PATHS = frozenset({"/tenancy/me", "/auth/signin/session", "/status"})

_hits: dict[str, list[float]] = {}


def _peek_bearer_role(request: Request) -> str:
    """The token's plaintext role segment, or "" for no/malformed
    bearer token — see module docstring's "cheap peek, not a
    validation" note. Never raises: a token too mangled to even split
    into 4 parts just isn't treated as a guest token here, the same as
    one with no role at all — it'll still get rejected properly
    downstream once something actually verifies it."""
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        return ""
    parts = authorization[len("Bearer "):].split(".")
    return parts[1] if len(parts) == 4 else ""


def _prune(now: float) -> None:
    # Uses the largest window in play (not each key's own bucket
    # window) as the staleness cutoff — see _MAX_WINDOW_SECONDS above.
    # A key from the shorter-window default/session-check buckets can
    # sit here up to _GUEST_WINDOW_SECONDS - _WINDOW_SECONDS longer than
    # strictly necessary before a prune sweep clears it; that's a
    # bounded, harmless delay (dispatch's own per-key `times[:] = [...]`
    # filtering already keeps each key's *contents* correct regardless
    # of when the whole-dict prune runs — this only bounds total memory).
    cutoff = now - _MAX_WINDOW_SECONDS
    stale = [key for key, times in _hits.items() if not times or times[-1] < cutoff]
    for key in stale:
        _hits.pop(key, None)


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(
        self, app, *, limit_per_minute: int, session_check_limit_per_minute: int | None = None,
        guest_limit_per_15min: int | None = None, behind_proxy: bool = False,
    ) -> None:
        super().__init__(app)
        self._limit = limit_per_minute
        # Falls back to the general limit if not given, e.g. in tests that
        # construct this middleware directly without the newer kwarg —
        # same "don't make callers update everywhere at once" reasoning as
        # behind_proxy's own default below.
        self._session_check_limit = (
            session_check_limit_per_minute if session_check_limit_per_minute is not None else limit_per_minute
        )
        # Unlike session_check_limit_per_minute above, None here means
        # "no guest bucket at all" (see module docstring), not "fall
        # back to the general limit" — a guest-role token with no
        # guest_limit_per_15min configured just falls through
        # _bucket_for to the ordinary default/session-check bucketing,
        # which still rate-limits it, just not guest-specifically.
        self._guest_limit = guest_limit_per_15min
        self._behind_proxy = behind_proxy

    def _client_ip(self, request: Request) -> str:
        if self._behind_proxy:
            forwarded = request.headers.get("x-forwarded-for", "")
            if forwarded:
                return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def _client_key(self, request: Request) -> str:
        ip = self._client_ip(request)
        authorization = request.headers.get("authorization", "")
        if authorization.startswith("Bearer "):
            token = authorization[len("Bearer "):]
            return f"{ip}:{token}"
        return ip

    def _bucket_for(self, request: Request) -> tuple[str, int, float]:
        """(bucket key suffix, limit, window_seconds) for this request."""
        if self._guest_limit is not None and _peek_bearer_role(request) == "guest":
            return "guest", self._guest_limit, _GUEST_WINDOW_SECONDS
        if request.url.path in _SESSION_CHECK_PATHS:
            return "session-check", self._session_check_limit, _WINDOW_SECONDS
        return "default", self._limit, _WINDOW_SECONDS

    async def dispatch(self, request: Request, call_next):
        bucket, limit, window = self._bucket_for(request)
        if limit <= 0:
            return await call_next(request)

        key = f"{self._client_key(request)}:{bucket}"
        now = time.time()
        cutoff = now - window

        times = _hits.setdefault(key, [])
        times[:] = [t for t in times if t >= cutoff]

        if len(times) >= limit:
            retry_after = int(times[0] - cutoff) + 1
            logger.warning(
                "rate limit exceeded", extra={
                    "client_ip": self._client_ip(request), "path": request.url.path,
                    "bucket": bucket, "limit": limit, "window_seconds": window,
                },
            )
            return JSONResponse(
                {"error": "rate limit exceeded — try again shortly"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        times.append(now)
        if len(_hits) > _MAX_TRACKED_KEYS:
            _prune(now)
        return await call_next(request)


def register_rate_limit(
    app, *, limit_per_minute: int, session_check_limit_per_minute: int | None = None,
    guest_limit_per_15min: int | None = None, behind_proxy: bool = False,
) -> None:
    app.add_middleware(
        RateLimitMiddleware,
        limit_per_minute=limit_per_minute,
        session_check_limit_per_minute=session_check_limit_per_minute,
        guest_limit_per_15min=guest_limit_per_15min,
        behind_proxy=behind_proxy,
    )
