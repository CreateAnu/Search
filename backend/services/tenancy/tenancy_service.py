"""Business-logic layer over TenancyStore — see
V2_MULTI_TENANCY_PLAN.md. Routes/controllers should call into here, not
into TenancyStore directly, matching this codebase's existing layering
(routes -> controllers -> services -> store/DB — see e.g.
controllers/admin_controller.py calling services/drive_storage.py).

Steps 1-2 (users, tenants + membership, dataset creation) are
implemented. See V2_MULTI_TENANCY_PLAN.md for what each function does
and Step 3+ for how they get wired into an actual login flow.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from services.dataset_registry import DatasetRegistry
from services.tenancy.models import Tenant, User
from services.tenancy.tenancy_store import TenancyStore


@dataclass
class TenantContext:
    """What every tenant-scoped request needs, resolved once per
    request and threaded through — never a bare dataset_id read
    straight off the request. See V2_MULTI_TENANCY_PLAN.md's isolation
    note (Step 3): every retrieval call should take this, so there's no
    code path where one tenant's request can name another tenant's
    dataset by ID. This is also the concrete fix for the long-standing
    dataset_routes bug noted in V1_SCOPE_DECISIONS.md/STRUCTURE.md — see
    Step 3."""
    user: User
    tenant: Tenant
    # See GUEST_DEMO_MODE_PLAN.md §3.2. False for every context this
    # module builds (resolve_tenant_context always resolves a real,
    # stored user/tenant) — only True for the synthetic context
    # dependencies.build_guest_tenant_context returns for a verified
    # guest-role token. Routes that gate a write should check this
    # (dependencies.require_non_guest) rather than trusting
    # tenant.id == "guest" as a naming convention.
    is_guest: bool = False


async def resolve_tenant_context(store: TenancyStore, user_id: str) -> TenantContext:
    """Step 2/3. The one function every authenticated route should
    depend on (as a FastAPI dependency, once Step 3 wires it in) instead
    of trusting a dataset_id supplied in the request. Loads the user,
    resolves their tenant via get_or_create_default_tenant, returns both
    bundled."""
    user = await store.get_user(user_id)
    if user is None:
        raise ValueError(f"no such user: {user_id!r}")
    tenant = await store.get_or_create_default_tenant(user_id)
    if tenant.default_dataset_id is None:
        # Shouldn't happen on the normal path — the only way to hold a
        # valid session token at all is having completed
        # handle_signin_callback, which always calls
        # ensure_default_tenant_and_dataset (below) before issuing one.
        # This function has no DatasetRegistry to fix it here (see that
        # function's signature) — surface it as a clear error instead of
        # returning a TenantContext a route would then misuse.
        raise ValueError(
            f"tenant {tenant.id!r} for user {user_id!r} has no default_dataset_id — "
            "expected ensure_default_tenant_and_dataset to have set one at sign-in"
        )
    return TenantContext(user=user, tenant=tenant)


async def ensure_default_tenant_and_dataset(
    store: TenancyStore, user: User, registry: DatasetRegistry,
) -> Tenant:
    """Step 2. Signup-time (or first-ever-login-time) setup:

    1. tenant = await store.get_or_create_default_tenant(user.id)
    2. if tenant.default_dataset_id is None:
           create one via the existing DatasetRegistry.get_context() —
           that's this codebase's actual dataset-creation path (see
           services/dataset_registry.py's module docstring: a dataset is
           a naming convention over a few Postgres tables plus a folder
           on disk, materialized on first `get_context()` touch, not a
           row anywhere) — reused here rather than inventing a second
           dataset-creation path.
    3. await store.set_default_dataset(tenant.id, new_dataset_id)

    Returns the tenant with default_dataset_id populated. Idempotent:
    calling this twice for the same user returns the same tenant and
    dataset both times, since get_or_create_default_tenant only ever
    creates a tenant on a user's first call and this only ever assigns
    a dataset when one isn't already set.
    """
    tenant = await store.get_or_create_default_tenant(user.id)
    if tenant.default_dataset_id is not None:
        return tenant

    if registry is None:
        raise ValueError(
            "ensure_default_tenant_and_dataset needs a DatasetRegistry to create "
            "this tenant's first dataset — none was provided"
        )

    # A short, opaque, per-tenant dataset id — never derived from the
    # tenant name (which is free-text and user-editable later) or the
    # tenant's Postgres UUID as-is (DatasetRegistry's _DATASET_ID_PATTERN
    # allows hyphens but a bare UUID starting/containing only hex is fine
    # too; the "tenant-" prefix just makes these recognizable in
    # `GET /datasets` / on disk without decoding a UUID).
    new_dataset_id = f"tenant-{uuid.uuid4().hex[:16]}"
    registry.get_context(new_dataset_id)  # materializes the dataset (folder + manifest) — see docstring above

    await store.set_default_dataset(tenant.id, new_dataset_id)
    return Tenant(
        id=tenant.id, name=tenant.name,
        default_dataset_id=new_dataset_id, created_at=tenant.created_at,
    )
