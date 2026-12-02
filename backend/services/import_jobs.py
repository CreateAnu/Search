"""In-memory tracking for a tenant's Drive folder import — see
routes/drive_import_routes.py's /drive/import-folder (starts one) and
/drive/import-progress (polls one).

Deliberately not persisted anywhere (no table, no Redis) — same lifetime
posture as DatasetSessionManager's bundle cache (services/dataset_session.py):
process-local, lost on restart, and that's fine here because a progress
bar only ever needs to survive one page's polling loop, not a server
restart. If the process restarts mid-import, the import itself is also
gone (it's a plain asyncio task, not a durable job queue) — the frontend's
poll just starts 404ing, which login.html/app.js treat the same as "no
import running" and fall through to a normal load. Rebuilding this on
real infrastructure (a jobs table + a worker) is future work if imports
ever need to survive a restart or span multiple server processes; a
single-operator-scale app doesn't need that yet.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional


@dataclass
class ImportJobStatus:
    tenant_id: str
    dataset_id: str
    total: int
    processed: int = 0
    imported: int = 0
    rejected: int = 0
    failed: int = 0
    # imported (above) split by kind — controllers/drive_import_controller.py's
    # _run_import_batches now imports images and documents through
    # separate pipelines within the same job (see that function's
    # docstring), so a caller that needs to know which grid to refresh
    # (features/profile/profile.js's refreshCurrentGridIfAffected) needs
    # more than the combined total `imported` gives it. Always
    # imported_images + imported_docs == imported.
    imported_images: int = 0
    imported_docs: int = 0
    done: bool = False
    error: Optional[str] = None
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    # Multi-album fields — populated by controllers/drive_import_controller.py's
    # run_import_root_job (POST /drive/import-folder's root-level sibling,
    # and, pre-filtered by new_since, the periodic sync loop,
    # services/drive_sync_worker.py), which imports one
    # *root* folder as several albums (one per immediate subfolder) in a
    # single job. run_import_folder_job (the existing single-folder path)
    # sets folders_total=1 and current_folder=folder_name so old and new
    # callers report through the same shape rather than needing the
    # frontend to branch on which kind of job this is.
    folders_total: int = 0
    folders_done: int = 0
    current_folder: Optional[str] = None
    # "manual" (a person clicked something) vs "auto_sync" (the periodic
    # worker started this one) — surfaced so a poller can tell the two
    # apart if it cares to, e.g. to avoid popping a progress toast for a
    # sync that happened in the background between page loads.
    trigger: str = "manual"

    def to_dict(self) -> dict:
        return {
            "total": self.total, "processed": self.processed, "imported": self.imported,
            "imported_images": self.imported_images, "imported_docs": self.imported_docs,
            "rejected": self.rejected, "failed": self.failed, "done": self.done, "error": self.error,
            "folders_total": self.folders_total, "folders_done": self.folders_done,
            "current_folder": self.current_folder, "trigger": self.trigger,
        }


class ImportJobAlreadyRunningError(Exception):
    pass


class ImportJobStore:
    """One active job per tenant at a time (see start()'s guard) —
    keyed by tenant_id rather than a job_id the frontend would have to
    thread through login.html -> index.html's redirect, since a signed-in
    tenant only ever needs "is *my* import still running", never anyone
    else's. No asyncio.Lock: every method here is synchronous with no
    `await` between reading and writing `self._jobs`, so each call is
    already atomic under asyncio's single-threaded, cooperative
    scheduling — a lock would just be unused ceremony."""

    def __init__(self) -> None:
        self._jobs: Dict[str, ImportJobStatus] = {}

    def start(self, tenant_id: str, dataset_id: str, total: int, trigger: str = "manual") -> ImportJobStatus:
        existing = self._jobs.get(tenant_id)
        if existing is not None and not existing.done:
            raise ImportJobAlreadyRunningError(f"an import is already running for tenant {tenant_id!r}")
        status = ImportJobStatus(tenant_id=tenant_id, dataset_id=dataset_id, total=total, trigger=trigger)
        self._jobs[tenant_id] = status
        return status

    def get(self, tenant_id: str) -> Optional[ImportJobStatus]:
        return self._jobs.get(tenant_id)
