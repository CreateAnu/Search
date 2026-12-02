"""Regression test for MediaService.resolve_raw_document's Drive-backed
filename_hint requirement.

A Drive-backed filepath (drive://<file_id>) is an opaque id with no
extension of its own — resolve_raw_document has no local Path.suffix to
fall back to the way it does for a real file on disk, so it can only
resolve a MIME type from the caller-supplied `filename_hint`. Omitting
it isn't a graceful "unknown type" — it's an immediate ValidationError
(→ 400 at the HTTP layer, see middleware/error_handler.py), the same
failure whether or not the caller is signed in. This is easy to miss
because get_document (used by POST /doc/view, which always receives a
filename from the frontend's own DocHit data) masks it: metadata loads
fine and reports the correct mime_type, so nothing looks wrong until
GET /doc/raw — the PDF/iframe preview and the grid thumbnail, both of
which must also pass this hint — is actually requested.
"""
from __future__ import annotations

import pytest

from services.media_service import DriveDocSource, MediaService
from utils.exceptions import ValidationError

_DRIVE_FILEPATH = "drive://1CzUJBhPbJuSDQca69bgBZc4OdvGm3o6L"


def _media_service() -> MediaService:
    # None for drive_storage — resolve_raw_document's Drive branch never
    # reads self._drive, only _DOC_MIME_TYPES and the filepath/
    # filename_hint arguments, so this stays unused by every test below.
    return MediaService(thumb_max_px=256, full_image_max_px=1600, doc_preview_chars=2000)


def test_drive_backed_doc_raw_without_filename_hint_raises_validation_error():
    """Pins the exact bug: no filename_hint at all (what loadPdf/the
    <iframe> src used to send) must not silently succeed with some
    fallback mime type — it has to fail loudly enough to explain why the
    preview came back empty, not fail open into serving the wrong type."""
    with pytest.raises(ValidationError):
        _media_service().resolve_raw_document(_DRIVE_FILEPATH, "")


def test_drive_backed_doc_raw_with_filename_hint_resolves_pdf():
    """The fix: passing the document's own real filename (from the
    /doc/view response's `.filename`, or the frontend's own DocHit data)
    lets a Drive-backed PDF resolve exactly like a local one would."""
    source = _media_service().resolve_raw_document(_DRIVE_FILEPATH, "board-minutes-2024.pdf")
    assert isinstance(source, DriveDocSource)
    assert source.mime_type == "application/pdf"
    assert source.file_id == "1CzUJBhPbJuSDQca69bgBZc4OdvGm3o6L"


def test_drive_backed_doc_raw_with_txt_filename_hint_resolves_inline_type():
    source = _media_service().resolve_raw_document(_DRIVE_FILEPATH, "notes.txt")
    assert isinstance(source, DriveDocSource)
    assert source.mime_type == "text/plain"


def test_local_filepath_ignores_a_missing_or_wrong_filename_hint():
    """The fix must stay a no-op for local (non drive://) documents — see
    get_document's docstring: "A local filepath's own real suffix always
    wins over the hint when both are present." Confirms passing (or
    omitting) filename_hint can't be what broke a local file's preview."""
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(b"%PDF-1.4 fake")
        local_path = Path(f.name)
    try:
        source = _media_service().resolve_raw_document(str(local_path), "")
        assert source.mime_type == "application/pdf"
        # A wrong hint shouldn't matter either — the real suffix wins.
        source2 = _media_service().resolve_raw_document(str(local_path), "unrelated.docx")
        assert source2.mime_type == "application/pdf"
    finally:
        local_path.unlink(missing_ok=True)
