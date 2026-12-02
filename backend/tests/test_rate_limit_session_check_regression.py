"""Regression test for AGENTS.md's "session flickers to signed-out during
bulk upload" fix, specifically the middleware/rate_limit.py half of it
(items 2 and 3 there).

Before this fix, RateLimitMiddleware kept one bucket, keyed on IP alone,
shared by every route. A bulk upload/import — or its own progress-poll
loop (providers/drive-provider.js's importRootFolder) — firing enough
requests from one IP could exhaust that shared budget, so a concurrent,
unrelated GET /tenancy/me from the *same IP* (a second tab, a reload
mid-batch) got 429'd instead of its real answer. tenancy-provider.js's
#adopt() used to treat that identically to "invalid token," visibly
bouncing an already signed-in tenant to the signed-out header — see this
file's sibling fix in providers/tenancy-provider.js.

This proves the two backend-side changes directly, not by asserting
"the code looks right": that a route in _SESSION_CHECK_PATHS keeps
working after the default bucket for the same client is exhausted, and
that two different bearer tokens from the same IP don't share a budget.
"""
from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import Response

from middleware.rate_limit import RateLimitMiddleware, _hits


async def _dummy_asgi_app(scope, receive, send):  # pragma: no cover - never actually invoked
    raise AssertionError("dispatch() should be exercised directly in these tests, not the full ASGI __call__")


async def _call_next(request: Request) -> Response:
    return Response(status_code=200)


def _make_request(path: str, *, client_host: str = "203.0.113.5", headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "headers": raw_headers,
        "client": (client_host, 54321),
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def _clean_hits():
    # The module-level _hits dict persists across tests otherwise (same
    # tradeoff as production — see rate_limit.py's own docstring on why
    # it's in-memory/module-level), which would make these tests order-
    # dependent. Clear before and after each test.
    _hits.clear()
    yield
    _hits.clear()


@pytest.mark.asyncio
async def test_session_check_route_unaffected_by_exhausted_default_bucket():
    middleware = RateLimitMiddleware(
        _dummy_asgi_app, limit_per_minute=2, session_check_limit_per_minute=5, behind_proxy=False,
    )

    # Exhaust the default bucket for this client on an ordinary
    # (non-session-check) route — standing in for a big batch of
    # upload/import requests.
    for _ in range(2):
        resp = await middleware.dispatch(_make_request("/admin/upload/images"), _call_next)
        assert resp.status_code == 200
    blocked = await middleware.dispatch(_make_request("/admin/upload/images"), _call_next)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers

    # GET /tenancy/me from the same client (same IP, no token here — the
    # unauthenticated boot-time restoreSession() case) must still work:
    # this is the exact call that used to get caught in the same bucket
    # and made tenancy-provider.js think the session was invalid.
    for path in ("/tenancy/me", "/auth/signin/session", "/status"):
        resp = await middleware.dispatch(_make_request(path), _call_next)
        assert resp.status_code == 200, f"{path} should have its own budget, independent of the exhausted default bucket"


@pytest.mark.asyncio
async def test_session_check_bucket_still_enforces_its_own_ceiling():
    middleware = RateLimitMiddleware(
        _dummy_asgi_app, limit_per_minute=100, session_check_limit_per_minute=2, behind_proxy=False,
    )
    for _ in range(2):
        resp = await middleware.dispatch(_make_request("/tenancy/me"), _call_next)
        assert resp.status_code == 200
    blocked = await middleware.dispatch(_make_request("/tenancy/me"), _call_next)
    assert blocked.status_code == 429, "the session-check bucket should still fail closed on real abuse, not be unlimited"


@pytest.mark.asyncio
async def test_authenticated_requests_key_on_token_not_just_ip():
    middleware = RateLimitMiddleware(
        _dummy_asgi_app, limit_per_minute=2, session_check_limit_per_minute=2, behind_proxy=False,
    )
    tenant_a = {"authorization": "Bearer tenant-a-session-token"}
    tenant_b = {"authorization": "Bearer tenant-b-session-token"}

    # Exhaust tenant A's budget on a bulk-style route.
    for _ in range(2):
        resp = await middleware.dispatch(_make_request("/admin/upload/images", headers=tenant_a), _call_next)
        assert resp.status_code == 200
    blocked = await middleware.dispatch(_make_request("/admin/upload/images", headers=tenant_a), _call_next)
    assert blocked.status_code == 429

    # Tenant B, same source IP (e.g. behind the same NAT/proxy), must not
    # inherit tenant A's exhausted budget.
    resp = await middleware.dispatch(_make_request("/admin/upload/images", headers=tenant_b), _call_next)
    assert resp.status_code == 200, "a different bearer token from the same IP must not share another tenant's budget"


@pytest.mark.asyncio
async def test_unauthenticated_requests_still_key_on_ip_alone():
    # No bearer token at all (e.g. a not-yet-signed-in visitor) — two
    # such requests from the same IP should still share one budget,
    # same as before this change, since there's no token to distinguish
    # them by.
    middleware = RateLimitMiddleware(
        _dummy_asgi_app, limit_per_minute=1, session_check_limit_per_minute=1, behind_proxy=False,
    )
    first = await middleware.dispatch(_make_request("/admin/upload/images", client_host="198.51.100.9"), _call_next)
    assert first.status_code == 200
    second = await middleware.dispatch(_make_request("/admin/upload/images", client_host="198.51.100.9"), _call_next)
    assert second.status_code == 429
