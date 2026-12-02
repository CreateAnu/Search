"""Tests for controllers/admin_controller.py's reclassify_photo_to_document
and reclassify_document_to_photo (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
step 3) — the manual admin-panel override for moving one photo into
Documents (or a converted document back), regardless of what the
classifier's own thresholds would decide.

Uses a fake DatasetSessionManager/DatasetServiceBundle/DocumentPhotoRouter
throughout: the actual conversion/reversion logic (OCR, embedding,
catalog upserts) is services/document_photo_router.py's job, already
covered by tests/test_document_photo_router.py. This file only checks
that the controller functions wire catalog lookups, the router calls,
and store/catalog cleanup together correctly.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from controllers.admin_controller import reclassify_document_to_photo, reclassify_photo_to_document
from services.catalog import RecordCatalog
from utils.exceptions import NotFoundError, ValidationError


class _FakeRouter:
    def __init__(self, convert_returns=None, revert_returns=None, revert_raises=None):
        self.load_photo_bytes_calls: list[tuple] = []  # (filepath, drive_override)
        self.convert_calls: list[dict] = []
        self.revert_calls: list[dict] = []
        self.revert_drive_overrides: list[object] = []
        self._convert_returns = convert_returns
        self._revert_returns = revert_returns
        self._revert_raises = revert_raises

    def load_photo_bytes(self, filepath: str, *, drive_override=None) -> bytes:
        self.load_photo_bytes_calls.append((filepath, drive_override))
        return b"fake photo bytes"

    async def convert(self, *, image_bytes, filename, folder_name, year, source_image):
        self.convert_calls.append({
            "image_bytes": image_bytes, "filename": filename,
            "folder_name": folder_name, "year": year, "source_image": source_image,
        })
        if self._convert_returns is False:
            return None
        return self._convert_returns or {
            "file_id": f"{folder_name}/{filename.rsplit('.', 1)[0]}.pdf", "source_type": "photo",
        }

    async def revert_to_photo(self, *, doc_record, drive_override=None):
        self.revert_calls.append(doc_record)
        self.revert_drive_overrides.append(drive_override)
        if self._revert_raises is not None:
            raise self._revert_raises
        return self._revert_returns or {
            "filepath": "x", "filename": doc_record["source_image"]["filename"],
            "folder_name": doc_record["source_image"]["folder_name"],
            "year": doc_record["source_image"].get("year", ""), "modality": "image",
        }


class _FakeImageStore:
    def __init__(self):
        self.delete = AsyncMock()


class _FakeBundle:
    def __init__(self, tmp_path, router=None):
        self.image_catalog = RecordCatalog(tmp_path / "image_catalog.json")
        self.doc_catalog = RecordCatalog(tmp_path / "doc_catalog.json")
        self.image_store = _FakeImageStore()
        self.document_photo_router = router or _FakeRouter()


class _FakeSessions:
    def __init__(self, bundle):
        self.active_dataset_id = "fam_2020"
        self._bundle = bundle

    async def get_or_build(self, dataset_id: str):
        return self._bundle


@pytest.mark.asyncio
async def test_reclassify_photo_to_document_moves_the_record(tmp_path):
    router = _FakeRouter()
    bundle = _FakeBundle(tmp_path, router=router)
    bundle.image_catalog.upsert_many({
        "Reunion 2018/IMG_0001.jpg": {
            "filepath": str(tmp_path / "IMG_0001.jpg"), "filename": "IMG_0001.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    })
    sessions = _FakeSessions(bundle)

    result = await reclassify_photo_to_document(sessions, "fam_2020", "Reunion 2018/IMG_0001.jpg")

    assert result["file_id"] == "Reunion 2018/IMG_0001.pdf"
    assert result["source_type"] == "photo"

    assert router.load_photo_bytes_calls == [(str(tmp_path / "IMG_0001.jpg"), None)]
    assert len(router.convert_calls) == 1
    assert router.convert_calls[0]["folder_name"] == "Reunion 2018"

    bundle.image_store.delete.assert_awaited_once_with(["Reunion 2018/IMG_0001.jpg"])
    assert "Reunion 2018/IMG_0001.jpg" not in bundle.image_catalog.load()


@pytest.mark.asyncio
async def test_reclassify_photo_to_document_passes_drive_storage_through(tmp_path):
    """Regression: routes/tenant_storage_routes.py resolves the signed-in
    tenant's own connected Drive (dependencies.get_user_drive_storage)
    and must actually hand it to load_photo_bytes as drive_override —
    the dataset's own DocumentPhotoRouter has a different, server-global
    DriveStorage with no access to this tenant's Drive files, so
    silently falling back to it (by not passing drive_storage through)
    made a Drive-backed photo un-reclassifiable for every real tenant."""
    router = _FakeRouter()
    bundle = _FakeBundle(tmp_path, router=router)
    bundle.image_catalog.upsert_many({
        "Reunion 2018/IMG_0001.jpg": {
            "filepath": "drive://orig123", "filename": "IMG_0001.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    })
    sessions = _FakeSessions(bundle)
    sentinel_drive_storage = object()

    await reclassify_photo_to_document(
        sessions, "fam_2020", "Reunion 2018/IMG_0001.jpg", drive_storage=sentinel_drive_storage,
    )

    assert router.load_photo_bytes_calls == [("drive://orig123", sentinel_drive_storage)]


@pytest.mark.asyncio
async def test_reclassify_photo_to_document_requires_file_id(tmp_path):
    sessions = _FakeSessions(_FakeBundle(tmp_path))
    with pytest.raises(ValidationError):
        await reclassify_photo_to_document(sessions, "fam_2020", "")


@pytest.mark.asyncio
async def test_reclassify_photo_to_document_raises_not_found_for_unknown_file(tmp_path):
    sessions = _FakeSessions(_FakeBundle(tmp_path))
    with pytest.raises(NotFoundError):
        await reclassify_photo_to_document(sessions, "fam_2020", "Reunion 2018/does_not_exist.jpg")


@pytest.mark.asyncio
async def test_reclassify_photo_to_document_refuses_when_conversion_yields_no_text(tmp_path):
    """convert() returning None (e.g. OCR not configured) must not
    delete the working image record — see DocumentPhotoRouter.convert's
    own docstring for why."""
    router = _FakeRouter(convert_returns=False)
    bundle = _FakeBundle(tmp_path, router=router)
    bundle.image_catalog.upsert_many({
        "Reunion 2018/IMG_0001.jpg": {
            "filepath": str(tmp_path / "IMG_0001.jpg"), "filename": "IMG_0001.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    })
    sessions = _FakeSessions(bundle)

    with pytest.raises(ValidationError):
        await reclassify_photo_to_document(sessions, "fam_2020", "Reunion 2018/IMG_0001.jpg")

    bundle.image_store.delete.assert_not_awaited()
    assert "Reunion 2018/IMG_0001.jpg" in bundle.image_catalog.load()


@pytest.mark.asyncio
async def test_reclassify_document_to_photo_moves_the_record(tmp_path):
    router = _FakeRouter()
    bundle = _FakeBundle(tmp_path, router=router)
    doc_record = {
        "file_id": "Reunion 2018/IMG_0001.pdf",
        "source_type": "photo",
        "source_image": {
            "filepath": str(tmp_path / "IMG_0001.jpg"), "filename": "IMG_0001.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    }
    bundle.doc_catalog.upsert_many({doc_record["file_id"]: doc_record})
    sessions = _FakeSessions(bundle)

    result = await reclassify_document_to_photo(sessions, "fam_2020", "Reunion 2018/IMG_0001.pdf")

    assert result["file_id"] == "Reunion 2018/IMG_0001.jpg"
    assert result["source_type"] == "image"
    assert len(router.revert_calls) == 1
    assert router.revert_calls[0]["file_id"] == "Reunion 2018/IMG_0001.pdf"


@pytest.mark.asyncio
async def test_reclassify_document_to_photo_passes_drive_storage_through(tmp_path):
    """Same regression as reclassify_photo_to_document above, for the
    reverse direction."""
    router = _FakeRouter()
    bundle = _FakeBundle(tmp_path, router=router)
    doc_record = {
        "file_id": "Reunion 2018/IMG_0001.jpg",
        "source_type": "photo",
        "source_image": {
            "filepath": "drive://orig123", "filename": "IMG_0001.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    }
    bundle.doc_catalog.upsert_many({doc_record["file_id"]: doc_record})
    sessions = _FakeSessions(bundle)
    sentinel_drive_storage = object()

    await reclassify_document_to_photo(
        sessions, "fam_2020", "Reunion 2018/IMG_0001.jpg", drive_storage=sentinel_drive_storage,
    )

    assert router.revert_drive_overrides == [sentinel_drive_storage]


@pytest.mark.asyncio
async def test_reclassify_document_to_photo_raises_not_found_for_unknown_file(tmp_path):
    sessions = _FakeSessions(_FakeBundle(tmp_path))
    with pytest.raises(NotFoundError):
        await reclassify_document_to_photo(sessions, "fam_2020", "Reunion 2018/does_not_exist.pdf")


@pytest.mark.asyncio
async def test_reclassify_document_to_photo_propagates_router_validation_error(tmp_path):
    """A document with source_type != "photo" (a real uploaded PDF) has
    nothing to revert to — DocumentPhotoRouter.revert_to_photo raises
    ValidationError for that, and the controller must pass it straight
    through as a 400, not swallow or reword it."""
    router = _FakeRouter(revert_raises=ValidationError("this document did not come from a photo"))
    bundle = _FakeBundle(tmp_path, router=router)
    bundle.doc_catalog.upsert_many({
        "Contracts/lease.pdf": {"file_id": "Contracts/lease.pdf", "source_type": None},
    })
    sessions = _FakeSessions(bundle)

    with pytest.raises(ValidationError):
        await reclassify_document_to_photo(sessions, "fam_2020", "Contracts/lease.pdf")
