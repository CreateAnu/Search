"""Data model for multi-tenancy — see V2_MULTI_TENANCY_PLAN.md.

Pure dataclasses, no DB/HTTP concerns — same split as
services/drive_credentials_store.py's DriveCredentialRecord.
tenancy_store.TenancyStore is the only thing that should construct or
read these from Postgres.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass
class User:
    id: str                       # UUID, Postgres-generated (gen_random_uuid())
    email: str
    created_at: datetime


@dataclass
class Tenant:
    id: str                       # UUID, Postgres-generated
    name: str
    # A plain dataset_id string (the same convention
    # services/dataset_registry.py already uses), not a foreign key —
    # this codebase has no formal `datasets` table. A dataset is a
    # naming convention over a few Postgres tables plus a folder on
    # disk (see that module's docstring), not a row anywhere. Adding a
    # real `datasets` table is a reasonable future step but isn't part
    # of this foundation — see the plan doc's "why this shape" section.
    default_dataset_id: Optional[str]
    created_at: datetime


@dataclass
class TenantMembership:
    tenant_id: str
    user_id: str
    role: str                     # "owner" | "member" — see tenancy_store.py's
                                   # ensure_tables for the column default


@dataclass
class DriveConnection:
    """Supersedes services/drive_credentials_store.py's
    DriveCredentialRecord — tenant-scoped instead of user-scoped (a
    tenant owns the Drive connection; today's single member happens to
    be the one who connected it). See V2_MULTI_TENANCY_PLAN.md Step 4."""
    id: str                       # UUID, Postgres-generated
    tenant_id: str
    provider: str                 # "google_drive" today — named for the
                                   # "more connectors later" plan, not
                                   # because a second provider exists yet
    google_account_id: str
    google_email: str
    access_token: str             # decrypted — never the raw DB value
    refresh_token: str            # decrypted — never the raw DB value
    expiry: Optional[datetime]
    root_folder_id: Optional[str]
    status: str                   # "active" | "revoked" | "error"
