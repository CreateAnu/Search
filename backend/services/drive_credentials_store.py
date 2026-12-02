"""Per-user Google Drive OAuth credentials — the multi-tenant equivalent
of the single GOOGLE_OAUTH_TOKEN_FILE the existing single-tenant path
(services/drive_storage.py + scripts/drive_auth_setup.py) reads.

One row per signed-up user, keyed by their stable Google account id
(the `sub` claim from Google's userinfo endpoint — see
controllers/drive_auth_controller.py, which is the only writer of this
table). access_token/refresh_token are encrypted at rest (utils/crypto.py)
before they ever reach Postgres; every read here returns them already
decrypted, so no call site outside this module ever handles ciphertext.

Table is created idempotently by ensure_table(), the same pattern
PGVectorClient.get_or_create_collection uses for the vector tables —
see app.py's lifespan for where this gets called at startup. No
separate migration tool; this codebase doesn't use one (see
AGENTS.md Sec.1) — every schema change here should stay a `CREATE TABLE
IF NOT EXISTS` / idempotent `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`,
matching pg_vector_store.py's own convention.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from psycopg_pool import AsyncConnectionPool

from utils.crypto import decrypt_str, encrypt_str


@dataclass
class DriveCredentialRecord:
    google_user_id: str
    email: str
    access_token: str          # decrypted — never the raw DB value
    refresh_token: str         # decrypted — never the raw DB value
    expiry: Optional[datetime]
    root_folder_id: Optional[str]


class DriveCredentialsStore:
    """Wraps the same AsyncConnectionPool PGVectorClient owns (see
    PGVectorClient.pool) — this is a plain relational table, not a
    vector collection, so it's created/queried directly here rather
    than going through get_or_create_collection."""

    def __init__(self, pool: AsyncConnectionPool, encryption_key: str):
        self._pool = pool
        self._key = encryption_key

    async def ensure_table(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS user_drive_credentials ("
                "google_user_id TEXT PRIMARY KEY, "
                "email TEXT NOT NULL, "
                "access_token TEXT NOT NULL, "
                "refresh_token TEXT NOT NULL, "
                "expiry TIMESTAMPTZ, "
                "root_folder_id TEXT, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )

    async def upsert(
        self, *, google_user_id: str, email: str, access_token: str,
        refresh_token: str, expiry: Optional[datetime],
    ) -> None:
        """Called once per OAuth callback (first connect or reconnect).
        root_folder_id is deliberately not set here — it's chicken-and-
        egg (creating that folder needs a working DriveStorage, which
        needs this row to exist first) — see
        controllers/drive_auth_controller.handle_callback, which calls
        set_root_folder separately right after this."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO user_drive_credentials "
                "(google_user_id, email, access_token, refresh_token, expiry, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (google_user_id) DO UPDATE SET "
                "email = EXCLUDED.email, "
                "access_token = EXCLUDED.access_token, "
                # Google only returns a refresh_token on the *first*
                # consent (or when prompt=consent forces re-issue, which
                # build_login_url always sets — but don't rely on that
                # staying true): never let a reconnect that happens not
                # to return one wipe out a still-valid stored one.
                "refresh_token = CASE WHEN EXCLUDED.refresh_token = '' "
                "THEN user_drive_credentials.refresh_token ELSE EXCLUDED.refresh_token END, "
                "expiry = EXCLUDED.expiry, updated_at = now()",
                (
                    google_user_id,
                    email,
                    encrypt_str(access_token, self._key),
                    encrypt_str(refresh_token, self._key) if refresh_token else "",
                    expiry,
                ),
            )

    async def update_tokens(self, google_user_id: str, *, access_token: str, expiry: Optional[datetime]) -> None:
        """Persists a refreshed access token — wired up as DriveStorage's
        on_refresh hook, see dependencies.get_user_drive_storage."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE user_drive_credentials SET access_token = %s, expiry = %s, updated_at = now() "
                "WHERE google_user_id = %s",
                (encrypt_str(access_token, self._key), expiry, google_user_id),
            )

    async def set_root_folder(self, google_user_id: str, root_folder_id: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE user_drive_credentials SET root_folder_id = %s, updated_at = now() "
                "WHERE google_user_id = %s",
                (root_folder_id, google_user_id),
            )

    async def get(self, google_user_id: str) -> Optional[DriveCredentialRecord]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT google_user_id, email, access_token, refresh_token, expiry, root_folder_id "
                "FROM user_drive_credentials WHERE google_user_id = %s",
                (google_user_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        user_id, email, access_token_enc, refresh_token_enc, expiry, root_folder_id = row
        return DriveCredentialRecord(
            google_user_id=user_id,
            email=email,
            access_token=decrypt_str(access_token_enc, self._key) if access_token_enc else "",
            refresh_token=decrypt_str(refresh_token_enc, self._key) if refresh_token_enc else "",
            expiry=expiry,
            root_folder_id=root_folder_id,
        )

    async def delete(self, google_user_id: str) -> None:
        """Disconnect — GET /auth/google/disconnect. Doesn't revoke the
        token at Google's end (a courtesy the user can also do from
        myaccount.google.com/permissions) — just removes our copy."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "DELETE FROM user_drive_credentials WHERE google_user_id = %s",
                (google_user_id,),
            )
