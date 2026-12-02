"""Dataset registry (async — talks to Postgres (pgvector) via a pooled
connection, see services/pg_vector_store.py's PGVectorClient).

A "dataset" is a namespace: two vector-store collections (images/docs —
each its own Postgres table, see PGVectorClient.get_or_create_collection)
plus a side folder holding that dataset's catalog files. Everything else
in the app (services, matchers, repositories) is dataset-agnostic — it
just gets handed the collection/paths for whichever dataset it should
operate on.

This is what makes "unplug one dataset, plug in another" cheap:
switching datasets means opening a different (already-populated) set of
collections, not re-running any embedding model. `merge()` extends that
idea to combining datasets — it copies ids/embeddings/metadatas that
already exist in the source collections into a new target dataset, so
building a merged view never re-embeds a single image or document.

This is the live API's registry — every database-touching method is a
coroutine, since it's built on PGVectorClient's AsyncConnectionPool
(see server.py's lifespan). The CLI pipeline scripts use
`services/sync_dataset_registry.py` instead — same logic, synchronous,
built on SyncPGVectorClient's ConnectionPool (see AGENTS.md Sec.2).
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from utils.exceptions import ValidationError
from services.catalog import RecordCatalog
from services.vector_store import VectorStore

logger = logging.getLogger(__name__)

_DATASET_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,61}[a-zA-Z0-9]$")


def _validate_dataset_id(dataset_id: str) -> str:
    if not dataset_id or not _DATASET_ID_PATTERN.match(dataset_id):
        raise ValidationError(
            "dataset_id must be 3-63 characters: letters, digits, '_' or '-', "
            "starting and ending with a letter or digit"
        )
    return dataset_id


@dataclass(frozen=True)
class DatasetContext:
    """Everything a service bundle needs to operate on one dataset."""

    dataset_id: str
    image_collection_name: str
    doc_collection_name: str
    image_catalog_file: Path
    doc_catalog_file: Path


@dataclass(frozen=True)
class DatasetInfo:
    dataset_id: str
    image_count: int
    doc_count: int
    created_at: str
    merged_from: tuple

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DeleteStats:
    dataset_id: str
    image_count: int
    doc_count: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class MergeStats:
    target_dataset_id: str
    source_dataset_ids: tuple
    images_copied: int
    docs_copied: int

    def to_dict(self) -> dict:
        return asdict(self)


class DatasetRegistry:
    def __init__(self, pg_client, datasets_dir: Path, *, image_dims: int, doc_dims: int):
        self._client = pg_client
        self._root = datasets_dir
        # Embedding dims are global (same model regardless of which dataset
        # is active — see config.py), so they live here rather than on
        # DatasetContext, and get passed down to CREATE TABLE at
        # collection-open time (see services/pg_vector_store.py — Postgres
        # needs the vector column's width up front; Chroma used to infer
        # it from the first add() call, which Postgres can't do).
        self._image_dims = image_dims
        self._doc_dims = doc_dims

    # ── context / collection access ──────────────────────────────────────

    def get_context(self, dataset_id: str) -> DatasetContext:
        dataset_id = _validate_dataset_id(dataset_id)
        dataset_dir = self._root / dataset_id
        dataset_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_manifest(dataset_dir, dataset_id)
        return DatasetContext(
            dataset_id=dataset_id,
            image_collection_name=f"{dataset_id}__images",
            doc_collection_name=f"{dataset_id}__docs",
            image_catalog_file=dataset_dir / "image_catalog.json",
            doc_catalog_file=dataset_dir / "doc_catalog.json",
        )

    async def open_image_store(self, context: DatasetContext) -> VectorStore:
        return await self._open(context.image_collection_name, self._image_dims)

    async def open_doc_store(self, context: DatasetContext) -> VectorStore:
        return await self._open(context.doc_collection_name, self._doc_dims)

    async def _open(self, collection_name: str, dims: int) -> VectorStore:
        return await self._client.get_or_create_collection(name=collection_name, dims=dims)

    # ── discovery ─────────────────────────────────────────────────────────

    async def dataset_exists(self, dataset_id: str) -> bool:
        """True only if this dataset was already registered/populated —
        never auto-vivify. `get_context()` creates its folder + manifest +
        chroma collections on first touch (that's what makes normal use
        painless), but that same auto-create silently masked a typo'd or
        not-yet-built source id as an empty dataset during merge. This is
        the check that keeps merge (and anything else that must not
        silently operate on "nothing") honest.
        """
        dataset_id = _validate_dataset_id(dataset_id)
        if (self._root / dataset_id / "manifest.json").exists():
            return True
        prefix = f"{dataset_id}__"
        collections = await self._client.list_collections()
        return any(c.name.startswith(prefix) for c in collections)

    async def _discover_dataset_ids(self) -> List[str]:
        """Union of every dataset_id we can find, from two independent
        sources: local `<datasets_dir>/<id>/manifest.json` folders, and
        Postgres collection names (`<id>__images` / `<id>__docs`).

        On a host without a persistent disk (see RENDER_DEPLOY.md's "the
        dataset picker forgets extra datasets across restarts" caveat),
        every restart wipes datasets_dir — the vector data survives fine
        in Postgres, but a dataset with no local manifest.json used to
        vanish from list_datasets() entirely. Scanning Postgres directly
        closes that gap: a dataset that only exists in Postgres now still
        shows up, and get_context() below self-heals its local folder
        the same way it already does for the default dataset.
        """
        ids = set()
        if self._root.exists():
            for dataset_dir in self._root.iterdir():
                if dataset_dir.is_dir():
                    ids.add(dataset_dir.name)

        collections = await self._client.list_collections()
        for collection in collections:
            name = collection.name
            for suffix in ("__images", "__docs"):
                if name.endswith(suffix):
                    ids.add(name[: -len(suffix)])
                    break

        return sorted(ids)

    async def list_datasets(self) -> List[DatasetInfo]:
        infos = []
        for dataset_id in await self._discover_dataset_ids():
            # A folder under datasets_dir that isn't a valid dataset_id
            # (OneDrive/Windows sync artifacts, a stray "New folder", a
            # manually-renamed directory, anything with spaces/leading
            # dots/etc.) used to raise straight out of get_context() here —
            # which doesn't just fail this one folder, it kills the whole
            # list_datasets() call. That call runs at *app startup*
            # (app.py's lifespan) as well as on every GET /datasets, so one
            # bad folder took down the entire app, not just that folder's
            # listing. Skip and log instead — every valid dataset still
            # loads normally.
            try:
                context = self.get_context(dataset_id)
            except ValidationError as exc:
                logger.warning(
                    "skipping invalid dataset id/folder",
                    extra={"dataset_id": dataset_id, "root": str(self._root), "reason": str(exc)},
                )
                continue
            # get_context() above already mkdir's + self-heals manifest.json
            # via _ensure_manifest if this dataset_id was only just
            # discovered from Postgres and had no local folder yet.
            manifest = self._read_manifest(self._root / dataset_id)
            image_store = await self.open_image_store(context)
            doc_store = await self.open_doc_store(context)
            infos.append(DatasetInfo(
                dataset_id=context.dataset_id,
                image_count=await image_store.count(),
                doc_count=await doc_store.count(),
                created_at=manifest.get("created_at", ""),
                merged_from=tuple(manifest.get("merged_from") or ()),
            ))
        return infos

    # ── merge (pure copy of existing vectors — never re-embeds) ──────────

    async def merge(self, source_dataset_ids: List[str], target_dataset_id: str) -> MergeStats:
        if len(set(source_dataset_ids)) < 2:
            raise ValidationError("merge requires at least two distinct source datasets")

        target_dataset_id = _validate_dataset_id(target_dataset_id)
        if target_dataset_id in source_dataset_ids:
            raise ValidationError("target_dataset_id must differ from every source dataset")

        missing = [sid for sid in source_dataset_ids if not await self.dataset_exists(sid)]
        if missing:
            raise ValidationError(
                f"source dataset(s) not found: {', '.join(missing)} — check the exact id "
                f"via list_datasets() (or GET /datasets) before merging. Without this check "
                f"a typo'd id was silently treated as an empty dataset, which is why merges "
                f"could end up with far fewer records than expected."
            )
        if await self.dataset_exists(target_dataset_id):
            raise ValidationError(
                f"target dataset '{target_dataset_id}' already exists — merge always creates "
                f"a brand-new dataset (re-merging into an existing one would overwrite its "
                f"catalog files). Pick an id that isn't in use yet, or delete it first."
            )

        target_context = self.get_context(target_dataset_id)
        target_images = await self.open_image_store(target_context)
        target_docs = await self.open_doc_store(target_context)
        target_image_catalog = RecordCatalog(target_context.image_catalog_file)
        target_doc_catalog = RecordCatalog(target_context.doc_catalog_file)

        images_copied = docs_copied = 0

        for source_id in source_dataset_ids:
            source_context = self.get_context(source_id)
            prefix = f"{source_id}::"

            images_copied += await self._copy_collection(
                await self.open_image_store(source_context), target_images, prefix,
            )
            docs_copied += await self._copy_collection(
                await self.open_doc_store(source_context), target_docs, prefix,
                remap_fields=("file_id",),
            )
            # Catalogs (services/catalog.py) mirror the vector copy above so
            # album/document-library listing and folder/filename search
            # matching work immediately for the merged dataset without
            # needing their own one-time backfill scan. Best-effort: if a
            # source's catalog doesn't exist yet (e.g. it predates this
            # fix and was never read), this is simply a no-op for that
            # source — the target's own backfill-on-first-read still
            # recovers correctly from the vector data copied above.
            self._copy_catalog(RecordCatalog(source_context.image_catalog_file), target_image_catalog, prefix)
            self._copy_catalog(RecordCatalog(source_context.doc_catalog_file), target_doc_catalog, prefix)

        self._write_manifest(target_dataset_id, merged_from=list(source_dataset_ids))

        return MergeStats(
            target_dataset_id=target_dataset_id,
            source_dataset_ids=tuple(source_dataset_ids),
            images_copied=images_copied,
            docs_copied=docs_copied,
        )

    # ── delete (permanent — vectors, catalog files, manifest) ────────────

    async def delete(self, dataset_id: str) -> DeleteStats:
        dataset_id = _validate_dataset_id(dataset_id)
        if not await self.dataset_exists(dataset_id):
            raise ValidationError(f"dataset '{dataset_id}' does not exist")

        context = self.get_context(dataset_id)
        image_store = await self.open_image_store(context)
        doc_store = await self.open_doc_store(context)
        stats = DeleteStats(
            dataset_id=dataset_id,
            image_count=await image_store.count(),
            doc_count=await doc_store.count(),
        )

        for collection_name in (
            context.image_collection_name, context.doc_collection_name,
        ):
            try:
                await self._client.delete_collection(name=collection_name)
            except Exception:
                pass  # collection may never have been created, e.g. a dataset with no docs indexed

        dataset_dir = self._root / dataset_id
        if dataset_dir.exists():
            shutil.rmtree(dataset_dir)

        return stats

    # ── helpers ───────────────────────────────────────────────────────────

    @staticmethod
    async def _copy_collection(source: VectorStore, target: VectorStore, prefix: str,
                                remap_fields: tuple = (), metadata_transform=None) -> int:
        if await source.count() == 0:
            return 0
        data = await source.get_all_with_embeddings()
        ids = [f"{prefix}{record_id}" for record_id in data["ids"]]

        metadatas = []
        for metadata in data["metadatas"]:
            metadata = dict(metadata)
            for field in remap_fields:
                if metadata.get(field):
                    metadata[field] = f"{prefix}{metadata[field]}"
            if metadata_transform:
                metadata = metadata_transform(metadata)
            metadatas.append(metadata)

        await target.upsert(ids=ids, embeddings=data["embeddings"], metadatas=metadatas)
        return len(ids)

    @staticmethod
    def _copy_catalog(source: RecordCatalog, target: RecordCatalog, prefix: str) -> None:
        source_records = source.load()
        if not source_records:
            return
        prefixed = {
            f"{prefix}{file_id}": {**record, "file_id": f"{prefix}{file_id}"}
            for file_id, record in source_records.items()
        }
        target.upsert_many(prefixed)

    def _ensure_manifest(self, dataset_dir: Path, dataset_id: str) -> None:
        if not (dataset_dir / "manifest.json").exists():
            self._write_manifest(dataset_id, merged_from=None)

    def _write_manifest(self, dataset_id: str, merged_from: Optional[list]) -> None:
        dataset_dir = self._root / dataset_id
        dataset_dir.mkdir(parents=True, exist_ok=True)
        existing = self._read_manifest(dataset_dir)
        manifest = {
            "dataset_id": dataset_id,
            "created_at": existing.get("created_at") or datetime.now(timezone.utc).isoformat(),
            "merged_from": merged_from,
        }
        (dataset_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    @staticmethod
    def _read_manifest(dataset_dir: Path) -> dict:
        manifest_path = dataset_dir / "manifest.json"
        if not manifest_path.exists():
            return {}
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
