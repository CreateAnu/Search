"""Tests for the document-photo auto-classification wired into
IndexingService.index_folder (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
step 4) — covers all three ingest paths named in that plan
(controllers/admin_controller.py's upload_images,
controllers/drive_import_controller.py's Drive import, and this
method's own bulk local-folder callers like scripts/load_dataset.py),
since all three funnel through this one method — see
services/dataset_session.py's get_or_build, which is the only place a
real DocumentPhotoRouter gets threaded in.

Uses a fake DocumentPhotoRouter throughout rather than a real one:
whether *classification itself* is accurate is
tests/test_document_photo_classifier.py's job, and whether *conversion*
(OCR -> chunk -> embed -> upsert, pointing at the original image — see
DRIVE_LABELS_SELECTION_PLAN.md Issue 6) is correct is
tests/test_document_photo_router.py's job. This file only checks that
index_folder wires the two together correctly — a routed file is
excluded from image indexing, classify()'s OCR text is passed straight
through to convert() rather than re-derived, a routed conversion that
comes back empty falls back to being indexed as a photo, and
`drive_refs` (when this call came from a Drive-backed upload) is
carried into `source_image` rather than a short-lived local staging
path.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services.catalog import RecordCatalog
from services.document_photo_classifier import DocumentPhotoResult
from services.indexing_service import IndexingService


class _FakeImageStore:
    def __init__(self):
        self.upsert = AsyncMock()

    async def get(self, ids=None, where=None, include=None):
        return {"ids": [], "metadatas": []}


class _FakeEmbedder:
    def embed_image_files(self, paths: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in paths]

    def embed_image_file(self, path: str) -> list[float]:
        return [0.1, 0.2, 0.3]


class _FakeRouter:
    """Classifies any file whose bytes start with b"DOC" as a document
    photo; everything else stays a photo. `convert` just records what it
    was called with rather than doing real PDF/OCR/embedding work."""

    def __init__(self, convert_returns_none: bool = False):
        self.convert_calls: list[dict] = []
        self._convert_returns_none = convert_returns_none

    def classify(self, image_bytes: bytes):
        is_doc = image_bytes.startswith(b"DOC")
        return DocumentPhotoResult(
            is_document=is_doc,
            word_count=20 if is_doc else 0,
            avg_confidence=90.0 if is_doc else 0.0,
            text="some recognized text" if is_doc else "",
        )

    async def convert(self, *, image_bytes, filename, folder_name, year, source_image, ocr_text=None):
        self.convert_calls.append({
            "filename": filename, "folder_name": folder_name,
            "year": year, "source_image": source_image, "ocr_text": ocr_text,
        })
        if self._convert_returns_none:
            return None
        return {"file_id": f"{folder_name}/{filename}", "source_type": "photo"}


@pytest.mark.asyncio
async def test_document_photo_is_routed_and_excluded_from_image_indexing(tmp_path: Path):
    folder = tmp_path / "Reunion 2018"
    folder.mkdir()
    (folder / "IMG_0001.jpg").write_bytes(b"a normal photo, not text")
    (folder / "IMG_0002.jpg").write_bytes(b"DOC a scanned page of text")

    store = _FakeImageStore()
    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    router = _FakeRouter()
    service = IndexingService(store, _FakeEmbedder(), catalog, document_photo_router=router)

    stats = await service.index_folder(folder)

    assert stats.added == 1  # IMG_0001.jpg only
    assert stats.routed_to_documents == 1  # IMG_0002.jpg
    assert stats.failed == 0

    store.upsert.assert_awaited_once()
    _, kwargs = store.upsert.call_args
    assert kwargs["ids"] == ["Reunion 2018/IMG_0001.jpg"]

    assert len(router.convert_calls) == 1
    assert router.convert_calls[0]["filename"] == "IMG_0002.jpg"
    assert router.convert_calls[0]["folder_name"] == "Reunion 2018"
    # classify()'s already-recognized text is passed straight through
    # to convert() — no second, redundant OCR pass (Issue 6).
    assert router.convert_calls[0]["ocr_text"] == "some recognized text"

    catalog_records = catalog.load()
    assert "Reunion 2018/IMG_0001.jpg" in catalog_records
    assert "Reunion 2018/IMG_0002.jpg" not in catalog_records  # never indexed as a photo


@pytest.mark.asyncio
async def test_no_router_configured_behaves_exactly_as_before(tmp_path: Path):
    """Default (document_photo_router=None) — the exact pre-classification
    behavior, regardless of what the file's bytes look like."""
    folder = tmp_path / "Reunion 2018"
    folder.mkdir()
    (folder / "IMG_0001.jpg").write_bytes(b"DOC would classify as a document if checked")

    store = _FakeImageStore()
    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    service = IndexingService(store, _FakeEmbedder(), catalog)  # no router — default None

    stats = await service.index_folder(folder)

    assert stats.added == 1
    assert stats.routed_to_documents == 0
    store.upsert.assert_awaited_once()


@pytest.mark.asyncio
async def test_convert_returning_none_falls_back_to_indexing_as_photo(tmp_path: Path):
    """A photo classified as a document but with no extractable text
    (e.g. OCR not configured — see DocumentPhotoRouter.convert's own
    docstring) must still end up indexed as an ordinary photo, not
    silently dropped."""
    folder = tmp_path / "Reunion 2018"
    folder.mkdir()
    (folder / "IMG_0001.jpg").write_bytes(b"DOC classified as a document but conversion fails")

    store = _FakeImageStore()
    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    router = _FakeRouter(convert_returns_none=True)
    service = IndexingService(store, _FakeEmbedder(), catalog, document_photo_router=router)

    stats = await service.index_folder(folder)

    assert stats.added == 1
    assert stats.routed_to_documents == 0
    assert stats.failed == 0
    store.upsert.assert_awaited_once()
    assert "Reunion 2018/IMG_0001.jpg" in catalog.load()
    assert len(router.convert_calls) == 1  # conversion was attempted, just came back empty


@pytest.mark.asyncio
async def test_drive_ref_carried_into_source_image_instead_of_local_staging_path(tmp_path: Path):
    """When this file was uploaded to Drive (drive_refs given —
    admin_controller.upload_images' shape), the routed photo's
    source_image must point at the Drive file, not the short-lived local
    staging path that gets deleted right after index_folder returns."""
    folder = tmp_path / "Reunion 2018"
    folder.mkdir()
    (folder / "a1b2c3d4_IMG_0001.jpg").write_bytes(b"DOC a scanned page")

    store = _FakeImageStore()
    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    router = _FakeRouter()
    service = IndexingService(store, _FakeEmbedder(), catalog, document_photo_router=router)

    drive_refs = {"a1b2c3d4_IMG_0001.jpg": {"file_id": "drivefile123", "drive_url": "https://drive.example/x"}}
    stats = await service.index_folder(folder, drive_refs=drive_refs)

    assert stats.routed_to_documents == 1
    assert len(router.convert_calls) == 1
    source_image = router.convert_calls[0]["source_image"]
    assert source_image["filepath"] == "drive://drivefile123"
    assert source_image["drive_url"] == "https://drive.example/x"


@pytest.mark.asyncio
async def test_only_new_files_are_classified_not_already_indexed_ones(tmp_path: Path):
    """Classification must run only over files that would otherwise be
    newly indexed — an already-indexed photo is skipped before
    classification even runs, so re-running index_folder never
    retroactively converts an existing photo (that's
    scripts/reclassify_photo_library.py's job, a deliberate one-time
    backfill, not something that happens implicitly on a routine
    re-index)."""
    folder = tmp_path / "Reunion 2018"
    folder.mkdir()
    (folder / "IMG_0001.jpg").write_bytes(b"DOC already indexed as a photo")

    store = _FakeImageStore()
    already_id = "Reunion 2018/IMG_0001.jpg"
    store.get = AsyncMock(return_value={"ids": [already_id], "metadatas": [{"folder_name": "Reunion 2018"}]})

    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    router = _FakeRouter()
    service = IndexingService(store, _FakeEmbedder(), catalog, document_photo_router=router)

    stats = await service.index_folder(folder)

    assert stats.skipped == 1
    assert stats.routed_to_documents == 0
    assert len(router.convert_calls) == 0
    store.upsert.assert_not_awaited()
