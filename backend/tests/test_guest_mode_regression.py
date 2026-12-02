"""Regression test for GUEST_DEMO_MODE_PLAN.md Phase 1 — the backend
auth foundation for guest/demo mode: config.py's fail-closed gating,
dependencies.build_guest_tenant_context/get_tenant_or_guest_context/
require_non_guest/require_non_guest_optional, the guest-aware rewrite of
require_tenant_context (which album/document/search/index_routes.py all
already depend on, so making *that* function guest-aware is what lets
those four files work for a guest with zero changes of their own — see
dependencies.py's own docstrings), routes/guest_routes.py's session
endpoint, and middleware/rate_limit.py's third bucket.

Pins the properties the plan cares about, not just "the code runs":
- guest_mode_enabled alone is never enough — the secret must also be
  rotated off its dev default (config.guest_mode_configured).
- A guest token is only ever honored as a guest when guest mode is
  actually configured; with it off, the same token is just a token with
  the wrong signature for require_tenant_user's secret, and 401s exactly
  like any other forged token would (never silently downgraded to
  unauthenticated access to something it shouldn't reach).
- require_tenant_context's existing three-way contract (None when
  sign-in isn't configured / TenantContext when a valid token resolves /
  401 otherwise) is preserved byte-for-byte for a real tenant token —
  guest support is additive, not a rewrite of that contract.
- The two write-guards (require_non_guest, require_non_guest_optional)
  403 a guest and pass a real tenant (or, for the Optional one, an
  unconfigured deployment's None) through completely unchanged.
- The rate-limit guest bucket is only used when explicitly configured,
  is keyed separately from the default/session-check buckets, and reads
  the token's role without validating it (a forged/expired guest token
  still only ever shrinks its own budget — it never bypasses
  downstream verification).
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

import dependencies
from config import Settings
from dependencies import (
    build_guest_tenant_context,
    get_tenant_or_guest_context,
    mint_guest_session_token,
    require_non_guest,
    require_non_guest_optional,
    require_tenant_context,
)
from middleware.rate_limit import RateLimitMiddleware, _hits, _peek_bearer_role
from routes.guest_routes import guest_session
from services.tenancy.tenancy_service import TenantContext
from utils.admin_auth import issue_token


class _FakeRequest:
    def __init__(self, headers: dict | None = None):
        self.headers = headers or {}


def _guest_config(*, enabled: bool = True, secret: str = "real-guest-secret-not-the-default") -> Settings:
    return Settings(
        GUEST_MODE_ENABLED=enabled,
        GUEST_SESSION_TOKEN_SECRET=secret,
        DEMO_DATASET_ID="demo-archive",
        TENANT_SESSION_TOKEN_SECRET="real-tenant-secret-not-the-default",
        # require_tenant_context/get_tenant_or_guest_context both check
        # signin_configured before anything guest-specific — these three
        # are what that property needs to be True (see
        # config.Settings.signin_configured). Dummy values are fine:
        # neither field has format validation, and nothing in these
        # tests exercises a real OAuth round-trip.
        GOOGLE_OAUTH_WEB_CLIENT_ID="123-test.apps.googleusercontent.com",
        GOOGLE_OAUTH_WEB_CLIENT_SECRET="test-client-secret",
        GOOGLE_OAUTH_SIGNIN_REDIRECT_URI="https://example.test/auth/signin/callback",
    )


def _mint_guest_token(config: Settings) -> str:
    return issue_token(
        username="guest", secret=config.guest_session_token_secret,
        ttl_minutes=config.guest_session_token_ttl_minutes, role="guest",
    )


def _mint_tenant_token(config: Settings, username: str = "user-1") -> str:
    return issue_token(
        username=username, secret=config.tenant_session_token_secret,
        ttl_minutes=30, role="tenant_user",
    )


# ── config.py: fail-closed gating ───────────────────────────────────────
def test_guest_mode_configured_requires_both_flag_and_rotated_secret():
    assert Settings(GUEST_MODE_ENABLED=False).guest_mode_configured is False
    assert Settings(GUEST_MODE_ENABLED=True).guest_mode_configured is False  # still the dev-default secret
    assert _guest_config(enabled=True).guest_mode_configured is True
    assert _guest_config(enabled=False).guest_mode_configured is False


# ── config.py: the guest rate-limit default is sized against real usage,
# not just "some positive number" (Phase 5 — see config.py's own comment
# on rate_limit_guest_per_15min for the arithmetic this floor is derived
# from: one page of photo results alone is pageSizeImages+1 requests,
# since every thumbnail is its own GET /thumb/{token}) ──────────────────
def test_guest_rate_limit_default_covers_one_ordinary_browsing_pass():
    # frontend/config/app-config.js's pageSizeImages — kept in sync by
    # hand (no cross-language import between the two), so this asserts
    # against the same literal that file hardcodes, with a comment
    # pointing back here so a future page-size bump doesn't quietly
    # invalidate this floor without anyone noticing.
    page_size_images = 24
    # status + label hydration + (albums list + covers) + (one album's
    # photos) + (documents list + covers) + one text search — the same
    # walk config.py's own comment traces, kept deliberately conservative
    # (fewer album covers / doc results than that comment assumes) so
    # this is a floor, not a tight pin on the exact recommended value.
    one_ordinary_pass = 1 + 1 + (1 + 4) + (1 + page_size_images) + (1 + 4) + (1 + page_size_images)
    assert Settings().rate_limit_guest_per_15min >= one_ordinary_pass


# ── build_guest_tenant_context ──────────────────────────────────────────
def test_build_guest_tenant_context_is_synthetic_and_scoped_to_demo_dataset():
    config = _guest_config()
    context = build_guest_tenant_context(config)
    assert context.is_guest is True
    assert context.tenant.default_dataset_id == "demo-archive"
    assert isinstance(context.user.created_at, datetime)
    assert context.user.created_at.tzinfo is timezone.utc


# ── require_tenant_context: preserved contract + new guest branch ──────
@pytest.mark.asyncio
async def test_require_tenant_context_signin_not_configured_passes_through_none():
    unconfigured = Settings(GUEST_MODE_ENABLED=False, TENANT_SESSION_TOKEN_SECRET="dev-only-secret-change-me")
    result = await require_tenant_context(_FakeRequest(), config=unconfigured, store=None)
    assert result is None


@pytest.mark.asyncio
async def test_require_tenant_context_no_header_401s_when_signin_configured():
    config = _guest_config()
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_context(_FakeRequest(), config=config, store=MagicMock())
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_require_tenant_context_valid_guest_token_resolves_synthetic_context():
    config = _guest_config()
    token = _mint_guest_token(config)
    result = await require_tenant_context(
        _FakeRequest(headers={"authorization": f"Bearer {token}"}), config=config, store=MagicMock(),
    )
    assert result is not None
    assert result.is_guest is True
    assert result.tenant.default_dataset_id == "demo-archive"


@pytest.mark.asyncio
async def test_require_tenant_context_guest_token_rejected_when_guest_mode_off():
    """A syntactically valid guest token must never work when the
    feature is disabled — it just fails real-tenant verification (wrong
    secret) and 401s like any other foreign token, never silently
    granted access."""
    on_config = _guest_config(enabled=True)
    token = _mint_guest_token(on_config)
    off_config = _guest_config(enabled=False)
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_context(
            _FakeRequest(headers={"authorization": f"Bearer {token}"}), config=off_config, store=MagicMock(),
        )
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_require_tenant_context_valid_tenant_token_still_resolves_via_store(monkeypatch):
    """The pre-existing real-tenant path must still work exactly as
    before — guest support is additive."""
    config = _guest_config()
    token = _mint_tenant_token(config)
    sentinel_context = object()
    resolve_mock = AsyncMock(return_value=sentinel_context)
    monkeypatch.setattr("dependencies.resolve_tenant_context", resolve_mock)
    result = await require_tenant_context(
        _FakeRequest(headers={"authorization": f"Bearer {token}"}), config=config, store=MagicMock(),
    )
    assert result is sentinel_context
    resolve_mock.assert_awaited_once()


# ── get_tenant_or_guest_context: always-required counterpart ───────────
@pytest.mark.asyncio
async def test_get_tenant_or_guest_context_503s_when_store_is_none():
    with pytest.raises(HTTPException) as exc_info:
        await get_tenant_or_guest_context(_FakeRequest(), config=_guest_config(), store=None)
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_get_tenant_or_guest_context_valid_guest_token_resolves_synthetic_context():
    config = _guest_config()
    token = _mint_guest_token(config)
    result = await get_tenant_or_guest_context(
        _FakeRequest(headers={"authorization": f"Bearer {token}"}), config=config, store=MagicMock(),
    )
    assert result.is_guest is True


@pytest.mark.asyncio
async def test_get_tenant_or_guest_context_valid_tenant_token_resolves_via_store(monkeypatch):
    config = _guest_config()
    token = _mint_tenant_token(config)
    sentinel_context = object()
    resolve_mock = AsyncMock(return_value=sentinel_context)
    monkeypatch.setattr("dependencies.resolve_tenant_context", resolve_mock)
    result = await get_tenant_or_guest_context(
        _FakeRequest(headers={"authorization": f"Bearer {token}"}), config=config, store=MagicMock(),
    )
    assert result is sentinel_context


# ── the two write-guards ────────────────────────────────────────────────
def _real_context() -> TenantContext:
    from services.tenancy.models import Tenant, User
    now = datetime.now(timezone.utc)
    return TenantContext(
        user=User(id="user-1", email="a@example.com", created_at=now),
        tenant=Tenant(id="tenant-1", name="Acme", default_dataset_id="acme-archive", created_at=now),
        is_guest=False,
    )


def test_require_non_guest_blocks_guest_and_passes_real_tenant():
    with pytest.raises(HTTPException) as exc_info:
        require_non_guest(build_guest_tenant_context(_guest_config()))
    assert exc_info.value.status_code == 403

    real = _real_context()
    assert require_non_guest(real) is real


def test_require_non_guest_optional_blocks_guest_passes_real_and_none():
    with pytest.raises(HTTPException) as exc_info:
        require_non_guest_optional(build_guest_tenant_context(_guest_config()))
    assert exc_info.value.status_code == 403

    real = _real_context()
    assert require_non_guest_optional(real) is real
    assert require_non_guest_optional(None) is None


# ── routes/guest_routes.py ──────────────────────────────────────────────
def test_guest_session_503s_when_not_configured():
    with pytest.raises(HTTPException) as exc_info:
        guest_session(config=_guest_config(enabled=False))
    assert exc_info.value.status_code == 503


def test_guest_session_mints_a_verifiable_guest_role_token():
    config = _guest_config()
    body = guest_session(config=config)
    assert body["token_type"] == "Bearer"
    resolved = dependencies.verify_token(body["session_token"], config.guest_session_token_secret)
    assert resolved == ("guest", "guest")


# ── middleware/rate_limit.py: guest bucket ──────────────────────────────
async def _call_next(request: Request) -> Response:
    return Response(status_code=200)


def _make_request(path: str = "/search", *, client_host: str = "203.0.113.5", headers: dict | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
        "headers": raw_headers, "client": (client_host, 54321), "query_string": b"",
        "scheme": "http", "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def _clean_hits():
    _hits.clear()
    yield
    _hits.clear()


def test_peek_bearer_role_reads_plaintext_role_without_validating_signature():
    config = _guest_config()
    token = _mint_guest_token(config)
    assert _peek_bearer_role(_make_request(headers={"authorization": f"Bearer {token}"})) == "guest"
    # Tampered signature — peek still reads the role, since it's never
    # verified here; real rejection happens downstream in dependencies.py.
    tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert _peek_bearer_role(_make_request(headers={"authorization": f"Bearer {tampered}"})) == "guest"
    assert _peek_bearer_role(_make_request()) == ""
    assert _peek_bearer_role(_make_request(headers={"authorization": "Bearer not.a.real.token.at.all"})) == ""


@pytest.mark.asyncio
async def test_guest_bucket_is_separate_from_default_bucket_for_same_ip():
    """A guest token and an ordinary unauthenticated request from the
    same IP must not share a budget — mirrors the sibling
    test_rate_limit_session_check_regression.py's "two tokens don't
    share a budget" case, for the new third bucket."""
    config = _guest_config()
    guest_token = _mint_guest_token(config)
    middleware = RateLimitMiddleware(
        None, limit_per_minute=1, guest_limit_per_15min=1, behind_proxy=False,
    )

    guest_request = _make_request(headers={"authorization": f"Bearer {guest_token}"})
    assert (await middleware.dispatch(guest_request, _call_next)).status_code == 200
    # Second guest request from the same token immediately exhausts the
    # guest bucket's limit of 1.
    assert (await middleware.dispatch(guest_request, _call_next)).status_code == 429

    # An unrelated, unauthenticated request from the *same IP* still has
    # its own default-bucket budget untouched.
    plain_request = _make_request()
    assert (await middleware.dispatch(plain_request, _call_next)).status_code == 200


@pytest.mark.asyncio
async def test_guest_token_falls_back_to_default_bucket_when_guest_limit_not_configured():
    config = _guest_config()
    guest_token = _mint_guest_token(config)
    middleware = RateLimitMiddleware(None, limit_per_minute=5, behind_proxy=False)  # no guest_limit_per_15min
    bucket, limit, window = middleware._bucket_for(
        _make_request(headers={"authorization": f"Bearer {guest_token}"}),
    )
    assert bucket == "default"
    assert window == 60.0
