"""Indexes document folders (PDF / DOCX / TXT / MD) into the doc vector store.

This is the piece `DocSearchService` assumes already ran — search only
*queries* `doc_embeddings`; nothing else in the original codebase populated
it. Mirrors `IndexingService` (images) in shape, with one difference: one
input file fans out into many vector-store records (one per text chunk)
instead of exactly one, since a whole PDF is too big to embed as a single
vector without losing most of its content to the model's context limit.
`DocSearchService.search()` already collapses multiple chunk hits from the
same file back down to a single best-match result per file, so this is
transparent to callers.
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi.concurrency import run_in_threadpool

from services.catalog import RecordCatalog
from services.models import IndexStats
from services.embedding_providers import TextEmbeddingProvider
from services.text_matching import extract_year
from services.vector_store import VectorStore
from utils.exceptions import ValidationError

if TYPE_CHECKING:
    from services.ocr_provider import OcrProvider

# Below this average chars/page from a pypdf text-layer read, a PDF is
# treated as having no usable text layer (scanned/image-only, or a
# mostly-blank extraction) and — when an OcrProvider is given — the OCR
# fallback runs instead. Callers normally pass config.ocr_min_chars_per_page
# through explicitly; this is only the fallback for direct calls (tests,
# scripts) that don't.
DEFAULT_OCR_MIN_CHARS_PER_PAGE = 20

VALID_DOC_EXTENSIONS = (".pdf", ".docx", ".txt", ".md")
DEFAULT_BATCH_SIZE = 64

# Kept identical to services/indexing_service.py's own copy of this prefix
# (and to services/media_service.py's) — same small-enough-to-duplicate
# call already made for that one string constant elsewhere in this
# codebase (see drive_storage.py's DRIVE_FILE_SCOPES comment).
_DRIVE_URI_PREFIX = "drive://"


def _batched(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def extract_text(
    path: Path,
    ocr_provider: "OcrProvider | None" = None,
    ocr_min_chars_per_page: int = DEFAULT_OCR_MIN_CHARS_PER_PAGE,
) -> str:
    """Dispatch to the right extractor for this file type. Raises on
    anything unsupported or unreadable — callers treat that as a failed
    file, same as a corrupt image fails `embed_image_file`.

    `ocr_provider`, when given, is only ever consulted for `.pdf` — see
    `_extract_pdf_text`. `None` (the default) preserves the exact
    pre-OCR behavior: a scanned PDF's empty text layer is returned as-is
    and the caller (DocIndexingService.index_folder) buckets it as
    `failed`, same as before this fallback existed."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf_text(path, ocr_provider, ocr_min_chars_per_page)
    if suffix == ".docx":
        return _extract_docx_text(path)
    if suffix in (".txt", ".md"):
        return path.read_text(encoding="utf-8", errors="ignore")
    raise ValidationError(f"unsupported document type: {suffix}")


def extract_text_from_bytes(
    data: bytes,
    suffix: str,
    ocr_provider: "OcrProvider | None" = None,
    ocr_min_chars_per_page: int = DEFAULT_OCR_MIN_CHARS_PER_PAGE,
) -> str:
    """Same dispatch as extract_text above, off in-memory bytes instead of
    a local Path — for a Drive-backed document there's no local file to
    build a Path from at all. Used by services/media_service.py's
    get_document() when generating a text preview for a Drive-stored
    DOCX/PDF (see MediaService._load_bytes). Kept as separate functions
    from extract_text/_extract_pdf_text/_extract_docx_text rather than
    having one funnel into the other via path.read_bytes(): the local
    (path-based) extractors below stream straight off disk through
    pypdf/python-docx's own file-path readers, and local indexing runs
    against every uploaded file regardless of size — routing that through
    an eager read_bytes() first would double peak memory for a large
    local PDF for no benefit. This bytes-based path only exists for the
    already-in-memory case (a file just downloaded from Drive for
    preview), where the data is already fully loaded anyway."""
    suffix = suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if ocr_provider is not None and _needs_ocr(text, len(reader.pages), ocr_min_chars_per_page):
            ocr_text = ocr_provider.extract_pdf_text(data)
            if ocr_text.strip():
                return ocr_text
        return text
    if suffix == ".docx":
        import docx

        document = docx.Document(io.BytesIO(data))
        parts = [p.text for p in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                parts.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(parts)
    if suffix in (".txt", ".md"):
        return data.decode("utf-8", errors="ignore")
    raise ValidationError(f"unsupported document type: {suffix}")


def _needs_ocr(text: str, page_count: int, min_chars_per_page: int) -> bool:
    """True when a pypdf text-layer read looks like it came from a
    scanned/image-only PDF rather than a real (if short) text layer —
    average chars/page below `min_chars_per_page`. Catches a mostly-blank
    extraction (e.g. pypdf reading a lone page number off an otherwise
    scanned page) the same way it catches a fully empty one, rather than
    only triggering OCR on `len(text) == 0`."""
    if page_count <= 0:
        return False
    return (len(text.strip()) / page_count) < min_chars_per_page


def _extract_pdf_text(
    path: Path,
    ocr_provider: "OcrProvider | None" = None,
    ocr_min_chars_per_page: int = DEFAULT_OCR_MIN_CHARS_PER_PAGE,
) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    if ocr_provider is None or not _needs_ocr(text, len(reader.pages), ocr_min_chars_per_page):
        return text

    # OCR is meaningfully more expensive/error-prone than the pypdf path
    # above — a Vision API hiccup here should degrade to "no text found"
    # (same failed-file outcome this had before OCR existed), not crash
    # the whole indexing run over one bad scan. index_folder's own
    # `except Exception: failed += 1` around extract_text is the other
    # half of this safety net for callers that skip this try/except
    # (e.g. a script calling _extract_pdf_text directly).
    try:
        ocr_text = ocr_provider.extract_pdf_text(path.read_bytes())
    except Exception:
        return text
    return ocr_text if ocr_text.strip() else text


def _extract_docx_text(path: Path) -> str:
    import docx

    document = docx.Document(str(path))
    parts = [p.text for p in document.paragraphs]
    # Tables are common in real-world docs (spec sheets, minutes, budgets)
    # — skipping them would silently make whole sections unsearchable.
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(parts)


def chunk_text(text: str, chunk_size: int, overlap: int) -> list[str]:
    """Split into overlapping chunks, breaking on whitespace so words
    aren't cut in half mid-token. `overlap` is a soft target — the actual
    cut point snaps to the nearest word boundary within a small window."""
    text = " ".join(text.split())  # collapse all whitespace/newlines
    if not text:
        return []
    if chunk_size <= 0:
        return [text]

    step = max(1, chunk_size - max(0, overlap))
    length = len(text)
    chunks: list[str] = []
    start = 0
    while start < length:
        end = min(start + chunk_size, length)
        if end < length:
            next_space = text.find(" ", end)
            if next_space != -1 and next_space - end < 40:
                end = next_space
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start += step
    return chunks


class DocIndexingService:
    """Indexes document folders (PDF/DOCX/TXT/MD) into the doc vector store.

    A file's chunks are embedded and upserted in one batch per file
    (AGENTS.md Sec.9), not with one embed call per chunk. A whole-batch
    embedding failure falls back to embedding that file's chunks one at a
    time, same fallback shape as IndexingService (images) uses.
    """

    def __init__(self, doc_store: VectorStore, text_embedder: TextEmbeddingProvider,
                 doc_catalog: RecordCatalog, chunk_size: int = 1200, chunk_overlap: int = 200,
                 batch_size: int = DEFAULT_BATCH_SIZE,
                 ocr_provider: "OcrProvider | None" = None,
                 ocr_min_chars_per_page: int = DEFAULT_OCR_MIN_CHARS_PER_PAGE):
        self._store = doc_store
        self._embedder = text_embedder
        self._catalog = doc_catalog
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._batch_size = max(1, batch_size)
        # None (the default) means "no OCR fallback" — see
        # ocr_provider.create_ocr_provider()'s docstring for why that's
        # the deliberate, additive-only default rather than one that
        # silently requires new config to keep behaving as before.
        self._ocr_provider = ocr_provider
        self._ocr_min_chars_per_page = ocr_min_chars_per_page

    async def _already_indexed(self, file_id: str) -> bool:
        existing = await self._store.get(where={"file_id": {"$eq": file_id}}, include=[])
        return bool(existing["ids"])

    async def index_folder(self, folder: Path, drive_refs: dict[str, dict] | None = None) -> IndexStats:
        """`drive_refs`, when given, maps a filename in `folder` (e.g.
        "a1b2c3d4_Minutes.pdf") to {"file_id", "drive_url"} for a file
        already uploaded to Google Drive — see
        controllers/admin_controller.upload_documents, the one caller
        that passes this (mirrors IndexingService.index_folder's same
        param for images — see its docstring for the full reasoning).
        Every other caller (POST /index-doc-folder) omits it and behaves
        exactly as before: `filepath` metadata stays a real local path.
        When a filename IS in drive_refs, its metadata carries
        `drive://<file_id>` as `filepath` instead, so GET /doc/raw and
        /doc/view (routes/media_routes.py, services/media_service.py)
        read it back from Drive rather than local disk — the local file
        this method reads `entry` from during extraction is expected to
        be a short-lived staging copy the caller deletes right after this
        returns, not this file's permanent home."""
        if not folder.is_dir():
            raise ValidationError(f"folder not found: {folder}")

        folder_name = folder.name
        year = extract_year(folder_name)
        added = skipped = failed = 0
        catalog_records: dict[str, dict] = {}

        for entry in sorted(folder.iterdir()):
            if not entry.is_file() or entry.suffix.lower() not in VALID_DOC_EXTENSIONS:
                continue

            file_id = f"{folder_name}/{entry.name}"
            if await self._already_indexed(file_id):
                skipped += 1
                continue

            try:
                text = await run_in_threadpool(
                    extract_text, entry, self._ocr_provider, self._ocr_min_chars_per_page
                )
                chunks = chunk_text(text, self._chunk_size, self._chunk_overlap)
            except Exception:
                failed += 1
                continue

            if not chunks:
                # e.g. a scanned/image-only PDF with no extractable text
                # layer — and no OCR fallback configured/available to
                # recover one (services/ocr_provider.py). With OCR
                # configured this still fires if the scan itself is
                # blank, unreadable, or the API call failed.
                failed += 1
                continue

            try:
                doc_type = entry.suffix.lower().lstrip(".")
                chunk_ids = [f"{file_id}::{idx:04d}" for idx in range(len(chunks))]

                embeddings = []
                for batch_ids, batch_chunks in zip(_batched(chunk_ids, self._batch_size),
                                                     _batched(chunks, self._batch_size)):
                    try:
                        embeddings.extend(await run_in_threadpool(self._embedder.embed_documents, batch_chunks))
                    except Exception:
                        # Whole-batch embedding failed for this file — retry
                        # its chunks one at a time rather than failing the
                        # entire file over one bad chunk.
                        for chunk in batch_chunks:
                            embeddings.append(await run_in_threadpool(self._embedder.embed_document, chunk))

                drive_ref = (drive_refs or {}).get(entry.name)
                metadatas = [{
                    "file_id": file_id,
                    "filepath": f"drive://{drive_ref['file_id']}" if drive_ref else str(entry),
                    "filename": entry.name,
                    "folder_name": folder_name,
                    "year": year,
                    "doc_type": doc_type,
                    "chunk_idx": idx,
                    "chunk_total": len(chunks),
                    "chunk_text": chunk,
                    **({"drive_url": drive_ref["drive_url"]} if drive_ref else {}),
                } for idx, chunk in enumerate(chunks)]

                await self._store.upsert(ids=chunk_ids, embeddings=embeddings, metadatas=metadatas)
            except Exception:
                failed += 1
                continue

            # One catalog record per FILE (not per chunk), holding the
            # first chunk as the representative — see services/catalog.py
            # and DocNameMatcher.known_files() in services/text_matching.py.
            catalog_records[file_id] = {**metadatas[0], "chunk_id": chunk_ids[0]}
            added += 1

        if catalog_records:
            self._catalog.upsert_many(catalog_records)

        return IndexStats(folder=folder_name, added=added, skipped=skipped, failed=failed)

    async def index_all_subfolders(self, root: Path) -> list[IndexStats]:
        if not root.is_dir():
            raise ValidationError(f"root not found: {root}")
        return [await self.index_folder(entry) for entry in sorted(root.iterdir()) if entry.is_dir()]
