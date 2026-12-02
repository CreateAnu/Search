"""Background sync for the Drive "sync folder" toggle (POST
/drive/sync-folder) — mirrors into a sync-enabled tenant's dataset
whatever showed up in their connected root *after* it last finished
syncing, and prunes anything removed from Drive since. Two ways this
runs:

  - periodic_drive_sync_loop below: on a fixed interval, walks every
    sync-enabled tenant, one at a time. Started once, as a background
    asyncio task, by app.py's lifespan — only when multi-tenant Drive
    *and* sign-in are both configured (config.multi_tenant_drive_configured
    and config.signin_configured; see that check in app.py rather than
    here, so this module stays a plain "given the pieces, run the loop"
    function with no config-gating logic of its own) — and cancelled
    there too, on shutdown.

  - routes/drive_import_routes.py's GET /drive/sync-check and POST
    /drive/sync-now: an on-demand path for a tenant who doesn't want to
    wait for the next scheduled tick — GET checks whether there's
    anything pending (compute_pending_albums below, no writes at all)
    so the frontend can show a "Sync now" button only when there's
    actually something to sync, and POST runs that same pass right now.
    Both share compute_pending_albums/finish_sync_pass with the
    periodic loop's own sync_one_tenant rather than re-implementing the
    listing/filtering/import/prune steps a second time.

Deliberately does NOT bulk-index whatever was already in the folder the
moment sync was turned on — that's a separate, explicit "index what I
already have" action (POST /drive/import-folder) a tenant runs
themselves; see controllers/drive_import_controller.py's module
docstring for why these two used to be one conflated feature and aren't
anymore. Every pass here lists the connected root the same way a manual
import would (controllers/drive_import_controller.list_importable_tree)
but then runs new_since over the result, keeping only files Drive says
were created after this folder last finished syncing (or after
connection.sync_started_at, if it never has — see
compute_pending_albums), before handing the (possibly much smaller,
possibly empty) remainder to run_import_root_job. Pruning (controllers/
admin_controller.sync_with_drive) is unaffected by this cutoff — a file
this app already indexed getting deleted from Drive is a real change
worth mirroring regardless of when the file was originally created.

One tenant's failure (an expired/revoked token, a Drive outage, a
transient DB error) is caught and logged in the periodic loop, never
allowed to kill the loop or block any other tenant's turn — that loop
runs unattended, with nobody watching a terminal for a stack trace when
it does. The on-demand routes above let a FastAPI 500 surface instead —
there's a person at a button waiting on the result there, unlike the
periodic loop.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from config import Settings
from controllers import admin_controller, drive_import_controller
from dependencies import build_drive_storage_for_connection
from services.dataset_session import DatasetSessionManager
from services.import_jobs import ImportJobAlreadyRunningError, ImportJobStore
from services.tenancy.models import DriveConnection
from services.tenancy.tenancy_store import TenancyStore

logger = logging.getLogger(__name__)


async def compute_pending_albums(drive, connection: DriveConnection) -> list[dict]:
    """Lists the connected sync root and filters it down to just what's
    new since this folder last actually finished syncing — the same
    listing+filtering pass sync_one_tenant below runs before it ever
    calls job_store.start(), factored out so routes/drive_import_routes.
    py's GET /drive/sync-check and POST /drive/sync-now can both call it
    (the former just to count what's pending, the latter to also act on
    the result) without a third copy of this logic. No import job, no
    write of any kind — safe to call as often as a frontend poll loop
    likes.

    Prefers connection.last_synced_at over sync_started_at as the cutoff
    whenever a first sync has actually completed (last_synced_at is None
    until then — see DriveConnection's docstring) — stricter than the
    periodic loop historically compared against, but strictly more
    correct: once a cycle has run, everything at-or-before that moment
    is provably already mirrored (successfully, since mark_drive_synced
    below only stamps last_synced_at after a pass completes without
    raising), so there's no reason to keep re-listing and re-filtering
    files this app already has just because they were created after the
    *original* sync_started_at cutoff. Before the first successful sync,
    same behavior as before: falls back to sync_started_at."""
    albums = await drive_import_controller.list_importable_tree(
        drive, connection.sync_root_folder_id, connection.sync_root_folder_name or "Drive import",
    )
    since = connection.last_synced_at or connection.sync_started_at or datetime.now(timezone.utc)
    return drive_import_controller.new_since(albums, since)


async def finish_sync_pass(
    config: Settings, sessions: DatasetSessionManager, drive, default_dataset_id: str,
    albums: list[dict], status, store: TenancyStore, connection: DriveConnection,
) -> None:
    """The rest of one sync pass, once a caller already has `albums`
    (compute_pending_albums above) and an already-started `status` in
    hand — shared by sync_one_tenant's own periodic-tick call below and
    POST /drive/sync-now (routes/drive_import_routes.py), which needs to
    call job_store.start() itself, synchronously, in the request handler
    — before handing off to a background task — the same
    list-then-start-then-background-import contract POST /drive/import-root
    already uses (see that route's docstring), so its GET
    /drive/import-progress polling works for an on-demand sync exactly
    the way it already does for a manual import. Actually imports
    `albums` (if any), then prunes anything Drive no longer has and
    stamps last_synced_at — same two closing steps sync_one_tenant always
    ran, just pulled out so both callers share one copy of them."""
    if albums:
        await drive_import_controller.run_import_root_job(
            config, sessions, drive, default_dataset_id, albums, status,
        )
    else:
        status.done = True

    # Prune second, after adding — a file that's both newly-added-
    # elsewhere and newly-deleted-elsewhere within the same tick nets out
    # to "not indexed" regardless of order, but pruning first would check
    # against a catalog this same pass was about to update anyway, for
    # no benefit. Unscoped (folder_name="" -> None inside sync_with_drive)
    # rather than per-album: a tenant has exactly one connected Drive
    # account, so every drive://-backed record in their dataset came from
    # it — no risk of pruning a different, unrelated import.
    await admin_controller.sync_with_drive(sessions, default_dataset_id, "", drive_storage=drive)
    await store.mark_drive_synced(connection.id, datetime.now(timezone.utc))


async def sync_one_tenant(
    config: Settings, sessions: DatasetSessionManager, store: TenancyStore, job_store: ImportJobStore,
    connection: DriveConnection, default_dataset_id: str,
) -> None:
    """One full sync pass for one tenant's connected root folder — the
    periodic loop's per-tenant unit of work below, also reachable
    standalone (e.g. from a test, or POST /drive/sync-now's "Sync now"
    button — see routes/drive_import_routes.py, though that route calls
    compute_pending_albums/finish_sync_pass directly rather than this
    wrapper, since it needs the already-started `status` back in its own
    response before this function's background work finishes). Builds
    this tenant's own DriveStorage from their stored credentials
    (build_drive_storage_for_connection — the same credential/refresh-
    hook logic dependencies.get_user_drive_storage uses for a live
    request), mirrors in whatever's new under connection.sync_root_folder_id
    since this folder last finished syncing (compute_pending_albums), then
    prunes anything Drive no longer has (finish_sync_pass).

    Skips this tick (not an error — just returns) if a manual import for
    this tenant happens to be running at the same moment: ImportJobStore
    only allows one job per tenant at a time by design (see
    routes/drive_import_routes.py), and the next periodic tick will
    simply pick this tenant back up rather than queueing or blocking."""
    drive = build_drive_storage_for_connection(config, store, connection)
    albums = await compute_pending_albums(drive, connection)
    total = sum(len(album["files"]) for album in albums)
    try:
        status = job_store.start(connection.tenant_id, default_dataset_id, total=total, trigger="auto_sync")
    except ImportJobAlreadyRunningError:
        return
    await finish_sync_pass(config, sessions, drive, default_dataset_id, albums, status, store, connection)


async def periodic_drive_sync_loop(
    config: Settings, sessions: DatasetSessionManager, store: TenancyStore, job_store: ImportJobStore,
) -> None:
    """Runs forever until cancelled (see app.py's lifespan, which does
    exactly that on shutdown) — sleeps config.drive_sync_interval_minutes,
    then works through every tenant with sync enabled
    (TenancyStore.list_active_drive_syncs), one at a time.

    Sequential, not concurrent: this app's single Postgres pool and
    single embedding provider are already shared with live request
    traffic (see AGENTS.md Sec.4/9), so firing a burst of tenants'
    embedding work at once here would compete with actual users' own
    requests for the same resources for no real benefit — this loop is a
    background convenience, not a latency-sensitive path, so there's no
    reason to optimize it for throughput at the expense of everything
    else running on this process.

    Floors the interval at 60s regardless of config — a safety net
    against DRIVE_SYNC_INTERVAL_MINUTES being misconfigured to something
    tiny (or 0), which would otherwise hammer Drive's API for every
    connected tenant, every few seconds, forever."""
    interval_seconds = max(60.0, config.drive_sync_interval_minutes * 60.0)
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            due = await store.list_active_drive_syncs()
        except Exception:
            logger.exception("[drive-sync] could not list active syncs — will retry next tick")
            continue
        for connection, default_dataset_id in due:
            try:
                await sync_one_tenant(config, sessions, store, job_store, connection, default_dataset_id)
            except Exception:
                logger.exception(
                    "[drive-sync] sync failed for tenant %s — will retry next tick", connection.tenant_id,
                )