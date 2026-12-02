"""GUEST_DEMO_MODE_PLAN.md Phase 5 — "full click-through of every locked
control ... to catch anything that's greyed on the frontend but still
reachable another way (direct API call, keyboard nav, etc.)".

tests/test_guest_mode_regression.py (Phase 1) already pins the *behavior*
of require_non_guest/require_non_guest_optional/get_tenant_context/
get_tenant_or_guest_context as plain functions, called directly. What it
does NOT pin is that every actual route *in the app* is wired to the
right one of those — a route decorator with a typo'd or swapped
dependency would still pass every one of those unit tests untouched. That
gap is exactly "reachable another way (direct API call)": the frontend's
own buttons are all locked (guest-lock-provider.js), but nothing stops
someone from POSTing straight at the backend with a guest bearer token
and skipping the browser entirely — which is the actual scenario a real
attacker (or a curious guest with devtools open) would try, and the one
this file is for.

Two layers, both against the real `routes/*.py` router objects mounted
on a real (if otherwise-unstarted) FastAPI app — never against a
reimplementation of the routing table:

1. `test_every_route_dependency_chain_is_guest_safe` — a static sweep of
   every single route FastAPI knows about (`app.routes`), independent of
   the hand-picked list below. Walks each route's resolved dependant tree
   and asserts: if it depends on `get_tenant_or_guest_context` anywhere
   (the guest-permissive contract) it must ALSO depend on
   `require_non_guest` somewhere in that same tree, unless it's on the
   explicit `_KNOWN_GUEST_READS` allow-list (the label/media reads
   GUEST_DEMO_MODE_PLAN.md §3.3 deliberately opened up). This is what
   catches a *future* route being added on the permissive dependency
   without its own write-guard — the one mistake pattern §3.3's own
   audit flagged as easy to make (list_labels/get_label vs.
   apply_label/delete_label all used to share one dependency).
2. `test_locked_write_routes_403_or_401_a_guest_token_directly` /
   `test_guest_reads_are_not_blocked_by_the_auth_layer` — an actual
   TestClient request against each real route, real guest token minted
   the same way routes/guest_routes.py does, no shortcuts. Confirms the
   thing a curl/devtools user would actually observe, not just what the
   dependency graph implies.

No Postgres, no lifespan: this builds a bare `FastAPI()` and stuffs
`app.state` with the same attributes `app.py`'s lifespan would have set
(mocks where a route's own controller logic would need a real one) —
every route this file exercises either 401/403s before ever touching one
of those mocks (the whole point being tested), or is a deliberately-open
guest read where we only assert the *auth layer* didn't block it, not
that its controller fully succeeds against a mocked store.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config import Settings
from dependencies import (
    get_tenant_context,
    get_tenant_or_guest_context,
    get_user_drive_storage,
    mint_guest_session_token,
    require_non_guest,
)
from routes import (
    album_routes,
    document_routes,
    drive_auth_routes,
    drive_import_routes,
    guest_routes,
    index_routes,
    media_routes,
    search_routes,
    tenant_storage_routes,
)

# ── test app: real routers, no lifespan, no Postgres ────────────────────
def _build_app() -> FastAPI:
    app = FastAPI()
    for router in (
        album_routes.router, document_routes.router, drive_auth_routes.router,
        drive_import_routes.router, guest_routes.router, index_routes.router,
        media_routes.router, search_routes.router, tenant_storage_routes.router,
    ):
        app.include_router(router)

    app.state.config = Settings(
        GUEST_MODE_ENABLED=True,
        GUEST_SESSION_TOKEN_SECRET="real-guest-secret-not-the-default",
        TENANT_SESSION_TOKEN_SECRET="real-tenant-secret-not-the-default",
        DEMO_DATASET_ID="demo-archive",
        GOOGLE_OAUTH_WEB_CLIENT_ID="123-test.apps.googleusercontent.com",
        GOOGLE_OAUTH_WEB_CLIENT_SECRET="test-client-secret",
        GOOGLE_OAUTH_SIGNIN_REDIRECT_URI="https://example.test/auth/signin/callback",
    )
    # Non-None sentinels only — see this module's docstring on why a guest
    # token never actually needs any of these to resolve to
    # build_guest_tenant_context (the HMAC check alone decides that), so a
    # bare MagicMock is enough for every route this file exercises to get
    # *past* the "sign-in isn't configured" 503 branch and into the real
    # guest-vs-real-tenant logic being tested.
    app.state.tenancy_store = MagicMock(name="tenancy_store")
    app.state.labels_store = MagicMock(name="labels_store")
    app.state.sessions = MagicMock(name="sessions")
    app.state.media_service = MagicMock(name="media_service")
    app.state.dataset_registry = MagicMock(name="dataset_registry")
    app.state.import_jobs = MagicMock(name="import_jobs")
    app.state.drive_storage = None
    app.state.drive_credentials_store = None
    return app


@pytest.fixture()
def client():
    app = _build_app()
    # raise_server_exceptions=False: the guest-permitted read routes below
    # WILL blow up past the auth layer (their controllers call real async
    # methods on a plain MagicMock store) — that 500 is expected noise
    # from the mocking, not something this file cares about. What matters
    # is that it's a 500 (got past the guard), never a 401/403 (blocked by
    # it). The locked write routes never reach that code at all — they
    # 401/403 straight out of the dependency layer, before any mock is
    # touched.
    return TestClient(_build_app(), raise_server_exceptions=False)


@pytest.fixture()
def guest_token(client):
    config = client.app.state.config
    return mint_guest_session_token(config)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ── 1. static dependency-graph sweep — catches a future mis-wired route ──
# Routes that are deliberately guest-readable (GUEST_DEMO_MODE_PLAN.md
# §3.3) — the one place a get_tenant_or_guest_context dependant is
# correct WITHOUT a require_non_guest sibling anywhere in the same tree.
_KNOWN_GUEST_READS = {
    ("GET", "/tenant-storage/labels"),
    ("GET", "/tenant-storage/labels/{name}"),
    ("POST", "/doc/raw-ticket"),
}


def _flatten_dependant(dependant):
    """Yields every dependency callable in a route's resolved tree,
    depth-first — FastAPI already builds this tree once at route-
    registration time (route.dependant); this just walks it."""
    for sub in dependant.dependencies:
        yield sub.call
        yield from _flatten_dependant(sub)


def test_every_route_dependency_chain_is_guest_safe():
    """For every route on the app that touches
    get_tenant_or_guest_context (the contract a guest token resolves
    against), either it's on the explicit allow-list above, or
    require_non_guest must appear somewhere in that same route's
    dependency tree. A route added later that reads from the guest-
    permissive dependency without also depending on the write-guard —
    exactly the mistake §3.3's own audit flagged as easy to make — fails
    this test the moment it's registered, before anyone has to notice it
    by hand."""
    app = _build_app()
    offenders = []
    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        calls = set(_flatten_dependant(dependant))
        if get_tenant_or_guest_context not in calls:
            continue
        key = (next(iter(route.methods - {"HEAD"})), route.path)
        if key in _KNOWN_GUEST_READS:
            continue
        if require_non_guest not in calls:
            offenders.append(key)
    assert offenders == [], (
        f"these routes read from the guest-permissive dependency without "
        f"require_non_guest anywhere in their own dependency chain, and "
        f"aren't on the explicit _KNOWN_GUEST_READS allow-list: {offenders}"
    )


# ── 2. real requests, real guest token, real routes ─────────────────────
# (method, path, kwargs-for-client-call) — every route this file's own
# reading of routes/*.py (mirroring GUEST_DEMO_MODE_PLAN.md §3.3's
# enumeration) found on the write surface. Deliberately re-derived from
# the route files directly rather than copied from the plan doc, so this
# doesn't just re-assert what the plan already believed.
_LOCKED_WRITE_ROUTES = [
    # tenant_storage_routes.py — all on get_tenant_context via
    # get_user_drive_storage (or get_tenant_context directly for the
    # labels writes) — a guest token fails signature verification for
    # tenant_session_token_secret and 401s before ever reaching the
    # Drive-connected check.
    ("post", "/tenant-storage/upload/images", dict(files={"files": ("a.jpg", b"x", "image/jpeg")})),
    ("post", "/tenant-storage/upload/documents", dict(files={"files": ("a.pdf", b"x", "application/pdf")})),
    ("post", "/tenant-storage/drive-sync", dict(json={})),
    ("post", "/tenant-storage/images/reclassify", dict(json={"file_id": "x"})),
    ("post", "/tenant-storage/documents/reclassify", dict(json={"file_id": "x"})),
    ("post", "/tenant-storage/images/delete", dict(json={"file_ids": ["x"]})),
    ("post", "/tenant-storage/documents/delete", dict(json={"file_ids": ["x"]})),
    ("post", "/tenant-storage/labels", dict(json={"name": "x", "items": []})),
    ("delete", "/tenant-storage/labels/x", dict()),
    # drive_import_routes.py — all on get_user_drive_storage /
    # get_tenant_context.
    ("post", "/drive/import", dict(json={"folder_name": "x", "files": []})),
    ("post", "/drive/import-documents", dict(json={"folder_name": "x", "files": []})),
    ("post", "/drive/import-folder", dict(json={"folder_id": "x", "folder_name": "x"})),
    ("post", "/drive/import-root", dict(json={"folder_id": "x", "folder_name": "x"})),
    # drive_auth_routes.py — connect/status/disconnect, all on
    # get_tenant_context.
    ("post", "/auth/google/login-ticket", dict()),
    ("get", "/auth/google/status", dict()),
    ("delete", "/auth/google/disconnect", dict()),
    # index_routes.py — require_non_guest_optional.
    ("post", "/index", dict(json={})),
    ("post", "/index/all", dict(json={})),
    ("post", "/index/doc", dict(json={})),
    ("post", "/index/doc/all", dict(json={})),
]


@pytest.mark.parametrize("method,path,kwargs", _LOCKED_WRITE_ROUTES, ids=[p for _, p, _ in _LOCKED_WRITE_ROUTES])
def test_locked_write_routes_403_or_401_a_guest_token_directly(client, guest_token, method, path, kwargs):
    """The literal "direct API call" case Phase 5 calls out: skip the
    (already-locked, already-disabled) frontend button entirely and hit
    the route with a real, freshly-minted guest bearer token. Every one
    of these must never succeed — 401 (rejected before a TenantContext
    ever resolves, e.g. get_tenant_context's strict signature check) or
    403 (resolved to a guest context, then explicitly blocked by
    require_non_guest/require_non_guest_optional) are both "blocked";
    anything else is a guest write actually going through."""
    response = getattr(client, method)(path, headers=_auth(guest_token), **kwargs)
    assert response.status_code in (401, 403), (
        f"{method.upper()} {path} returned {response.status_code} for a guest "
        f"token — expected 401/403. Body: {response.text[:300]}"
    )


# Explicitly allowed reads (GUEST_DEMO_MODE_PLAN.md §3.1/§3.3/§3.5) — a
# guest token must clear the auth layer for these, even though the
# mocked store behind them means the controller itself won't finish
# cleanly (see the client fixture's own comment on why that's fine here).
_GUEST_ALLOWED_READS = [
    ("get", "/tenant-storage/labels", dict()),
    ("get", "/tenant-storage/labels/x", dict()),
    ("post", "/doc/raw-ticket", dict()),
    ("get", "/albums", dict()),
    ("get", "/albums/photos", dict()),
    ("get", "/documents", dict()),
    ("get", "/documents/list", dict()),
    ("post", "/search/text", dict(json={"query": "x"})),
    ("post", "/search/doc", dict(json={"query": "x"})),
]


@pytest.mark.parametrize("method,path,kwargs", _GUEST_ALLOWED_READS, ids=[p for _, p, _ in _GUEST_ALLOWED_READS])
def test_guest_reads_are_not_blocked_by_the_auth_layer(client, guest_token, method, path, kwargs):
    response = getattr(client, method)(path, headers=_auth(guest_token), **kwargs)
    assert response.status_code not in (401, 403), (
        f"{method.upper()} {path} was blocked ({response.status_code}) for a "
        f"guest token, but GUEST_DEMO_MODE_PLAN.md says this read should be "
        f"open to a guest. Body: {response.text[:300]}"
    )


# ── belt-and-suspenders: the guest secret itself never unlocks a write ──
def test_guest_token_signed_with_wrong_secret_still_rejected_everywhere():
    """A malformed/forged token that merely *claims* role=guest (e.g. the
    secret leaked, or someone hand-crafts a JWT-alike) must fail the same
    way any other bad token does — signature verification, not the role
    string, is what require_non_guest's callers ultimately trust. Reuses
    one representative route from each dependency family above."""
    app = _build_app()
    client = TestClient(app, raise_server_exceptions=False)
    forged = "guest.eyJyb2xlIjoiZ3Vlc3QifQ.not-a-real-signature"
    for method, path, kwargs in [
        ("post", "/tenant-storage/labels", dict(json={"name": "x", "items": []})),
        ("post", "/index", dict(json={})),
        ("post", "/tenant-storage/upload/images", dict(files={"files": ("a.jpg", b"x", "image/jpeg")})),
    ]:
        response = getattr(client, method)(path, headers=_auth(forged), **kwargs)
        assert response.status_code in (401, 403), f"{method.upper()} {path} accepted a forged token"
