"""Postgres-backed store for per-tenant labels (DRIVE_LABELS_SELECTION_PLAN.md
Issue 3) — persists what selection-provider.js's TagStore used to keep only
in an in-memory Map, so a label survives a reload/new session instead of
disappearing the moment the tab closes.

`ensure_tables()` is real and safe to call every startup: plain idempotent
`CREATE TABLE IF NOT EXISTS`, same pattern as
services/tenancy/tenancy_store.py and services/pg_vector_store.py. It's
called from app.py's lifespan right after TenancyStore.ensure_tables() (see
that file's own comment) — the `labels` table's `tenant_id` column
references `tenants(id)`, which only exists once TenancyStore has created
it.

Scoping decision (Issue 3's open question, settled): labels require
sign-in only, not a connected Drive — a label is an app-level organizing
concept, not a Drive one, unlike upload/sync/reclassify in
tenant_storage_routes.py, which all touch Drive-backed storage directly.
Every method below takes tenant_id explicitly and every caller
(controllers/label_controller.py, via routes/tenant_storage_routes.py)
resolves it server-side from the caller's session (get_tenant_context) —
never from the request body — same isolation reasoning as
services/tenancy/tenancy_store.py's own methods.
"""
from __future__ import annotations

from typing import List

from psycopg.types.json import Json
from psycopg_pool import AsyncConnectionPool

from utils.exceptions import NotFoundError


class LabelsStore:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    # ── schema ──────────────────────────────────────────────────────────
    async def ensure_tables(self) -> None:
        """Two tables: `labels` (one row per tenant+name) and
        `label_items` (one row per item carrying a label). An item's
        full hit/doc shape — the same one selection.js's applyTag
        already builds (filename, drive_url, doc_type, etc., see that
        file's own comment on why it's the scoped uid, not the bare
        id) — is stored as JSONB rather than broken into columns, since
        it's read-only display data for the labels browse view
        (features/labels/labels.js), never something this store queries
        or filters on internally."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS labels ("
                "id UUID PRIMARY KEY DEFAULT gen_random_uuid(), "
                "tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE, "
                "name TEXT NOT NULL, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "UNIQUE (tenant_id, name))"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS label_items ("
                "label_id UUID NOT NULL REFERENCES labels(id) ON DELETE CASCADE, "
                "item_id TEXT NOT NULL, "
                "item JSONB NOT NULL, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "PRIMARY KEY (label_id, item_id))"
            )

    # ── reads ───────────────────────────────────────────────────────────
    async def list_labels(self, tenant_id: str) -> List[dict]:
        """[{name, count}] for every label this tenant has created,
        alphabetical — powers features/labels/labels.js's top-level
        browse list."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT l.name, COUNT(li.item_id) AS count "
                "FROM labels l LEFT JOIN label_items li ON li.label_id = l.id "
                "WHERE l.tenant_id = %s "
                "GROUP BY l.id, l.name ORDER BY l.name",
                (tenant_id,),
            )
            rows = await cur.fetchall()
        return [{"name": name, "count": count} for name, count in rows]

    async def get_label(self, tenant_id: str, name: str) -> dict:
        """{"name": str, "items": [...]} — every item this label
        carries, insertion order, mixing both photos and documents once
        Issue 2 has landed (nothing here distinguishes them — that's
        the caller's job, same as applyTag's own doc_type comment).
        Raises NotFoundError if this tenant has no label by this name —
        left to propagate to the app's global NotFoundError handler,
        same 404 shape every other not-found case in this codebase
        gets (see middleware/error_handler.py)."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM labels WHERE tenant_id = %s AND name = %s",
                (tenant_id, name),
            )
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"no label '{name}' for this tenant")
            label_id = row[0]
            cur = await conn.execute(
                "SELECT item FROM label_items WHERE label_id = %s ORDER BY created_at",
                (label_id,),
            )
            item_rows = await cur.fetchall()
        return {"name": name, "items": [item for (item,) in item_rows]}

    # ── writes ──────────────────────────────────────────────────────────
    async def apply_label(self, tenant_id: str, name: str, items: List[dict]) -> dict:
        """Creates `name` for this tenant if it doesn't already exist,
        then upserts every item in `items` onto it — an item already on
        the label just has its stored metadata refreshed in place,
        matching TagStore.add's own "already there? update, don't
        duplicate" behavior (selection-provider.js). Returns
        {"name", "count"} — the label's new total size, same shape
        list_labels' own entries use. Items missing an "id" are
        silently skipped rather than failing the whole call — matches
        applyTag's own defensive `.filter(({ hit }) => Boolean(hit))`
        upstream of this."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO labels (tenant_id, name) VALUES (%s, %s) "
                "ON CONFLICT (tenant_id, name) DO UPDATE SET name = EXCLUDED.name "
                "RETURNING id",
                (tenant_id, name),
            )
            row = await cur.fetchone()
            label_id = row[0]
            for item in items:
                item_id = item.get("id")
                if not item_id:
                    continue
                await conn.execute(
                    "INSERT INTO label_items (label_id, item_id, item) VALUES (%s, %s, %s) "
                    "ON CONFLICT (label_id, item_id) "
                    "DO UPDATE SET item = EXCLUDED.item, updated_at = now()",
                    (label_id, item_id, Json(item)),
                )
            cur = await conn.execute(
                "SELECT COUNT(*) FROM label_items WHERE label_id = %s", (label_id,),
            )
            count_row = await cur.fetchone()
        return {"name": name, "count": count_row[0]}

    async def delete_label(self, tenant_id: str, name: str) -> dict:
        """Removes the label and (via ON DELETE CASCADE on label_items'
        own FK) every item recorded under it — the underlying
        photos/documents those items point to are never touched, only
        the label itself. Raises NotFoundError for an unknown name,
        same as get_label above."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM labels WHERE tenant_id = %s AND name = %s RETURNING id",
                (tenant_id, name),
            )
            row = await cur.fetchone()
        if row is None:
            raise NotFoundError(f"no label '{name}' for this tenant")
        return {"name": name, "deleted": True}
