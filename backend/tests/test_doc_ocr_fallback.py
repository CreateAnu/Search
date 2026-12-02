"""Regression tests for the OCR fallback (services/ocr_provider.py) that
DocIndexingService.index_folder now takes for a scanned/image-only PDF —
one with no pypdf-extractable text layer. Mirrors
test_doc_indexing_upsert_regression.py's fakes/shape.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfWriter

from services.catalog import RecordCatalog
from services.doc_indexing_service import DocIndexingService, _needs_ocr, extract_text
from services.ocr_provider import (
    GoogleVisionOcrProvider,
    OcrProvider,
    RapidOcrProvider,
    create_ocr_provider,
)


class _FakeVectorStore:
    def __init__(self):
        self.upsert = AsyncMock()

    async def get(self, ids=None, where=None, include=None):
        return {"ids": [], "metadatas": []}


class _FakeTextEmbedder:
    def embed_documents(self, chunks: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in chunks]

    def embed_document(self, chunk: str) -> list[float]:
        return [0.1, 0.2, 0.3]


class _FakeOcrProvider(OcrProvider):
    """Stands in for GoogleVisionOcrProvider — returns fixed text instead
    of actually rasterizing pages and calling Vision, so this test has no
    network/API-key dependency."""

    def __init__(self, text: str):
        self._text = text
        self.calls = 0

    def extract_pdf_text(self, data: bytes) -> str:
        self.calls += 1
        return self._text


def _write_blank_pdf(path: Path, pages: int = 1) -> None:
    """A syntactically valid PDF with blank pages — pypdf's `extract_text()`
    returns "" for these, the same as a real scanned/image-only PDF (no
    text-drawing operators in the content stream either way)."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    with open(path, "wb") as f:
        writer.write(f)


def test_needs_ocr_threshold():
    # Empty text, one page — well below any positive threshold.
    assert _needs_ocr("", page_count=1, min_chars_per_page=20) is True
    # Plenty of real text — should not trigger OCR.
    assert _needs_ocr("a" * 500, page_count=1, min_chars_per_page=20) is False
    # No pages at all (shouldn't happen, but must not divide by zero).
    assert _needs_ocr("", page_count=0, min_chars_per_page=20) is False


def test_extract_text_without_ocr_provider_returns_empty_for_scanned_pdf(tmp_path: Path):
    pdf_path = tmp_path / "scan.pdf"
    _write_blank_pdf(pdf_path)

    # No ocr_provider passed — this must behave exactly as it did before
    # the OCR fallback existed: empty text, no crash.
    assert extract_text(pdf_path) == ""


def test_extract_text_with_ocr_provider_recovers_text(tmp_path: Path):
    pdf_path = tmp_path / "scan.pdf"
    _write_blank_pdf(pdf_path)

    ocr = _FakeOcrProvider("Minutes of the March 2019 board meeting.")
    text = extract_text(pdf_path, ocr_provider=ocr)

    assert text == "Minutes of the March 2019 board meeting."
    assert ocr.calls == 1


def test_extract_text_skips_ocr_when_provider_given_but_not_needed(tmp_path: Path, monkeypatch):
    """A PDF whose text layer is already sufficient should never trigger
    an OCR call, even when an ocr_provider is configured — OCR is
    strictly a fallback for files pypdf can't read, not a second pass
    over every file. Simulated by monkeypatching `_needs_ocr` (already
    covered directly by test_needs_ocr_threshold above) rather than
    fighting pypdf's low-level API to draw real text into a page."""
    import services.doc_indexing_service as doc_indexing_service

    pdf_path = tmp_path / "digital.pdf"
    _write_blank_pdf(pdf_path)
    monkeypatch.setattr(doc_indexing_service, "_needs_ocr", lambda *a, **k: False)

    ocr = _FakeOcrProvider("should not be used")
    extract_text(pdf_path, ocr_provider=ocr)
    assert ocr.calls == 0


@pytest.mark.asyncio
async def test_doc_index_folder_recovers_scanned_pdf_via_ocr(tmp_path: Path):
    doc_folder = tmp_path / "Board Minutes 2019"
    doc_folder.mkdir()
    _write_blank_pdf(doc_folder / "scan.pdf")

    store = _FakeVectorStore()
    catalog = RecordCatalog(tmp_path / "doc_catalog.json")
    ocr = _FakeOcrProvider("Minutes of the March 2019 board meeting, called to order at 7pm.")
    service = DocIndexingService(store, _FakeTextEmbedder(), catalog, ocr_provider=ocr)

    stats = await service.index_folder(doc_folder)

    assert stats.added == 1
    assert stats.failed == 0
    assert ocr.calls == 1
    store.upsert.assert_awaited_once()


@pytest.mark.asyncio
async def test_doc_index_folder_still_fails_scanned_pdf_without_ocr_provider(tmp_path: Path):
    """The exact pre-OCR behavior: no ocr_provider configured -> a
    scanned PDF still lands in `failed`, nothing silently changes for a
    deployment that hasn't set GOOGLE_VISION_API_KEY / SEARCH_OCR_ENABLED."""
    doc_folder = tmp_path / "Board Minutes 2019"
    doc_folder.mkdir()
    _write_blank_pdf(doc_folder / "scan.pdf")

    store = _FakeVectorStore()
    catalog = RecordCatalog(tmp_path / "doc_catalog.json")
    service = DocIndexingService(store, _FakeTextEmbedder(), catalog)  # ocr_provider=None

    stats = await service.index_folder(doc_folder)

    assert stats.added == 0
    assert stats.failed == 1
    store.upsert.assert_not_awaited()


def _fake_config(**overrides):
    from types import SimpleNamespace

    defaults = dict(
        ocr_enabled=False,
        ocr_backend="rapidocr",
        google_vision_api_key="",
        ocr_dpi=200,
        ocr_max_pages=50,
        ocr_timeout_s=60.0,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_create_ocr_provider_disabled_returns_none():
    assert create_ocr_provider(_fake_config(ocr_enabled=False)) is None


def test_create_ocr_provider_defaults_to_rapidocr():
    provider = create_ocr_provider(_fake_config(ocr_enabled=True))
    assert isinstance(provider, RapidOcrProvider)


def test_create_ocr_provider_vision_requires_api_key():
    with pytest.raises(ValueError, match="GOOGLE_VISION_API_KEY"):
        create_ocr_provider(_fake_config(ocr_enabled=True, ocr_backend="vision"))


def test_create_ocr_provider_vision_with_key():
    provider = create_ocr_provider(
        _fake_config(ocr_enabled=True, ocr_backend="vision", google_vision_api_key="fake-key")
    )
    assert isinstance(provider, GoogleVisionOcrProvider)