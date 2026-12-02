"""Controllers for the four labels routes (DRIVE_LABELS_SELECTION_PLAN.md
Issue 3) — thin, per this codebase's routes/controllers split (see
tenancy_controller.py's own docstring for the same note). Validates
caller input and hands off to services/labels_store.py, which does the
actual persistence.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import HTTPException

from services.labels_store import LabelsStore
from utils.exceptions import ValidationError

# Mirrors the frontend's own limit — TagStore's maxNameLength in
# providers/selection-provider.js — so a name rejected here is rejected
# for the same reason the frontend would already have blocked it, not a
# second, different threshold the user has to discover by trial and error.
_MAX_NAME_LENGTH = 80


def _require_store(store: Optional[LabelsStore]) -> LabelsStore:
    """Defense in depth on top of get_tenant_context's own 503 for a
    signed-in-not-configured deployment (see dependencies.get_labels_store's
    docstring) — should be unreachable in practice, since a store is only
    ever None under the same config.signin_configured=False condition
    that already 503s before a request gets this far."""
    if store is None:
        raise HTTPException(status_code=503, detail="labels aren't available on this deployment")
    return store


async def list_labels(store: Optional[LabelsStore], tenant_id: str) -> List[dict]:
    return await _require_store(store).list_labels(tenant_id)


async def apply_label(store: Optional[LabelsStore], tenant_id: str, raw_name: str, items: List[dict]) -> dict:
    name = (raw_name or "").strip()
    if not name:
        raise ValidationError("label name is required")
    if len(name) > _MAX_NAME_LENGTH:
        raise ValidationError(f"label name too long (max {_MAX_NAME_LENGTH} characters)")
    if not items:
        raise ValidationError("items is required")
    return await _require_store(store).apply_label(tenant_id, name, items)


async def get_label(store: Optional[LabelsStore], tenant_id: str, name: str) -> dict:
    return await _require_store(store).get_label(tenant_id, name)


async def delete_label(store: Optional[LabelsStore], tenant_id: str, name: str) -> dict:
    return await _require_store(store).delete_label(tenant_id, name)
