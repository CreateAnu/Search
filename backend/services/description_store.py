"""Postgres tables behind auto description: one per-tenant on/off switch
and one per-UTC-day counter of how many photos have been described.

Same shape as services/labels_store.py: idempotent `CREATE TABLE IF NOT
EXISTS` run at startup (see app.py's lifespan, right after the tenancy
tables it references), every method takes `tenant_id` explicitly and the
callers resolve it server-side from the session — never from the request.

The daily counter is global, not per tenant, on purpose: the Cloudflare
free allowance belongs to the one account whose token this server holds,
so every tenant draws from the same pot.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from psycopg_pool import AsyncConnectionPool


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


class DescriptionStore:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def ensure_tables(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS tenant_settings ("
                "tenant_id UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE, "
                "auto_describe BOOLEAN NOT NULL DEFAULT FALSE, "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            await conn.execute(
                "ALTER TABLE tenant_settings ADD COLUMN IF NOT EXISTS extra_context TEXT NOT NULL DEFAULT ''"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS describe_usage ("
                "day DATE PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0)"
            )

    # ── per-tenant switch ────────────────────────────────────────────────
    async def get_auto_describe(self, tenant_id: str) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT auto_describe FROM tenant_settings WHERE tenant_id = %s", (tenant_id,),
            )
            row = await cur.fetchone()
        return bool(row[0]) if row else False

    async def set_auto_describe(self, tenant_id: str, enabled: bool) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO tenant_settings (tenant_id, auto_describe) VALUES (%s, %s) "
                "ON CONFLICT (tenant_id) DO UPDATE SET auto_describe = EXCLUDED.auto_describe, "
                "updated_at = now()",
                (tenant_id, enabled),
            )

    # ── per-tenant extra context (the user's own instructions) ───────────
    async def get_extra_context(self, tenant_id: str) -> str:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT extra_context FROM tenant_settings WHERE tenant_id = %s", (tenant_id,),
            )
            row = await cur.fetchone()
        return row[0] if row and row[0] else ""

    async def set_extra_context(self, tenant_id: str, text: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO tenant_settings (tenant_id, extra_context) VALUES (%s, %s) "
                "ON CONFLICT (tenant_id) DO UPDATE SET extra_context = EXCLUDED.extra_context, "
                "updated_at = now()",
                (tenant_id, text),
            )

    # ── shared daily counter ─────────────────────────────────────────────
    async def used_today(self) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT used FROM describe_usage WHERE day = %s", (utc_today(),))
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def add_usage(self, n: int = 1) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO describe_usage (day, used) VALUES (%s, %s) "
                "ON CONFLICT (day) DO UPDATE SET used = describe_usage.used + EXCLUDED.used",
                (utc_today(), n),
            )

    async def mark_exhausted(self, limit: int) -> None:
        """Cloudflare said the day's allowance is gone: record at least
        `limit` used so nothing else tries again until tomorrow (UTC)."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO describe_usage (day, used) VALUES (%s, %s) "
                "ON CONFLICT (day) DO UPDATE SET used = GREATEST(describe_usage.used, EXCLUDED.used)",
                (utc_today(), limit),
            )
