"""Small request-parsing helpers shared by multiple controllers.

Every route accepts an optional `dataset_id` (JSON field or query
param); when omitted it falls back to whichever dataset is currently
"active" on the session manager, so a single running server can hold
many independent, already-indexed datasets and switch between them
without reloading any model or re-embedding anything.

Some operations are inherently single-target — indexing a folder,
viewing one album's photos — and use the singular `dataset_id_from_*`
helpers below, falling back to the *first* active dataset when the
caller doesn't specify one.

Others (Text/Image/Doc search, Album browsing) can fan out across every
active dataset at once, and use the plural `dataset_ids_from_*` helpers:
they accept either a `dataset_ids` list (explicit multi-dataset scope) or
a single `dataset_id` (explicit single-dataset scope), falling back to
the full active set when neither is given.

`tenant_context` (every helper below takes it as an optional last
argument): when a caller passes a resolved TenantContext (see
dependencies.require_tenant_context), that overrides everything above —
the returned dataset_id(s) is always exactly that tenant's own
default_dataset_id, and any dataset_id/dataset_ids the request body or
query string tried to name is ignored outright. This is what actually
closes the isolation gap V2_MULTI_TENANCY_PLAN.md's Step 4 describes: a
signed-in tenant can no longer reach another tenant's (or the shared
single-admin pool's) data by naming a different id, and can no longer
silently inherit whatever datasets happen to be globally "active" on
this server process from someone else's earlier request (see
services/dataset_session.py's module docstring on why "active" is
process-wide, not per-caller). When tenant_context is None — sign-in
isn't configured on this deployment, or the route doesn't enforce it —
behavior is unchanged from before this parameter existed.

These take plain dicts (parsed query params / form fields / JSON body)
rather than reaching for a framework-global request object — FastAPI has
no Flask-style global `request`, and keeping these framework-agnostic
means routes/*.py stay the only place that touches FastAPI's Request/Query
machinery.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, List, Mapping, Optional

from services.dataset_session import DatasetSessionManager

if TYPE_CHECKING:
    from services.tenancy.tenancy_service import TenantContext


def dataset_id_from_json(
    data: dict, sessions: DatasetSessionManager, tenant_context: "Optional[TenantContext]" = None,
) -> str:
    if tenant_context is not None:
        return tenant_context.tenant.default_dataset_id
    return (data.get("dataset_id") or "").strip() or sessions.active_dataset_id


def dataset_id_from_args(
    args: Mapping[str, str], sessions: DatasetSessionManager, tenant_context: "Optional[TenantContext]" = None,
) -> str:
    if tenant_context is not None:
        return tenant_context.tenant.default_dataset_id
    return (args.get("dataset_id") or "").strip() or sessions.active_dataset_id


def dataset_id_from_form(
    form: Mapping[str, str], sessions: DatasetSessionManager, tenant_context: "Optional[TenantContext]" = None,
) -> str:
    if tenant_context is not None:
        return tenant_context.tenant.default_dataset_id
    return (form.get("dataset_id") or "").strip() or sessions.active_dataset_id


def _explicit_ids_from_list_and_single(raw_list, raw_single: str) -> Optional[List[str]]:
    if isinstance(raw_list, list) and raw_list:
        ids = [str(d).strip() for d in raw_list if str(d).strip()]
        if ids:
            return ids
    single = (raw_single or "").strip()
    return [single] if single else None


def dataset_ids_from_json(
    data: dict, sessions: DatasetSessionManager, tenant_context: "Optional[TenantContext]" = None,
) -> List[str]:
    if tenant_context is not None:
        return [tenant_context.tenant.default_dataset_id]
    explicit = _explicit_ids_from_list_and_single(data.get("dataset_ids"), data.get("dataset_id"))
    return sessions.resolve_dataset_ids(explicit)


def dataset_ids_from_args(
    args: Mapping[str, str], sessions: DatasetSessionManager, tenant_context: "Optional[TenantContext]" = None,
) -> List[str]:
    if tenant_context is not None:
        return [tenant_context.tenant.default_dataset_id]
    raw = args.get("dataset_ids", "") or ""
    raw_list = [d.strip() for d in raw.split(",")] if raw.strip() else None
    explicit = _explicit_ids_from_list_and_single(raw_list, args.get("dataset_id", ""))
    return sessions.resolve_dataset_ids(explicit)


def dataset_ids_from_form(
    form: Mapping[str, str], sessions: DatasetSessionManager, tenant_context: "Optional[TenantContext]" = None,
) -> List[str]:
    if tenant_context is not None:
        return [tenant_context.tenant.default_dataset_id]
    raw = form.get("dataset_ids", "") or ""
    raw_list = [d.strip() for d in raw.split(",")] if raw.strip() else None
    explicit = _explicit_ids_from_list_and_single(raw_list, form.get("dataset_id", ""))
    return sessions.resolve_dataset_ids(explicit)
