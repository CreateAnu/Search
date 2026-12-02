"""Tests for scripts/reclassify_photo_library.py's own helper
(_load_image_bytes) — the dual local-path/Drive read used to fetch an
already-indexed photo's bytes for classification
(DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 5). The backfill script's
end-to-end run (argparse -> Postgres -> DocumentPhotoRouter) isn't
covered here — that's a thin wrapper around
services/document_photo_router.py, already covered by
tests/test_document_photo_router.py, plus scripts/doc_indexer.py's own
established (untested-at-this-layer) pattern for driving an async
service from a CLI script.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts.reclassify_photo_library import _load_image_bytes
from utils.exceptions import NotFoundError


def test_load_image_bytes_reads_local_file(tmp_path: Path):
    path = tmp_path / "IMG_0001.jpg"
    path.write_bytes(b"some image bytes")

    assert _load_image_bytes(str(path), drive_storage=None) == b"some image bytes"


def test_load_image_bytes_raises_for_missing_local_file(tmp_path: Path):
    missing = tmp_path / "does_not_exist.jpg"
    with pytest.raises(NotFoundError):
        _load_image_bytes(str(missing), drive_storage=None)


def test_load_image_bytes_raises_when_drive_backed_but_not_configured():
    with pytest.raises(NotFoundError, match="Drive storage isn't configured"):
        _load_image_bytes("drive://abc123", drive_storage=None)


def test_load_image_bytes_downloads_from_drive_when_configured():
    class _FakeDrive:
        def download_bytes(self, file_id: str) -> bytes:
            assert file_id == "abc123"
            return b"drive bytes"

    assert _load_image_bytes("drive://abc123", drive_storage=_FakeDrive()) == b"drive bytes"


def test_load_image_bytes_wraps_drive_storage_error():
    from services.drive_storage import DriveStorageError

    class _FailingDrive:
        def download_bytes(self, file_id: str) -> bytes:
            raise DriveStorageError("file not found in Drive")

    with pytest.raises(NotFoundError, match="file not found in Drive"):
        _load_image_bytes("drive://gone", drive_storage=_FailingDrive())
