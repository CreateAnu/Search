"""Postgres-backed store for the multi-tenancy foundation — users,
tenants, tenant_members, drive_connections.

See V2_MULTI_TENANCY_PLAN.md for the step-by-step build order this
scaffolds; that doc (and this comment, until now) lagged behind the
actual state of the code — see the note below.

`ensure_tables()` is real and safe to call today: plain idempotent
`CREATE TABLE IF NOT EXISTS`, same pattern as
services/pg_vector_store.py and services/drive_credentials_store.py.
It IS called from app.py's lifespan (Steps 1-4 are wired in; the
drive_connections methods below completed Step 4/5), the same way
DriveCredentialsStore.ensure_table() is wired in.

Every method above `drive_connections` support was a deliberate stub —
a real signature and a docstring saying what it needed to do, but
`raise NotImplementedError` — filled in one small, reviewable step at a
time rather than as one wall of code to trust all at once. Don't add
new methods here without adding the matching step to
V2_MULTI_TENANCY_PLAN.md first, so the plan doc doesn't drift out of
sync with what this file actually contains again (see
V1_SCOPE_DECISIONS.md's Item 4 for what happens when a plan doc and the
real code disagree — don't repeat that here).
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from psycopg_pool import AsyncConnectionPool

from services.tenancy.models import DriveConnection, Tenant, TenantMembership, User
from utils.crypto import decrypt_str, encrypt_str


class TenancyStore:
    def __init__(self, pool: AsyncConnectionPool, encryption_key: str):
        self._pool = pool
        # Same Fernet key/module as services/drive_credentials_store.py's
        # DriveCredentialsStore — see utils/crypto.py and
        # config.DRIVE_CREDENTIALS_ENCRYPTION_KEY. drive_connections
        # (Step 4) is what user_drive_credentials becomes, not a new
        # secret category, so it reuses the same key rather than adding
        # a second one.
        self._key = encryption_key

    # ── schema ──────────────────────────────────────────────────────────
    async def ensure_tables(self) -> None:
        """Real, idempotent — safe to call every startup once this is
        wired into app.py's lifespan (Step 1). Creates all four tables
        if missing; a no-op otherwise. Does NOT touch or migrate the
        existing user_drive_credentials table from the earlier
        single-connection OAuth work — see Step 4 for that."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS users ("
                "id UUID PRIMARY KEY DEFAULT gen_random_uuid(), "
                "email TEXT NOT NULL UNIQUE, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS tenants ("
                "id UUID PRIMARY KEY DEFAULT gen_random_uuid(), "
                "name TEXT NOT NULL, "
                "default_dataset_id TEXT, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS tenant_members ("
                "tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE, "
                "user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
                "role TEXT NOT NULL DEFAULT 'owner', "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "PRIMARY KEY (tenant_id, user_id))"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS drive_connections ("
                "id UUID PRIMARY KEY DEFAULT gen_random_uuid(), "
                "tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE, "
                "provider TEXT NOT NULL DEFAULT 'google_drive', "
                "google_account_id TEXT NOT NULL, "
                "google_email TEXT NOT NULL, "
                "access_token TEXT NOT NULL, "
                "refresh_token TEXT NOT NULL, "
                "expiry TIMESTAMPTZ, "
                "root_folder_id TEXT, "
                "status TEXT NOT NULL DEFAULT 'active', "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "UNIQUE (tenant_id, provider, google_account_id))"
            )
            # One row per (tenant, provider, account) — reconnecting the
            # same Google account to the same tenant should update the
            # existing row, not duplicate it. Nothing here stops a tenant
            # from having more than one *different* Google account
            # connected — the plan doc hasn't decided whether the product
            # wants that; this schema just doesn't foreclose it.

    # ── users (Step 1) ─────────────────────────────────────────────────
    async def get_or_create_user(self, email: str) -> User:
        """Step 1. Same upsert-and-return shape as
        services/drive_credentials_store.py's upsert, just returning the
        row instead of nothing. Called from wherever identity is first
        established once real login exists — see the plan doc's Step 2
        note on Google OAuth vs. a separate login."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO users (email) VALUES (%s) "
                "ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email "
                "RETURNING id, email, created_at",
                (email,),
            )
            row = await cur.fetchone()
        user_id, row_email, created_at = row
        return User(id=str(user_id), email=row_email, created_at=created_at)

    async def get_user(self, user_id: str) -> Optional[User]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, email, created_at FROM users WHERE id = %s",
                (user_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        row_id, email, created_at = row
        return User(id=str(row_id), email=email, created_at=created_at)

    # ── tenants + membership (Step 2) ──────────────────────────────────
    async def create_tenant(self, name: str, owner_user_id: str) -> Tenant:
        """Step 2. Two statements, one transaction: INSERT into tenants,
        then INSERT into tenant_members with role='owner' for
        owner_user_id. See get_or_create_default_tenant below for the
        actual call site this exists to serve first."""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "INSERT INTO tenants (name) VALUES (%s) "
                    "RETURNING id, name, default_dataset_id, created_at",
                    (name,),
                )
                row = await cur.fetchone()
                tenant_id, tenant_name, default_dataset_id, created_at = row
                await conn.execute(
                    "INSERT INTO tenant_members (tenant_id, user_id, role) VALUES (%s, %s, 'owner')",
                    (tenant_id, owner_user_id),
                )
        return Tenant(
            id=str(tenant_id), name=tenant_name,
            default_dataset_id=default_dataset_id, created_at=created_at,
        )

    async def get_or_create_default_tenant(self, user_id: str) -> Tenant:
        """Step 2 — the real entry point. Does this user already belong
        to a tenant (SELECT tenants JOIN tenant_members WHERE user_id,
        take the first one — today's model is one tenant per user, so
        "first" is unambiguous)? Return it. Otherwise create_tenant() a
        new one and make them its owner. This is what turns "first
        login" into "has a tenant" — see tenancy_service.py's
        ensure_default_tenant_and_dataset, which wraps this plus the
        dataset-creation half."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT t.id, t.name, t.default_dataset_id, t.created_at "
                "FROM tenants t JOIN tenant_members m ON m.tenant_id = t.id "
                "WHERE m.user_id = %s ORDER BY t.created_at ASC LIMIT 1",
                (user_id,),
            )
            row = await cur.fetchone()
        if row is not None:
            tenant_id, name, default_dataset_id, created_at = row
            return Tenant(id=str(tenant_id), name=name, default_dataset_id=default_dataset_id, created_at=created_at)

        user = await self.get_user(user_id)
        tenant_name = f"{user.email}'s workspace" if user is not None else "New workspace"
        return await self.create_tenant(tenant_name, user_id)

    async def list_tenants_for_user(self, user_id: str) -> List[Tenant]:
        """Step 2, but only needed once a user can belong to more than
        one tenant — fine to leave unimplemented until something beyond
        get_or_create_default_tenant actually needs it."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT t.id, t.name, t.default_dataset_id, t.created_at "
                "FROM tenants t JOIN tenant_members m ON m.tenant_id = t.id "
                "WHERE m.user_id = %s ORDER BY t.created_at ASC",
                (user_id,),
            )
            rows = await cur.fetchall()
        return [
            Tenant(id=str(tenant_id), name=name, default_dataset_id=default_dataset_id, created_at=created_at)
            for tenant_id, name, default_dataset_id, created_at in rows
        ]

    async def add_member(self, tenant_id: str, user_id: str, role: str = "member") -> TenantMembership:
        """Step 2, optional/later — inviting a second person into an
        existing tenant. Not required for the single-owner-per-tenant
        case get_or_create_default_tenant covers."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO tenant_members (tenant_id, user_id, role) VALUES (%s, %s, %s) "
                "ON CONFLICT (tenant_id, user_id) DO UPDATE SET role = EXCLUDED.role",
                (tenant_id, user_id, role),
            )
        return TenantMembership(tenant_id=tenant_id, user_id=user_id, role=role)

    async def set_default_dataset(self, tenant_id: str, dataset_id: str) -> None:
        """Step 2. Called once, right after that tenant's dataset is
        created — see tenancy_service.ensure_default_tenant_and_dataset."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE tenants SET default_dataset_id = %s WHERE id = %s",
                (dataset_id, tenant_id),
            )

    # ── drive connections (Step 4) ─────────────────────────────────────
    # Mirrors services/drive_credentials_store.py's DriveCredentialsStore
    # method-for-method (upsert/get/update_tokens/delete). Step 4 is
    # meant to be "port that class's logic here, tenant_id instead of
    # google_user_id as the scoping key" — not a from-scratch design.
    async def upsert_drive_connection(
        self, *, tenant_id: str, google_account_id: str, google_email: str,
        access_token: str, refresh_token: str, expiry: Optional[datetime],
    ) -> DriveConnection:
        """Step 4 (drive_connections). Same upsert shape as
        services/drive_credentials_store.py's upsert: a reconnect that
        doesn't return a fresh refresh_token (Google only guarantees one
        on first consent) never wipes out a still-valid stored one.
        Keyed by (tenant_id, provider, google_account_id) — see
        ensure_tables' UNIQUE constraint — so reconnecting the same
        Google account to the same tenant updates in place."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO drive_connections "
                "(tenant_id, provider, google_account_id, google_email, access_token, "
                "refresh_token, expiry, status, updated_at) "
                "VALUES (%s, 'google_drive', %s, %s, %s, %s, %s, 'active', now()) "
                "ON CONFLICT (tenant_id, provider, google_account_id) DO UPDATE SET "
                "google_email = EXCLUDED.google_email, "
                "access_token = EXCLUDED.access_token, "
                "refresh_token = CASE WHEN EXCLUDED.refresh_token = '' "
                "THEN drive_connections.refresh_token ELSE EXCLUDED.refresh_token END, "
                "expiry = EXCLUDED.expiry, status = 'active', updated_at = now() "
                "RETURNING id, tenant_id, provider, google_account_id, google_email, "
                "access_token, refresh_token, expiry, root_folder_id, status",
                (
                    tenant_id, google_account_id, google_email,
                    encrypt_str(access_token, self._key),
                    encrypt_str(refresh_token, self._key) if refresh_token else "",
                    expiry,
                ),
            )
            row = await cur.fetchone()
        return self._row_to_connection(row)

    def _row_to_connection(self, row) -> DriveConnection:
        (conn_id, tenant_id, provider, google_account_id, google_email,
         access_token_enc, refresh_token_enc, expiry, root_folder_id, status) = row
        return DriveConnection(
            id=str(conn_id), tenant_id=str(tenant_id), provider=provider,
            google_account_id=google_account_id, google_email=google_email,
            access_token=decrypt_str(access_token_enc, self._key) if access_token_enc else "",
            refresh_token=decrypt_str(refresh_token_enc, self._key) if refresh_token_enc else "",
            expiry=expiry, root_folder_id=root_folder_id, status=status,
        )

    async def get_drive_connection(self, tenant_id: str) -> Optional[DriveConnection]:
        """A tenant has at most one *active* Drive connection today —
        the schema doesn't forbid more than one different Google account
        per tenant (see ensure_tables' comment), but nothing in this
        codebase creates a second one yet, so the oldest active row is
        the unambiguous answer."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, tenant_id, provider, google_account_id, google_email, "
                "access_token, refresh_token, expiry, root_folder_id, status "
                "FROM drive_connections WHERE tenant_id = %s AND status = 'active' "
                "ORDER BY created_at ASC LIMIT 1",
                (tenant_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_connection(row)

    async def update_drive_tokens(self, connection_id: str, *, access_token: str, expiry: Optional[datetime]) -> None:
        """Persists a refreshed access token — wired up as DriveStorage's
        on_refresh hook, see dependencies.get_user_drive_storage."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE drive_connections SET access_token = %s, expiry = %s, updated_at = now() "
                "WHERE id = %s",
                (encrypt_str(access_token, self._key), expiry, connection_id),
            )

    async def set_drive_root_folder(self, connection_id: str, root_folder_id: str) -> None:
        """Mirrors services/drive_credentials_store.py's set_root_folder —
        called once, right after a first connect creates the tenant's
        Drive root folder (see controllers/drive_auth_controller.handle_callback).
        Not one of the four methods the plan doc originally stubbed here,
        but DriveConnection.root_folder_id needs a setter and porting
        drive_credentials_store.py's logic "method-for-method" (per this
        file's own module docstring) means porting this one too."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE drive_connections SET root_folder_id = %s, updated_at = now() WHERE id = %s",
                (root_folder_id, connection_id),
            )

    async def delete_drive_connection(self, tenant_id: str) -> None:
        """Disconnect — DELETE /auth/google/disconnect. Doesn't revoke
        the token at Google's end, same as
        services/drive_credentials_store.py's delete."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "DELETE FROM drive_connections WHERE tenant_id = %s",
                (tenant_id,),
            )
