"""Regression test for the GET /doc/raw sign-in fix.

GET /doc/raw is loaded via a raw URL — a download <a href>, an <iframe
src> for TXT/MD, and pdf.js's own internal fetch for PDF streaming/
thumbnailing — never through fetch(). None of those can attach an
Authorization header, so once sign-in is configured on a deployment,
require_tenant_context's header-only check made every one of those three
things fail closed with "sign-in required" — a raw URL simply has nowhere
to put the header. dependencies.require_tenant_context_or_ticket is the
fix: same header-based auth for anyone who *can* attach one, plus a
short-lived `ticket` query-param fallback (minted via POST /doc/raw-ticket,
a real fetch()) for anyone who can't.

This pins all four states that dependency must resolve correctly.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from dependencies import mint_media_ticket, require_tenant_context_or_ticket
from utils.admin_auth import issue_token, verify_token


class _FakeRequest:
    def __init__(self, headers: dict | None = None):
        self.headers = headers or {}


class _FakeSigninConfig:
    """Just enough of Settings for this dependency: signin_configured
    True, plus the one secret it signs/verifies tickets with.
    guest_mode_configured False — this class exercises the plain
    real-tenant behavior; see _FakeGuestConfig below for the guest
    branch, added alongside GUEST_DEMO_MODE_PLAN.md §3.5's fix."""

    signin_configured = True
    tenant_session_token_secret = "test-secret-not-the-default"
    guest_mode_configured = False


class _FakeNoSigninConfig:
    signin_configured = False
    tenant_session_token_secret = "irrelevant"
    guest_mode_configured = False


class _FakeGuestConfig:
    """Adds guest_mode_configured=True plus the guest secret
    _try_verify_guest_token needs — everything _FakeSigninConfig has,
    plus what §3.5's guest branch reads."""

    signin_configured = True
    tenant_session_token_secret = "test-secret-not-the-default"
    guest_mode_configured = True
    guest_session_token_secret = "test-guest-secret-not-the-default"
    guest_session_token_ttl_minutes = 30.0
    demo_dataset_id = "demo-archive"


@pytest.mark.asyncio
async def test_signin_not_configured_passes_through_unauthenticated():
    """Deployments that never set up OAuth must keep working exactly as
    before this fix — no ticket, no header, no error."""
    result = await require_tenant_context_or_ticket(
        _FakeRequest(), ticket="", config=_FakeNoSigninConfig(), store=MagicMock(),
    )
    assert result is None


@pytest.mark.asyncio
async def test_no_header_no_ticket_401s():
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_context_or_ticket(
            _FakeRequest(), ticket="", config=_FakeSigninConfig(), store=MagicMock(),
        )
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_wrong_ticket_role_rejected():
    """A sign-in bearer token itself (role="tenant_user") — or any other
    role — must never work as a /doc/raw ticket, even though it's signed
    with the same secret. Confirms the role check, not just the signature
    check, actually gates access."""
    config = _FakeSigninConfig()
    wrong_role_ticket = issue_token(
        username="user-1", secret=config.tenant_session_token_secret,
        ttl_minutes=5, role="tenant_user",
    )
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_context_or_ticket(
            _FakeRequest(), ticket=wrong_role_ticket, config=config, store=MagicMock(),
        )
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_valid_ticket_resolves_tenant_context(monkeypatch):
    config = _FakeSigninConfig()
    ticket = mint_media_ticket(config, "user-42")

    sentinel_context = object()
    resolve_mock = AsyncMock(return_value=sentinel_context)
    monkeypatch.setattr("dependencies.resolve_tenant_context", resolve_mock)

    result = await require_tenant_context_or_ticket(
        _FakeRequest(), ticket=ticket, config=config, store=MagicMock(),
    )
    assert result is sentinel_context
    resolve_mock.assert_awaited_once()
    assert resolve_mock.await_args.args[1] == "user-42"


@pytest.mark.asyncio
async def test_valid_header_still_works_without_a_ticket(monkeypatch):
    """The ticket fallback must never replace the ordinary header path —
    /doc/view and anyone hitting /doc/raw directly with a real bearer
    token still authenticate exactly as require_tenant_context always did."""
    config = _FakeSigninConfig()

    monkeypatch.setattr("dependencies.verify_signin_session", lambda token, cfg: "user-7")
    sentinel_context = object()
    resolve_mock = AsyncMock(return_value=sentinel_context)
    monkeypatch.setattr("dependencies.resolve_tenant_context", resolve_mock)

    result = await require_tenant_context_or_ticket(
        _FakeRequest(headers={"authorization": "Bearer some-real-session-token"}),
        ticket="", config=config, store=MagicMock(),
    )
    assert result is sentinel_context
    assert resolve_mock.await_args.args[1] == "user-7"


# ── GUEST_DEMO_MODE_PLAN.md §3.5: the gap this file's suite didn't catch
# the first time around, because doc_raw_ticket wasn't guest-aware yet —
# a guest's own ticket must resolve to the synthetic guest context
# *without* ever touching the store (a guest has no row there to look
# up), and must never be confusable with a real tenant's ticket even
# though both are signed with the same secret. ────────────────────────
def test_mint_media_ticket_guest_variant_carries_the_guest_role():
    config = _FakeGuestConfig()
    ticket = mint_media_ticket(config, "guest", is_guest=True)
    user_id, role = verify_token(ticket, config.tenant_session_token_secret)
    assert user_id == "guest"
    assert role == "media_view_guest"


@pytest.mark.asyncio
async def test_valid_guest_ticket_resolves_synthetic_context_without_the_store(monkeypatch):
    config = _FakeGuestConfig()
    ticket = mint_media_ticket(config, "guest", is_guest=True)

    # If this ever regressed to falling through to the real-tenant
    # resolve_tenant_context path instead of short-circuiting to the
    # synthetic guest context, resolve_mock.assert_not_awaited() below
    # would catch it — a plain MagicMock() store would otherwise just
    # answer anything and mask the regression.
    resolve_mock = AsyncMock()
    monkeypatch.setattr("dependencies.resolve_tenant_context", resolve_mock)

    result = await require_tenant_context_or_ticket(
        _FakeRequest(), ticket=ticket, config=config, store=MagicMock(),
    )
    resolve_mock.assert_not_awaited()
    assert result.is_guest is True
    assert result.tenant.default_dataset_id == "demo-archive"


@pytest.mark.asyncio
async def test_real_tenant_ticket_still_resolves_via_store_when_guest_mode_is_on(monkeypatch):
    """Guest-mode being configured on this deployment must never change
    what a *real* tenant's own ticket does — the two roles stay on
    completely separate paths through this function."""
    config = _FakeGuestConfig()
    ticket = mint_media_ticket(config, "user-42", is_guest=False)

    sentinel_context = object()
    resolve_mock = AsyncMock(return_value=sentinel_context)
    monkeypatch.setattr("dependencies.resolve_tenant_context", resolve_mock)

    result = await require_tenant_context_or_ticket(
        _FakeRequest(), ticket=ticket, config=config, store=MagicMock(),
    )
    assert result is sentinel_context
    assert resolve_mock.await_args.args[1] == "user-42"


@pytest.mark.asyncio
async def test_guest_bearer_header_resolves_synthetic_context_too():
    """The header branch got the same guest-awareness as the ticket
    branch — belt-and-suspenders for anyone hitting /doc/raw directly
    with a guest session token instead of going through the ticket
    dance, even though doc-viewer.js itself always uses the ticket."""
    from dependencies import mint_guest_session_token

    config = _FakeGuestConfig()
    guest_token = mint_guest_session_token(config)
    result = await require_tenant_context_or_ticket(
        _FakeRequest(headers={"authorization": f"Bearer {guest_token}"}),
        ticket="", config=config, store=MagicMock(),
    )
    assert result.is_guest is True


@pytest.mark.asyncio
async def test_guest_ticket_rejected_when_signed_with_a_different_secret():
    """A forged/foreign "media_view_guest"-role token must still fail
    ordinary signature verification before role-checking ever runs —
    this pins that the guest branch didn't accidentally skip the
    signature check verify_token already does."""
    config = _FakeGuestConfig()
    forged = issue_token(username="guest", secret="not-the-real-secret-at-all", ttl_minutes=5, role="media_view_guest")
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_context_or_ticket(
            _FakeRequest(), ticket=forged, config=config, store=MagicMock(),
        )
    assert exc_info.value.status_code == 401
