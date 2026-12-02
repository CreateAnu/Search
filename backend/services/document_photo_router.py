"""Routes a photo that's actually a picture of a document into Documents,
and back again.

Callers:
  - `IndexingService.index_folder` (ingest-time — browser upload, Drive
    import, and bulk local-folder indexing all funnel through this one
    method), consulting a dataset's `DocumentPhotoRouter` per candidate
    image file when `config.doc_photo_classification_enabled` is on.
    Forward direction (`classify`/`convert`) only — there is nothing to
    reverse at ingest time.
  - `scripts/reclassify_photo_library.py` (the one-time backfill over an
    already-indexed photo library — DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
    step 5), which walks `image_catalog.json` and calls `classify`/
    `convert` directly against each existing record. Forward only, same
    reason.
  - `controllers/admin_controller.py`'s `reclassify_photo_to_document` /
    `reclassify_document_to_photo` (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
    step 3) — the only caller of `convert` against an *already-indexed*
    photo, and the only caller of `revert_to_photo` at all. Never calls
    `classify` first (the person hitting this endpoint already decided
    the photo belongs in Documents) — see `convert`'s own `ocr_text`
    param for how it copes with that.

See DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md for the full feature, and
DRIVE_LABELS_SELECTION_PLAN.md's Issue 6 for why `convert` no longer
wraps the photo in a synthetic PDF (it used to — see git history / an
old backup of this file if you're trying to make sense of an old doc
record that still points at one).

Conversion (photo -> document), `convert`:
  1. Get the photo's OCR text — either the caller already has it
     (`IndexingService.index_folder` calls `classify` right before
     `convert` anyway, to decide whether to route the file here at all,
     so it passes `DocumentPhotoResult.text` straight through as
     `ocr_text` rather than making this method re-derive it), or, for a
     caller that never called `classify` first (the manual reclassify
     endpoint above), `convert` runs the same classifier OCR pass
     itself. Either way this is RapidOCR run directly on the raw image
     — see services/document_photo_classifier.py — never a PDF-shaped
     extraction; there is no PDF here to extract from.
  2. Chunk that text and embed it exactly like `DocIndexingService.
     index_folder` does per file.
  3. Upsert into the doc store/catalog, with `filepath` pointing
     straight at wherever the original photo's own bytes already live
     (Drive or local disk — copied from `source_image`, never a new
     file) — `doc_type` is the photo's own extension (`jpg`, `png`,
     ...), so the frontend can render it via the image pipeline
     (`/thumb`, `/full`) instead of the PDF/text-preview pipeline the
     rest of Documents uses. `source_type: "photo"` and a `source_image`
     snapshot of the original photo's own catalog record are stored too
     — everything `revert_to_photo` needs to rebuild it without a
     second lookup.
  No new file is ever written, to Drive or local disk, by this method —
  the whole point of Issue 6 was that a document-from-a-photo doesn't
  need one.

Deliberately does NOT touch the *original* image's own record (image
store / image catalog / underlying bytes) — every caller decides that
separately:
  - `IndexingService.index_folder`: the image is never indexed as a
    photo in the first place, so there's nothing to remove.
  - `scripts/reclassify_photo_library.py` / `admin_controller.
    reclassify_photo_to_document`: remove the image store/catalog
    records themselves, immediately after `convert` returns.
Neither the original image's Drive file nor its local file is ever
deleted by `convert` — the doc record's `filepath` points straight at
those same bytes, so deleting them would break the document just
created, not just a future `revert_to_photo`.

Reversal (document -> photo), `revert_to_photo`:
  1. Read `doc_record["source_image"]` back out (raises ValidationError
     if this doc's `source_type` isn't `"photo"` — nothing to revert to).
  2. Re-fetch the *original* image's bytes from wherever `source_image
     ["filepath"]` still points (Drive or local disk — never deleted by
     `convert`, see above) and re-embed them — the image's old
     embedding was deleted along with its vector-store record when it
     was converted, so this is a real re-embed, not a cache hit.
  3. Upsert back into the image store/catalog under the exact same
     `file_id` it originally had (`source_image["folder_name"]`/
     `source_image["filename"]`).
  4. Delete the doc record (all its chunks) from the doc store/catalog.
     Nothing further to clean up on Drive/local disk — the doc record
     never had a file of its own, only ever pointed at the original
     photo's, which this step leaves untouched.
"""
from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi.concurrency import run_in_threadpool

from services.catalog import RecordCatalog
from services.doc_indexing_service import chunk_text
from services.document_photo_classifier import (
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_WORDS,
    DocumentPhotoResult,
    classify_document_photo,
)
from services.embedding_providers import ImageEmbeddingProvider, TextEmbeddingProvider
from services.vector_store import VectorStore
from utils.exceptions import NotFoundError, OcrError, ValidationError

if TYPE_CHECKING:
    from services.drive_storage import DriveStorage

# Kept identical to services/media_service.py's own copy of this prefix
# (and services/indexing_service.py's / scripts/reclassify_photo_library.py's)
# — duplicated rather than imported cross-module for one string constant,
# same trade-off already made elsewhere in this codebase (see
# drive_storage.py's own module docstring on cross-module duplication).
_DRIVE_URI_PREFIX = "drive://"


class DocumentPhotoRouter:
    """One instance per dataset — built alongside that dataset's
    DocIndexingService in services/dataset_session.py's get_or_build, and
    passed into that dataset's IndexingService so index_folder can
    consult it per candidate file (see IndexingService.__init__'s
    `document_photo_router` param). Also built standalone by
    scripts/reclassify_photo_library.py for the same `classify`/`convert`
    calls against an already-indexed photo, and reused directly by
    controllers/admin_controller.py's two reclassify endpoints (via
    DatasetServiceBundle.document_photo_router) for both directions.
    """

    def __init__(
        self,
        *,
        dataset_id: str,
        doc_store: VectorStore,
        doc_catalog: RecordCatalog,
        text_embedder: TextEmbeddingProvider,
        chunk_size: int,
        chunk_overlap: int,
        min_words: int = DEFAULT_MIN_WORDS,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        drive_storage: DriveStorage | None = None,
        image_store: VectorStore | None = None,
        image_catalog: RecordCatalog | None = None,
        image_embedder: ImageEmbeddingProvider | None = None,
    ):
        self._dataset_id = dataset_id
        self._doc_store = doc_store
        self._doc_catalog = doc_catalog
        self._text_embedder = text_embedder
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._min_words = min_words
        self._min_confidence = min_confidence
        # Only needed to re-fetch a Drive-backed original photo's bytes
        # (load_photo_bytes, used by revert_to_photo and by
        # admin_controller.reclassify_photo_to_document) — convert()
        # itself never writes anything to Drive (or local disk) any
        # more, see this module's docstring.
        self._drive_storage = drive_storage
        # Only needed for revert_to_photo (the document -> photo
        # direction) — optional (default None) so a caller that only
        # ever needs the forward direction (IndexingService.index_folder,
        # scripts/reclassify_photo_library.py) isn't forced to supply
        # image-side dependencies it won't use. services/dataset_session.py's
        # get_or_build always supplies all three, since the admin
        # reclassify endpoints need both directions available on the one
        # router instance each dataset already builds. revert_to_photo
        # raises RuntimeError if called on a router missing these — see
        # that method.
        self._image_store = image_store
        self._image_catalog = image_catalog
        self._image_embedder = image_embedder

    def classify(self, image_bytes: bytes) -> DocumentPhotoResult | None:
        """Wraps classify_document_photo with this dataset's configured
        thresholds (config.doc_photo_min_words/_confidence). Returns
        None — not a False-ish result — on an OcrError (unreadable
        image bytes, or rapidocr_onnxruntime not installed): a setup/
        input problem, and classify_document_photo's own docstring is
        explicit that a caller may choose to treat that as "leave it as
        a photo" rather than raise. Every caller in this codebase makes
        that choice, so it's centralized here rather than repeated at
        each call site."""
        try:
            return classify_document_photo(
                image_bytes, min_words=self._min_words, min_confidence=self._min_confidence,
            )
        except OcrError:
            return None

    async def convert(
        self,
        *,
        image_bytes: bytes,
        filename: str,
        folder_name: str,
        year: str,
        source_image: dict,
        ocr_text: str | None = None,
    ) -> dict | None:
        """Convert one photo's bytes into a document record. Returns the
        new doc catalog record (already upserted into doc_store/
        doc_catalog) on success, or None when there's no extractable
        text at all — most commonly because the classifier's own OCR
        pass found none (a blurry/dark photo, or rapidocr_onnxruntime
        not installed — see `classify`'s own docstring), in which case
        the caller should leave the original photo exactly as it was
        rather than delete a working image record for a document that
        would come out empty.

        `ocr_text` — the classifier's already-recognized text
        (`DocumentPhotoResult.text`), when the caller already ran
        `classify` on this same image right before calling `convert`
        (IndexingService.index_folder, scripts/
        reclassify_photo_library.py — both classify first to *decide*
        whether to route the file here, so the text is already sitting
        right there; re-deriving it would be a second, redundant OCR
        pass over the same image). Pass None when the caller has no
        pre-computed text (controllers/admin_controller.py's
        reclassify_photo_to_document, the manual override that never
        calls `classify` first) — `convert` then runs the classifier's
        own OCR pass itself, the exact same call `classify` makes, just
        keeping only the recognized text and not the is_document
        verdict (a manual override means the caller already decided
        that verdict doesn't matter).

        `source_image` is the original photo's own catalog record (or
        the equivalent metadata dict for a not-yet-indexed one, from
        `IndexingService.index_folder`) — filepath/filename/folder_name/
        year/modality/drive_url, whatever it already has. Stored
        verbatim under the new doc record's `source_image` key — this is
        exactly what `revert_to_photo` reads back to rebuild the image
        record. The new doc record's own top-level `filepath`/
        `drive_url` are copied from here too, rather than pointing at
        any file `convert` itself created — there is no such file any
        more (DRIVE_LABELS_SELECTION_PLAN.md Issue 6)."""
        if ocr_text is None:
            result = self.classify(image_bytes)
            ocr_text = result.text if result is not None else ""

        chunks = chunk_text(ocr_text, self._chunk_size, self._chunk_overlap)
        if not chunks:
            return None

        # Same identity the original image would have had in the image
        # catalog (folder_name/filename) — there's no separate file for
        # this document, so there's no reason for it to have a separate
        # identity. The image's own catalog record is gone by the time
        # anyone looks this up as a document (every caller removes it —
        # see this module's docstring), so there's no collision with a
        # live image record either.
        filepath = source_image.get("filepath", "")
        drive_url = source_image.get("drive_url")
        doc_type = Path(filename).suffix.lower().lstrip(".")

        file_id = f"{folder_name}/{filename}"
        chunk_ids = [f"{file_id}::{idx:04d}" for idx in range(len(chunks))]

        # A converted photo is always exactly one (short) OCR text, so
        # this skips DocIndexingService.index_folder's per-batch
        # chunking of the embed call — same one-file-at-a-time fallback
        # on a failure, just without the multi-batch loop that only
        # matters for a real multi-hundred-chunk PDF.
        try:
            embeddings = await run_in_threadpool(self._text_embedder.embed_documents, chunks)
        except Exception:
            embeddings = [
                await run_in_threadpool(self._text_embedder.embed_document, chunk) for chunk in chunks
            ]

        metadatas = [{
            "file_id": file_id,
            "filepath": filepath,
            "filename": filename,
            "folder_name": folder_name,
            "year": year,
            "doc_type": doc_type,
            "chunk_idx": idx,
            "chunk_total": len(chunks),
            "chunk_text": chunk,
            # Mirrored onto every chunk's own metadata (not just the doc
            # catalog record below) so it survives a vector-store query —
            # search hits and folder-view hits are built straight from
            # chunk metadata (doc_search_service.py, doc_library_service.py's
            # _collapse_to_hits), with no catalog lookup of their own, and
            # need this to show/hide a "Move to Photos" action per card.
            "source_type": "photo",
            **({"drive_url": drive_url} if drive_url else {}),
        } for idx, chunk in enumerate(chunks)]

        await self._doc_store.upsert(ids=chunk_ids, embeddings=embeddings, metadatas=metadatas)

        catalog_record = {
            **metadatas[0],
            "chunk_id": chunk_ids[0],
            "source_type": "photo",
            "source_image": source_image,
        }
        self._doc_catalog.upsert_many({file_id: catalog_record})
        return catalog_record

    async def revert_to_photo(self, *, doc_record: dict, drive_override: DriveStorage | None = None) -> dict:
        """Convert a previously-converted document back into a photo.
        Returns the new image catalog record (already upserted into
        image_store/image_catalog) on success.

        Raises ValidationError if `doc_record["source_type"] != "photo"`
        (or its `source_image` is missing) — nothing to revert to; a
        real uploaded PDF, or a document that was never a photo, has no
        original image to rebuild. Raises NotFoundError if the original
        image's bytes can no longer be found — its Drive file or local
        file was removed by something *outside* this app since
        `convert` ran (convert() itself never deletes them, but nothing
        stops an operator from doing so directly in Drive or on disk).

        `drive_override` — see `load_photo_bytes`'s own docstring; this
        just threads it through to that call.

        Requires this router to have been built with image_store/
        image_catalog/image_embedder (see __init__) — raises
        RuntimeError if not, which should only happen for a caller that
        only ever needed the forward direction and didn't wire these
        up (IndexingService.index_folder, scripts/
        reclassify_photo_library.py — neither calls this method)."""
        if self._image_store is None or self._image_catalog is None or self._image_embedder is None:
            raise RuntimeError(
                "DocumentPhotoRouter.revert_to_photo requires image_store/image_catalog/"
                "image_embedder — this router was built without them (forward-direction only)"
            )

        if doc_record.get("source_type") != "photo":
            raise ValidationError("this document did not come from a photo, so it can't be reverted to one")
        source_image = doc_record.get("source_image")
        if not source_image:
            raise ValidationError("this document is missing its original photo's metadata, so it can't be reverted")

        filepath = source_image.get("filepath", "")
        image_bytes = await run_in_threadpool(self.load_photo_bytes, filepath, drive_override=drive_override)

        embedding = await run_in_threadpool(self._image_embedder.embed_image_bytes, image_bytes)

        image_file_id = f"{source_image['folder_name']}/{source_image['filename']}"
        # Same rule IndexingService.index_folder itself follows: a
        # Drive-backed record doesn't also get its bytes duplicated into
        # Postgres — Drive is already that file's byte-level store.
        is_drive_backed = filepath.startswith(_DRIVE_URI_PREFIX)
        raw_bytes = [None] if is_drive_backed else [
            (image_bytes, mimetypes.guess_type(source_image["filename"])[0])
        ]

        await self._image_store.upsert(
            ids=[image_file_id], embeddings=[embedding], metadatas=[source_image], raw_bytes=raw_bytes,
        )
        self._image_catalog.upsert_many({image_file_id: source_image})

        doc_file_id = doc_record["file_id"]
        chunk_total = doc_record.get("chunk_total", 1)
        chunk_ids = [f"{doc_file_id}::{idx:04d}" for idx in range(chunk_total)]
        await self._doc_store.delete(chunk_ids)
        self._doc_catalog.remove_many([doc_file_id])

        return source_image

    def load_photo_bytes(self, filepath: str, *, drive_override: DriveStorage | None = None) -> bytes:
        """Read an image's bytes back from wherever its catalog record's
        `filepath` points — `drive://<id>` or a local path, same
        convention every filepath in this codebase follows. Used
        internally by `revert_to_photo` (to re-fetch the original photo)
        and externally by `controllers/admin_controller.py`'s
        `reclassify_photo_to_document` (to read an *already-indexed*
        photo's bytes before calling `convert` — the ingest-time caller,
        IndexingService.index_folder, already has the bytes in hand from
        reading the upload directly, so it never needs this).

        `drive_override`, when given, is used instead of this router's
        own `self._drive_storage` for a `drive://`-prefixed filepath.
        `self._drive_storage` is the single, server-global Drive config
        (GOOGLE_OAUTH_TOKEN_FILE/GOOGLE_DRIVE_ROOT_FOLDER_ID — see
        services/dataset_session.py) — it has no access to a signed-in
        *tenant's* own connected Drive (each tenant's own OAuth
        connection, resolved per-request by
        dependencies.get_user_drive_storage; see
        controllers/media_controller.py's `_resolve_drive_override` for
        the exact same override pattern, already used everywhere else a
        signed-in tenant's Drive-backed file gets read). Both of
        `revert_to_photo` and `reclassify_photo_to_document`'s callers —
        `routes/tenant_storage_routes.py`'s per-tenant reclassify routes
        — resolve that tenant's own DriveStorage and pass it in here as
        `drive_override`; `routes/admin_routes.py`'s admin-only
        reclassify routes pass nothing, so those fall back to this
        router's own `self._drive_storage` (correct for that flow — the
        single shared operator account, not tenant-scoped).

        Mirrors services/media_service.py's MediaService._load_bytes and
        scripts/reclassify_photo_library.py's _load_image_bytes —
        duplicated rather than imported cross-module, same trade-off
        already made elsewhere in this codebase for the `drive://`
        prefix itself. Synchronous; async callers wrap it in
        run_in_threadpool."""
        if filepath.startswith(_DRIVE_URI_PREFIX):
            file_id = filepath[len(_DRIVE_URI_PREFIX):]
            drive = drive_override or self._drive_storage
            if drive is None:
                raise NotFoundError(f"'{filepath}' is stored in Google Drive, but Drive storage isn't configured")
            return drive.download_bytes(file_id)
        path = Path(filepath)
        if not path.is_file():
            raise NotFoundError(f"the original photo at '{filepath}' no longer exists")
        return path.read_bytes()
