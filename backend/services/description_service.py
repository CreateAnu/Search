"""Short descriptions for photos and documents: stored with the record,
shown on screen, and mixed into the search vector so their words help
search find the item (see services/description_text.py for how).

A description comes from one of two places, recorded in
`metadata["description_source"]`:
  "user" - typed by the person. Never overwritten by the AI.
  "ai"   - written by the Cloudflare vision model, only ever for a photo
           that has no description yet.

Metadata keys written (all on the vector-store row, so there is no schema
change anywhere): description, description_source, description_w (the
blend weight currently mixed into the vector — present exactly when the
vector contains a description).

Batch jobs (`run_job`) walk the chosen albums one after another and each
album's photos one at a time. Job state is in memory, like the Drive
import jobs (services/import_jobs.py): a restart loses the progress
counter, but not the work — every finished photo is already saved, and
pressing Start again skips photos that have a description.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from services.cloudflare_vision import (
    DAILY_LIMIT_MESSAGE, CloudflareVisionClient, DailyLimitReachedError, DescribeAuthError,
    DescribeError, DescribeNotConfiguredError, DescribeServiceError,
)
from services.description_context import clean_extra_context, combine_context, load_base_context
from services.description_store import DescriptionStore
from services.description_text import apply_description, clean_description
from services.drive_storage import DriveStorage, DriveStorageError
from utils.exceptions import NotFoundError, ValidationError

logger = logging.getLogger(__name__)

_DRIVE_URI_PREFIX = "drive://"
_MAX_CONSECUTIVE_FAILURES = 5

SOURCE_USER = "user"
SOURCE_AI = "ai"


# ── job state ────────────────────────────────────────────────────────────
@dataclass
class DescribeJobStatus:
    tenant_id: str
    dataset_id: str
    total: int
    folders_total: int
    processed: int = 0
    described: int = 0
    failed: int = 0
    folders_done: int = 0
    current_folder: Optional[str] = None
    done: bool = False
    paused: bool = False
    error: Optional[str] = None
    error_code: Optional[str] = None
    cancel_requested: bool = False
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict:
        return {
            "total": self.total, "processed": self.processed, "described": self.described,
            "failed": self.failed, "folders_total": self.folders_total, "folders_done": self.folders_done,
            "current_folder": self.current_folder, "done": self.done, "paused": self.paused,
            # Not named "error": the frontend's API client treats any 2xx body
            # with an "error" key as a failed request.
            "message": self.error, "error_code": self.error_code,
            "running": not self.done,
        }


class DescribeJobAlreadyRunningError(Exception):
    pass


class DescribeJobStore:
    """One job per tenant at a time; same atomicity argument as
    ImportJobStore (no `await` between read and write)."""

    def __init__(self) -> None:
        self._jobs: Dict[str, DescribeJobStatus] = {}

    def start(self, tenant_id: str, dataset_id: str, total: int, folders_total: int) -> DescribeJobStatus:
        existing = self._jobs.get(tenant_id)
        if existing is not None and not existing.done:
            raise DescribeJobAlreadyRunningError("auto description is already running")
        status = DescribeJobStatus(tenant_id, dataset_id, total, folders_total)
        self._jobs[tenant_id] = status
        return status

    def get(self, tenant_id: str) -> Optional[DescribeJobStatus]:
        return self._jobs.get(tenant_id)

    def request_pause(self, tenant_id: str) -> bool:
        status = self._jobs.get(tenant_id)
        if status is None or status.done:
            return False
        status.cancel_requested = True
        return True


def _has_description(meta: dict) -> bool:
    return bool((meta.get("description") or "").strip())


# ── the service ──────────────────────────────────────────────────────────
class DescriptionService:
    def __init__(self, config, embedder, vision: Optional[CloudflareVisionClient], store: DescriptionStore):
        self._config = config
        self._embedder = embedder      # needs embed_text (a TextEmbeddingProvider)
        self._vision = vision
        self._store = store
        self._base_context = load_base_context(
            getattr(config, "describe_context_file", "") or None,
            Path(__file__).resolve().parent.parent / "description_context.md",
        )

    @property
    def configured(self) -> bool:
        return self._vision is not None

    @property
    def max_words(self) -> int:
        return self._config.describe_max_words

    def clean(self, text: Optional[str]) -> str:
        return clean_description(text, self.max_words)

    async def is_enabled(self, tenant_id: str) -> bool:
        return await self._store.get_auto_describe(tenant_id)

    async def set_enabled(self, tenant_id: str, enabled: bool) -> None:
        await self._store.set_auto_describe(tenant_id, enabled)

    async def get_extra_context(self, tenant_id: str) -> str:
        return await self._store.get_extra_context(tenant_id)

    async def set_extra_context(self, tenant_id: str, text) -> str:
        """Save the user's own instructions (empty clears). Returns the
        cleaned text that was stored."""
        cleaned = clean_extra_context(text)
        await self._store.set_extra_context(tenant_id, cleaned)
        return cleaned

    async def daily_limit_reached(self) -> bool:
        return await self._store.used_today() >= self._config.describe_daily_limit

    async def _embed(self, text: str) -> list:
        return await asyncio.to_thread(self._embedder.embed_text, text)

    async def _new_vectors(self, stored_dims: int, old_text: str, old_w, new_text: str):
        """(old_text_vec, new_text_vec) — each None when not needed."""
        old_vec = await self._embed(old_text) if (old_w is not None and old_text) else None
        new_vec = await self._embed(new_text) if new_text else None
        return old_vec, new_vec

    # ── manual / AI write path ───────────────────────────────────────────
    async def set_image_description(self, bundle, file_id: str, text: str, source: str,
                                    only_if_empty: bool = False) -> str:
        """Save (or, with empty text, clear) one photo's description and
        re-blend its search vector. Returns the cleaned text stored.
        `only_if_empty` is what the AI path uses so a description typed in
        the meantime is never overwritten."""
        store = bundle.image_store
        got = await store.get(ids=[file_id], include=["metadatas", "embeddings"])
        if not got["ids"]:
            raise NotFoundError("photo not found")
        meta = dict(got["metadatas"][0])
        stored = got["embeddings"][0]
        old_text = (meta.get("description") or "").strip()
        if only_if_empty and old_text:
            return old_text

        new_text = self.clean(text)
        if new_text == old_text:
            return new_text
        await self._write(store, file_id, meta, stored, old_text, new_text, source,
                          self._config.describe_image_blend)
        return new_text

    async def _write(self, store, row_id, meta, stored, old_text, new_text, source, weight) -> None:
        old_w = meta.get("description_w")
        try:
            old_vec, new_vec = await self._new_vectors(len(stored), old_text, old_w, new_text)
            vector = apply_description(
                stored, old_text_vec=old_vec, old_weight=old_w, new_text_vec=new_vec, new_weight=weight,
            )
            blended = bool(new_text)
        except ValueError:
            # Sizes disagree (a model/dimension mismatch): keep the text
            # visible and searchable by name, but leave the vector alone.
            logger.warning("description vector size mismatch for %s — saved without search blend", row_id)
            vector, blended = list(stored), False
        self._apply_meta(meta, new_text, source, weight if blended else None)
        await store.update_embeddings([row_id], [vector], [meta])

    @staticmethod
    def _apply_meta(meta: dict, text: str, source: str, weight: Optional[float]) -> None:
        if text:
            meta["description"] = text
            meta["description_source"] = source
        else:
            meta.pop("description", None)
            meta.pop("description_source", None)
        if weight is not None:
            meta["description_w"] = weight
        else:
            meta.pop("description_w", None)

    async def set_doc_description(self, bundle, file_id: str, text: str, source: str) -> str:
        """Same as the photo version, applied to every chunk of one
        document (so any chunk's hit shows it and any chunk can match),
        plus the document catalog record the library view reads."""
        store = bundle.doc_store
        got = await store.get(where={"file_id": {"$eq": file_id}}, include=["metadatas", "embeddings"])
        if not got["ids"]:
            raise NotFoundError("document not found")
        new_text = self.clean(text)
        first_meta = got["metadatas"][0]
        old_text = (first_meta.get("description") or "").strip()
        old_w = first_meta.get("description_w")
        if new_text == old_text:
            return new_text

        weight = self._config.describe_doc_blend
        old_vec, new_vec = await self._new_vectors(0, old_text, old_w, new_text)
        ids, vectors, metas = [], [], []
        for row_id, meta, stored in zip(got["ids"], got["metadatas"], got["embeddings"]):
            meta = dict(meta)
            row_w = meta.get("description_w")
            try:
                vector = apply_description(
                    stored, old_text_vec=old_vec, old_weight=row_w, new_text_vec=new_vec, new_weight=weight,
                )
                blended = bool(new_text)
            except ValueError:
                vector, blended = list(stored), False
            self._apply_meta(meta, new_text, source, weight if blended else None)
            ids.append(row_id); vectors.append(vector); metas.append(meta)
        await store.update_embeddings(ids, vectors, metas)

        record = bundle.doc_catalog.load().get(file_id)
        if record is not None:
            record = dict(record)
            if new_text:
                record["description"] = new_text
            else:
                record.pop("description", None)
            bundle.doc_catalog.upsert_many({file_id: record})
        return new_text

    # ── AI path ──────────────────────────────────────────────────────────
    def _require_vision(self) -> CloudflareVisionClient:
        if self._vision is None:
            raise DescribeNotConfiguredError(
                "Auto description isn't set up on this server (CF_ACCOUNT_ID / CF_API_TOKEN are missing)."
            )
        return self._vision

    async def _ai_text(self, image_bytes: bytes, extra_context: str = "") -> str:
        """One Cloudflare call, counted against the day's budget."""
        vision = self._require_vision()
        limit = self._config.describe_daily_limit
        if await self._store.used_today() >= limit:
            raise DailyLimitReachedError(DAILY_LIMIT_MESSAGE)
        try:
            context = combine_context(self._base_context, extra_context)
            raw = await asyncio.to_thread(vision.describe, image_bytes, self.max_words, context)
        except DailyLimitReachedError:
            await self._store.mark_exhausted(limit)
            raise
        await self._store.add_usage()
        text = self.clean(raw)
        if not text:
            raise DescribeServiceError("the model returned no description")
        return text

    @staticmethod
    def _load_bytes(filepath: str, drive: Optional[DriveStorage]) -> bytes:
        if filepath.startswith(_DRIVE_URI_PREFIX):
            if drive is None:
                raise DescribeServiceError("this photo is in Google Drive, which isn't connected")
            try:
                return drive.download_bytes(filepath[len(_DRIVE_URI_PREFIX):])
            except DriveStorageError as exc:
                raise DescribeServiceError(str(exc))
        path = Path(filepath) if filepath else None
        if not path or not path.is_file():
            raise DescribeServiceError("the photo's file could not be found")
        return path.read_bytes()

    async def describe_image(self, bundle, file_id: str, drive: Optional[DriveStorage],
                             only_if_empty: bool = False, tenant_id: Optional[str] = None) -> str:
        """Ask the AI to describe one photo and save the result."""
        self._require_vision()
        got = await bundle.image_store.get(ids=[file_id], include=["metadatas"])
        if not got["ids"]:
            raise NotFoundError("photo not found")
        meta = got["metadatas"][0]
        if only_if_empty and _has_description(meta):
            return meta["description"]
        data = await asyncio.to_thread(self._load_bytes, meta.get("filepath", ""), drive)
        extra = await self._store.get_extra_context(tenant_id) if tenant_id else ""
        text = await self._ai_text(data, extra)
        return await self.set_image_description(bundle, file_id, text, SOURCE_AI, only_if_empty=True)

    # ── albums ───────────────────────────────────────────────────────────
    async def list_albums(self, bundle) -> List[dict]:
        """[{folder_name, total, described}] for the checklist."""
        got = await bundle.image_store.get(include=["metadatas"])
        tally: Dict[str, List[int]] = {}
        for meta in got["metadatas"]:
            folder = meta.get("folder_name")
            if not folder:
                continue
            row = tally.setdefault(folder, [0, 0])
            row[0] += 1
            row[1] += 1 if _has_description(meta) else 0
        return [{"folder_name": f, "total": t, "described": d} for f, (t, d) in sorted(tally.items())]

    async def plan_job(self, bundle, folders: List[str]) -> List[Tuple[str, List[Tuple[str, str]]]]:
        """[(folder, [(photo_id, filepath), ...])] — only photos that have
        no description yet, so a re-run resumes where the last one ended."""
        plan = []
        for folder in folders:
            got = await bundle.image_store.get(where={"folder_name": folder}, include=["metadatas"])
            todo = [(i, m.get("filepath", "")) for i, m in zip(got["ids"], got["metadatas"])
                    if not _has_description(m)]
            todo.sort(key=lambda t: t[1])
            plan.append((folder, todo))
        return plan

    async def run_job(self, bundle, drive: Optional[DriveStorage], plan, status: DescribeJobStatus) -> None:
        """Background task body — see the module docstring. Never raises:
        whatever happens ends up in `status`."""
        consecutive_failures = 0
        try:
            # The user's own instructions, read once: they apply to the
            # whole run, and a change made mid-run starts with the next one.
            extra = await self._store.get_extra_context(status.tenant_id)
            for folder, photos in plan:
                if status.cancel_requested:
                    break
                status.current_folder = folder
                for photo_id, filepath in photos:
                    if status.cancel_requested:
                        break
                    try:
                        data = await asyncio.to_thread(self._load_bytes, filepath, drive)
                        text = await self._ai_text(data, extra)
                        await self.set_image_description(bundle, photo_id, text, SOURCE_AI, only_if_empty=True)
                    except (DailyLimitReachedError, DescribeAuthError, DescribeNotConfiguredError) as exc:
                        # Stops the whole batch; this photo is not counted
                        # as processed because it wasn't attempted to the end.
                        status.error, status.error_code = str(exc), exc.code
                        return
                    except (DescribeError, NotFoundError, ValidationError) as exc:
                        status.failed += 1
                        status.processed += 1
                        consecutive_failures += 1
                        logger.warning("describe failed for %s: %s", photo_id, exc)
                        if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                            status.error = ("Auto description stopped: the description service isn't "
                                            "responding. Try again in a few minutes.")
                            status.error_code = "service"
                            return
                    else:
                        status.described += 1
                        status.processed += 1
                        consecutive_failures = 0
                if not status.cancel_requested:
                    status.folders_done += 1
            status.paused = status.cancel_requested
        except Exception:
            logger.exception("auto description job crashed")
            status.error = "Auto description stopped because of an unexpected error. Try again."
            status.error_code = "internal"
        finally:
            status.current_folder = None
            status.done = True
