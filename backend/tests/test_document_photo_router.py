"""Tests for services/document_photo_router.py — the photo<->document
conversion path (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md steps 1-2), and
Issue 6 (DRIVE_LABELS_SELECTION_PLAN.md): convert() no longer wraps the
photo in a synthetic PDF — the doc record points straight at the
original image's own bytes."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services.catalog import RecordCatalog
from services.document_photo_router import DocumentPhotoRouter
from services.document_photo_classifier import DocumentPhotoResult


class _FakeDocStore:
    def __init__(self):
        self.upsert = AsyncMock()
        self.delete = AsyncMock()


class _FakeImageStore:
    def __init__(self):
        self.upsert = AsyncMock()


class _FakeTextEmbedder:
    def embed_documents(self, chunks: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in chunks]

    def embed_document(self, chunk: str) -> list[float]:
        return [0.1, 0.2, 0.3]


class _FakeImageEmbedder:
    def __init__(self):
        self.calls: list[bytes] = []

    def embed_image_bytes(self, data: bytes) -> list[float]:
        self.calls.append(data)
        return [0.9, 0.8, 0.7]


class _FailingBatchTextEmbedder:
    """embed_documents always fails, forcing convert()'s per-chunk
    fallback — mirrors DocIndexingService.index_folder's own
    whole-batch-then-per-chunk pattern."""

    def embed_documents(self, chunks: list[str]) -> list[list[float]]:
        raise RuntimeError("batch embed failed")

    def embed_document(self, chunk: str) -> list[float]:
        return [0.5, 0.5, 0.5]


def _router(tmp_path: Path, *, drive_storage=None,
            text_embedder=None) -> tuple[DocumentPhotoRouter, RecordCatalog, _FakeDocStore]:
    catalog = RecordCatalog(tmp_path / "doc_catalog.json")
    store = _FakeDocStore()
    router = DocumentPhotoRouter(
        dataset_id="fam_2020",
        doc_store=store,
        doc_catalog=catalog,
        text_embedder=text_embedder or _FakeTextEmbedder(),
        chunk_size=1200,
        chunk_overlap=200,
        drive_storage=drive_storage,
    )
    return router, catalog, store


def _full_router(tmp_path: Path, *, drive_storage=None):
    """Like _router, but also wired with image-side dependencies —
    everything revert_to_photo needs."""
    doc_catalog = RecordCatalog(tmp_path / "doc_catalog.json")
    image_catalog = RecordCatalog(tmp_path / "image_catalog.json")
    doc_store = _FakeDocStore()
    image_store = _FakeImageStore()
    image_embedder = _FakeImageEmbedder()
    router = DocumentPhotoRouter(
        dataset_id="fam_2020",
        doc_store=doc_store,
        doc_catalog=doc_catalog,
        text_embedder=_FakeTextEmbedder(),
        chunk_size=1200,
        chunk_overlap=200,
        drive_storage=drive_storage,
        image_store=image_store,
        image_catalog=image_catalog,
        image_embedder=image_embedder,
    )
    return router, doc_catalog, doc_store, image_catalog, image_store, image_embedder


# ── convert (photo -> document) ──

@pytest.mark.asyncio
async def test_convert_upserts_doc_record_pointing_at_original_image(tmp_path: Path):
    """No synthetic file gets created anywhere — the doc record's
    filepath/file_id/doc_type are all derived straight from the
    original photo, per Issue 6."""
    router, catalog, store = _router(tmp_path)

    original_path = tmp_path / "photos" / "IMG_0001.jpg"
    source_image = {
        "filepath": str(original_path),
        "filename": "IMG_0001.jpg",
        "folder_name": "Board Minutes 2019",
        "year": "2019",
        "modality": "image",
    }
    record = await router.convert(
        image_bytes=b"irrelevant \xe2\x80\x94 ocr_text is supplied directly",
        filename="IMG_0001.jpg",
        folder_name="Board Minutes 2019",
        year="2019",
        source_image=source_image,
        ocr_text="Minutes of the March 2019 board meeting, called to order at 7pm.",
    )

    assert record is not None
    assert record["source_type"] == "photo"
    assert record["source_image"] == source_image
    assert record["file_id"] == "Board Minutes 2019/IMG_0001.jpg"
    assert record["filepath"] == str(original_path)

    store.upsert.assert_awaited_once()
    _, kwargs = store.upsert.call_args
    assert kwargs["ids"] == ["Board Minutes 2019/IMG_0001.jpg::0000"]
    assert kwargs["metadatas"][0]["chunk_text"].startswith("Minutes of the March")
    assert kwargs["metadatas"][0]["doc_type"] == "jpg"
    assert kwargs["metadatas"][0]["filepath"] == str(original_path)

    assert "Board Minutes 2019/IMG_0001.jpg" in catalog.load()
    # No file of any kind was written by convert() for this photo —
    # the whole point of Issue 6 is that a document-from-a-photo
    # doesn't need one.
    assert not original_path.exists()


@pytest.mark.asyncio
async def test_convert_writes_no_new_files(tmp_path: Path):
    router, _catalog, _store = _router(tmp_path)
    before = set(tmp_path.rglob("*"))

    await router.convert(
        image_bytes=b"irrelevant",
        filename="IMG_0009.png", folder_name="Reunion 2018", year="2018",
        source_image={
            "filepath": str(tmp_path / "photos" / "IMG_0009.png"), "filename": "IMG_0009.png",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
        ocr_text="Some recovered text.",
    )

    after = set(tmp_path.rglob("*"))
    # doc_catalog.json is written by the RecordCatalog itself (expected
    # persistence, unrelated to Issue 6) — nothing else new.
    assert after - before <= {tmp_path / "doc_catalog.json"}


@pytest.mark.asyncio
async def test_convert_returns_none_without_extractable_text(tmp_path: Path):
    """Empty OCR text -> no chunks -> convert must return None (not
    upsert an empty document), so the caller falls back to leaving the
    photo as a photo — see IndexingService.index_folder's own handling
    of this."""
    router, catalog, store = _router(tmp_path)

    record = await router.convert(
        image_bytes=b"irrelevant",
        filename="IMG_0002.jpg",
        folder_name="Board Minutes 2019",
        year="2019",
        source_image={
            "filepath": "x", "filename": "IMG_0002.jpg",
            "folder_name": "Board Minutes 2019", "year": "2019", "modality": "image",
        },
        ocr_text="",
    )

    assert record is None
    store.upsert.assert_not_awaited()
    assert catalog.load() == {}


@pytest.mark.asyncio
async def test_convert_falls_back_to_per_chunk_embedding_on_batch_failure(tmp_path: Path):
    router, catalog, store = _router(tmp_path, text_embedder=_FailingBatchTextEmbedder())

    record = await router.convert(
        image_bytes=b"irrelevant",
        filename="IMG_0003.jpg", folder_name="Reunion 2018", year="2018",
        source_image={
            "filepath": "x", "filename": "IMG_0003.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
        ocr_text="A" * 3000,  # no whitespace -> 3 fixed-size chunks
    )

    assert record is not None
    store.upsert.assert_awaited_once()
    _, kwargs = store.upsert.call_args
    assert len(kwargs["ids"]) > 1  # confirms the batch really did split into multiple chunks
    assert all(embedding == [0.5, 0.5, 0.5] for embedding in kwargs["embeddings"])


@pytest.mark.asyncio
async def test_convert_carries_through_drive_backed_source_image_without_uploading(tmp_path: Path):
    """A Drive-backed original photo's filepath/drive_url are copied
    straight onto the new doc record — convert() never uploads anything
    of its own to Drive any more (Issue 6), so a DriveStorage that
    asserts it's never called is enough to prove that."""

    class _FailingDrive:
        def upload_bytes(self, *args, **kwargs):
            raise AssertionError("convert() should never write to Drive (Issue 6)")

    router, catalog, store = _router(tmp_path, drive_storage=_FailingDrive())

    record = await router.convert(
        image_bytes=b"irrelevant",
        filename="IMG_0004.jpg", folder_name="Reunion 2018", year="2018",
        source_image={
            "filepath": "drive://orig123", "filename": "IMG_0004.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
            "drive_url": "https://drive.example/orig123",
        },
        ocr_text="Some recovered text for the drive-backed case.",
    )

    assert record is not None
    assert record["filepath"] == "drive://orig123"
    assert record["drive_url"] == "https://drive.example/orig123"


@pytest.mark.asyncio
async def test_convert_runs_classifier_ocr_when_no_text_supplied(tmp_path: Path, monkeypatch):
    """controllers/admin_controller.py's reclassify_photo_to_document
    never calls classify() first — convert() has to run that same OCR
    pass itself when ocr_text isn't given."""
    import services.document_photo_router as router_module

    calls = []

    def _fake_classify(image_bytes, *, min_words, min_confidence):
        calls.append((image_bytes, min_words, min_confidence))
        return DocumentPhotoResult(
            is_document=True, text="Recognized straight from the classifier.",
            word_count=5, avg_confidence=91.0,
        )

    monkeypatch.setattr(router_module, "classify_document_photo", _fake_classify)
    router, catalog, store = _router(tmp_path)

    record = await router.convert(
        image_bytes=b"raw jpeg bytes",
        filename="IMG_0005.jpg", folder_name="Reunion 2018", year="2018",
        source_image={
            "filepath": "x", "filename": "IMG_0005.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    )

    assert record is not None
    assert calls == [(b"raw jpeg bytes", 12, 60.0)]  # DEFAULT_MIN_WORDS/_CONFIDENCE
    _, kwargs = store.upsert.call_args
    assert kwargs["metadatas"][0]["chunk_text"] == "Recognized straight from the classifier."


@pytest.mark.asyncio
async def test_convert_treats_classifier_failure_as_no_text(tmp_path: Path, monkeypatch):
    """An OcrError from the classifier (unreadable bytes,
    rapidocr_onnxruntime missing) -> classify() returns None (see its
    own docstring) -> convert() treats that as empty text -> None, same
    as any other no-extractable-text case."""
    import services.document_photo_router as router_module
    from utils.exceptions import OcrError

    def _boom(*args, **kwargs):
        raise OcrError("rapidocr_onnxruntime not installed")

    monkeypatch.setattr(router_module, "classify_document_photo", _boom)
    router, catalog, store = _router(tmp_path)

    record = await router.convert(
        image_bytes=b"raw jpeg bytes",
        filename="IMG_0006.jpg", folder_name="Reunion 2018", year="2018",
        source_image={
            "filepath": "x", "filename": "IMG_0006.jpg",
            "folder_name": "Reunion 2018", "year": "2018", "modality": "image",
        },
    )

    assert record is None
    store.upsert.assert_not_awaited()


def test_classify_returns_none_on_ocr_error(tmp_path: Path, monkeypatch):
    """classify_document_photo's own docstring says a setup/input
    problem (unreadable bytes, rapidocr_onnxruntime missing) is a caller
    decision, not an automatic is_document=False — DocumentPhotoRouter's
    documented choice is None, so ingest-time callers treat it as "leave
    as a photo" rather than crash the whole batch."""
    import services.document_photo_router as router_module
    from utils.exceptions import OcrError

    def _boom(*args, **kwargs):
        raise OcrError("rapidocr_onnxruntime not installed")

    monkeypatch.setattr(router_module, "classify_document_photo", _boom)

    router, _catalog, _store = _router(tmp_path)
    assert router.classify(b"not-a-real-image") is None


# ── revert_to_photo (document -> photo) ──

def _converted_source_image(tmp_path: Path, filename: str = "IMG_0001.jpg") -> tuple[dict, Path]:
    """A source_image dict pointing at a real local file on disk, plus
    the file's own path — matches what convert() would have stored had
    it actually run against this file."""
    original_path = tmp_path / "originals" / filename
    original_path.parent.mkdir(parents=True, exist_ok=True)
    original_path.write_bytes(b"original jpeg bytes")
    source_image = {
        "filepath": str(original_path),
        "filename": filename,
        "folder_name": "Board Minutes 2019",
        "year": "2019",
        "modality": "image",
    }
    return source_image, original_path


@pytest.mark.asyncio
async def test_revert_to_photo_restores_image_and_deletes_doc(tmp_path: Path):
    router, doc_catalog, doc_store, image_catalog, image_store, image_embedder = _full_router(tmp_path)
    source_image, original_path = _converted_source_image(tmp_path)

    # Seed the doc record as convert() would have left it — filepath
    # points straight at the original image, the same file source_image
    # itself points at (Issue 6: no separate file of its own).
    doc_record = {
        "file_id": "Board Minutes 2019/IMG_0001.jpg",
        "filepath": str(original_path),
        "chunk_total": 1,
        "source_type": "photo",
        "source_image": source_image,
    }
    doc_catalog.upsert_many({doc_record["file_id"]: doc_record})

    result = await router.revert_to_photo(doc_record=doc_record)

    assert result == source_image
    assert image_embedder.calls == [b"original jpeg bytes"]

    image_store.upsert.assert_awaited_once()
    _, kwargs = image_store.upsert.call_args
    assert kwargs["ids"] == ["Board Minutes 2019/IMG_0001.jpg"]
    assert kwargs["embeddings"] == [[0.9, 0.8, 0.7]]
    assert kwargs["raw_bytes"] == [(b"original jpeg bytes", "image/jpeg")]
    assert "Board Minutes 2019/IMG_0001.jpg" in image_catalog.load()

    doc_store.delete.assert_awaited_once_with(["Board Minutes 2019/IMG_0001.jpg::0000"])
    assert doc_catalog.load() == {}

    # The original photo itself must never be touched — it's the doc
    # record's own filepath too, not a separate file convert() created.
    assert original_path.exists()
    assert original_path.read_bytes() == b"original jpeg bytes"


@pytest.mark.asyncio
async def test_revert_to_photo_rejects_non_photo_source(tmp_path: Path):
    from utils.exceptions import ValidationError

    router, *_rest = _full_router(tmp_path)
    with pytest.raises(ValidationError):
        await router.revert_to_photo(doc_record={"file_id": "x/y.jpg", "source_type": None})


@pytest.mark.asyncio
async def test_revert_to_photo_rejects_missing_source_image(tmp_path: Path):
    from utils.exceptions import ValidationError

    router, *_rest = _full_router(tmp_path)
    with pytest.raises(ValidationError):
        await router.revert_to_photo(doc_record={"file_id": "x/y.jpg", "source_type": "photo"})


@pytest.mark.asyncio
async def test_revert_to_photo_requires_image_dependencies(tmp_path: Path):
    """A router built forward-only (IndexingService.index_folder's and
    scripts/reclassify_photo_library.py's shape — no image_store/
    image_catalog/image_embedder) can't revert anything."""
    router, _catalog, _store = _router(tmp_path)
    with pytest.raises(RuntimeError):
        await router.revert_to_photo(doc_record={
            "file_id": "x/y.jpg", "source_type": "photo",
            "source_image": {"filepath": "z", "filename": "z", "folder_name": "x", "year": "2019"},
        })


@pytest.mark.asyncio
async def test_revert_to_photo_raises_not_found_when_original_missing(tmp_path: Path):
    from utils.exceptions import NotFoundError

    router, doc_catalog, _doc_store, *_rest = _full_router(tmp_path)
    doc_record = {
        "file_id": "x/y.jpg",
        "source_type": "photo",
        "source_image": {
            "filepath": str(tmp_path / "originals" / "gone.jpg"),
            "filename": "gone.jpg", "folder_name": "x", "year": "2019",
        },
    }
    with pytest.raises(NotFoundError):
        await router.revert_to_photo(doc_record=doc_record)


@pytest.mark.asyncio
async def test_revert_to_photo_downloads_from_drive_and_skips_raw_bytes(tmp_path: Path):
    class _FakeDrive:
        def __init__(self):
            self.downloaded: list[str] = []

        def download_bytes(self, file_id: str) -> bytes:
            self.downloaded.append(file_id)
            return b"drive-fetched original bytes"

    drive = _FakeDrive()
    router, doc_catalog, doc_store, image_catalog, image_store, image_embedder = _full_router(
        tmp_path, drive_storage=drive,
    )
    doc_record = {
        "file_id": "Reunion 2018/IMG_0002.jpg",
        "filepath": "drive://orig-photo-id",
        "chunk_total": 1,
        "source_type": "photo",
        "source_image": {
            "filepath": "drive://orig-photo-id",
            "filename": "IMG_0002.jpg", "folder_name": "Reunion 2018", "year": "2018",
            "drive_url": "https://drive.example/orig-photo-id",
        },
    }

    result = await router.revert_to_photo(doc_record=doc_record)

    assert result["filepath"] == "drive://orig-photo-id"
    assert drive.downloaded == ["orig-photo-id"]
    assert image_embedder.calls == [b"drive-fetched original bytes"]

    _, kwargs = image_store.upsert.call_args
    assert kwargs["raw_bytes"] == [None]  # Drive is the byte-level store, not Postgres


@pytest.mark.asyncio
async def test_revert_to_photo_prefers_drive_override_over_routers_own_drive_storage(tmp_path: Path):
    """A signed-in tenant's own connected Drive (resolved per-request by
    dependencies.get_user_drive_storage, threaded in by
    controllers/admin_controller.py's reclassify_document_to_photo) must
    be used over this router's own self._drive_storage — the router's
    own copy is a single, server-global Drive config with no access to
    that tenant's Drive files at all."""
    class _WrongDrive:
        def download_bytes(self, file_id: str) -> bytes:
            raise AssertionError("should never be called — drive_override takes priority")

    class _TenantDrive:
        def __init__(self):
            self.downloaded: list[str] = []

        def download_bytes(self, file_id: str) -> bytes:
            self.downloaded.append(file_id)
            return b"this tenant's own drive-fetched bytes"

    tenant_drive = _TenantDrive()
    router, doc_catalog, doc_store, image_catalog, image_store, image_embedder = _full_router(
        tmp_path, drive_storage=_WrongDrive(),
    )
    doc_record = {
        "file_id": "Reunion 2018/IMG_0002.jpg",
        "filepath": "drive://orig-photo-id",
        "chunk_total": 1,
        "source_type": "photo",
        "source_image": {
            "filepath": "drive://orig-photo-id",
            "filename": "IMG_0002.jpg", "folder_name": "Reunion 2018", "year": "2018",
        },
    }

    await router.revert_to_photo(doc_record=doc_record, drive_override=tenant_drive)

    assert tenant_drive.downloaded == ["orig-photo-id"]
    assert image_embedder.calls == [b"this tenant's own drive-fetched bytes"]


def test_load_photo_bytes_uses_drive_override_when_given(tmp_path: Path):
    router, _catalog, _store = _router(tmp_path)  # no drive_storage at all

    class _TenantDrive:
        def download_bytes(self, file_id: str) -> bytes:
            assert file_id == "abc123"
            return b"tenant bytes"

    assert router.load_photo_bytes("drive://abc123", drive_override=_TenantDrive()) == b"tenant bytes"


def test_load_photo_bytes_raises_when_neither_override_nor_self_configured(tmp_path: Path):
    from utils.exceptions import NotFoundError

    router, _catalog, _store = _router(tmp_path)  # no drive_storage at all
    with pytest.raises(NotFoundError):
        router.load_photo_bytes("drive://abc123")
