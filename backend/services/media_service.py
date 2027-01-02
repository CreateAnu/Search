"""Serves resized images and documents as base64, plus raw document bytes.

Images were the only media type this service handled originally — there
was no way for the frontend to actually view a PDF or Word doc that
DocSearchService found, only see its metadata/chunk_text in a search hit.
`get_document` below closes that gap, following the same
"read file → base64 → JSON" convention as `get_thumbnail`/`get_full_image`
rather than introducing a raw `send_file` response, so callers get one
consistent response shape from every /media route.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from utils.exceptions import NotFoundError, ValidationError
from services.drive_storage import DriveRangeResult, DriveStorage, DriveStorageError

# Metadata written by indexing_service.py / doc_indexing_service.py for a
# Drive-backed upload (see admin_controller.upload_images / upload_documents
# and both services' `drive_refs` param) uses this in place of a real local
# filepath, so every existing caller that just forwards "filepath" around
# (frontend, /thumb, /full, /doc/raw, /doc/view) keeps working unchanged —
# only the read methods below need to know the scheme exists.
_DRIVE_URI_PREFIX = "drive://"

# Browsers render PDF/plain-text/markdown natively from a data: URI (in an
# <iframe> or <embed>). DOCX has no native browser renderer, so it is
# marked not-inline-viewable — the frontend should offer it as a download
# and/or show `text_preview` instead of trying to embed it directly.
_DOC_MIME_TYPES = {
    ".pdf": ("application/pdf", True),
    ".txt": ("text/plain", True),
    ".md": ("text/markdown", True),
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        False,
    ),
}


@dataclass(frozen=True)
class LocalDocSource:
    """resolve_raw_document's result for a document still stored on local
    disk — routes/media_routes.py hands this straight to Starlette's
    FileResponse, which handles Range/conditional requests on its own."""
    path: Path
    mime_type: str


@dataclass(frozen=True)
class DriveDocSource:
    """resolve_raw_document's result for a Drive-backed document — there's
    no local file for FileResponse to serve, so routes/media_routes.py
    instead calls MediaService.download_doc_range with `file_id` and
    streams the result back itself. `filename` is only ever the frontend-
    supplied hint (see get_document's docstring) — used solely to build a
    Content-Disposition header on download, never to touch the
    filesystem."""
    file_id: str
    mime_type: str
    filename: str


class _ThumbCache:
    """Small in-memory LRU of finished thumbnails (the base64 strings), bounded
    by total size and age. Authorisation happens in the controller BEFORE this
    is consulted, so it only saves the Drive download + decode, never a check."""

    def __init__(self, max_bytes: int, ttl_s: float = 6 * 3600):
        self._max, self._ttl = max_bytes, ttl_s
        self._items: "OrderedDict[tuple, tuple[float, str]]" = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._items.get(key)
            if hit is None:
                return None
            stamp, value = hit
            if time.monotonic() - stamp > self._ttl:
                self._drop(key)
                return None
            self._items.move_to_end(key)
            return value

    def put(self, key, value: str) -> None:
        if self._max <= 0 or len(value) > self._max // 4:
            return
        with self._lock:
            if key in self._items:
                self._drop(key)
            self._items[key] = (time.monotonic(), value)
            self._bytes += len(value)
            while self._bytes > self._max and self._items:
                self._drop(next(iter(self._items)))

    def _drop(self, key) -> None:
        _, value = self._items.pop(key)
        self._bytes -= len(value)


class MediaService:
    """Serves resized images and documents as base64, plus raw document
    bytes (with Range-request support, local-disk or Drive-backed)."""

    def __init__(self, thumb_max_px: int, full_image_max_px: int,
                 doc_preview_chars: int = 4000, drive_storage: Optional[DriveStorage] = None,
                 original_max_bytes: int = 25 * 1024 * 1024, original_max_px: int = 4096,
                 thumb_cache_bytes: int = 24 * 1024 * 1024):
        self._thumb_cache = _ThumbCache(thumb_cache_bytes)
        self._thumb_max_px = thumb_max_px
        self._full_image_max_px = full_image_max_px
        self._original_max_bytes = original_max_bytes
        self._original_max_px = original_max_px
        self._doc_preview_chars = doc_preview_chars
        self._drive = drive_storage

    def _load_bytes(self, filepath: str, kind: str = "file",
                     drive_override: Optional[DriveStorage] = None) -> bytes:
        """Shared by get_thumbnail/get_full_image (kind="image") and
        get_document's DOCX/PDF preview extraction (kind="document"): a
        Drive-backed record's "filepath" is `drive://<file_id>` (see the
        module docstring) — everything else is treated as a local path,
        same as before Drive support existed.

        `drive_override`, when given, is used instead of `self._drive` —
        see controllers/media_controller.py: `self._drive` is the single
        global app.state.drive_storage (the operator's own credentials),
        which has no access to a signed-in tenant's own Drive files
        (drive.file scope only grants access to files that tenant's own
        consent opened). A tenant-scoped caller resolves that tenant's own
        DriveStorage (dependencies.get_user_drive_storage) and passes it
        here per-request instead of relying on the module-level one.

        Drive-backed reads go straight to the Drive API, every time — no
        local disk cache. There used to be one (GOOGLE_DRIVE_CACHE_DIR),
        deliberately removed: it wrote every viewed file's bytes to disk
        with no expiry and no per-user isolation, which doesn't hold up
        once multiple people's Drive-backed files can land on the same
        server (see V2_MULTI_TENANCY_PLAN.md) — a cache directory anyone
        with filesystem access to the server could browse is exactly the
        kind of thing that's fine for a single-operator dev setup and
        wrong for anything resembling production. Drive itself is already
        the durable copy; this class just always reads from there.

        This always pulls the *whole* file — for a document, that's only
        used where the whole thing is needed anyway (DOCX/PDF text-preview
        extraction has no partial-read mode). Large-PDF page-by-page
        viewing goes through download_doc_range below instead, not this."""
        if filepath.startswith(_DRIVE_URI_PREFIX):
            file_id = filepath[len(_DRIVE_URI_PREFIX):]
            drive = drive_override if drive_override is not None else self._drive
            if drive is None:
                # Points at Drive but this server has no Drive credentials
                # configured — surface that plainly instead of a confusing
                # "file not found" for a file_id that was never a local path.
                raise NotFoundError(f"this {kind} is stored in Google Drive, but Drive storage isn't configured")
            try:
                return drive.download_bytes(file_id)
            except DriveStorageError as exc:
                raise NotFoundError(str(exc))

        path = Path(filepath) if filepath else None
        if not path or not path.is_file():
            raise NotFoundError("not found")
        return path.read_bytes()

    def get_document(self, filepath: str, filename_hint: str = "",
                      drive_override: Optional[DriveStorage] = None) -> dict:
        """Return document metadata only (mime type, filename, and — for
        non-inline types like DOCX — a text preview). Deliberately does NOT
        read or base64-encode the file's bytes: every caller on the frontend
        gets the actual content via `/doc/raw` instead (streamed with
        Range-request support for PDF.js's page-by-page canvas rendering,
        and native browser streaming for the TXT/MD <iframe>, whether the
        source is local disk or Drive). This used to also embed a `data:`
        URI of the whole file here, but nothing on the frontend ever read
        it — for a large scanned-PDF it meant reading + base64-encoding +
        JSON-serializing the entire file on every single open, easily slow
        enough to trip the frontend's request timeout and make the PDF
        preview appear broken/blank.

        `filename_hint`, if given, is only ever used for a Drive-backed
        document — there's no local Path to pull an extension from in that
        case, so the frontend's own copy of this file's original filename
        (see DocHit.filename — every caller already has it, from search
        results or folder listing) fills in for it. Never used to build a
        filesystem path, only to look up a MIME type off the same fixed
        _DOC_MIME_TYPES allow-list a local file's real suffix would use —
        a wrong or missing hint just means "unsupported document type",
        the same failure mode as a local file with an unrecognized
        extension, not a content-spoofing or path risk. A local filepath's
        own real suffix always wins over the hint when both are present."""
        if filepath.startswith(_DRIVE_URI_PREFIX):
            file_id = filepath[len(_DRIVE_URI_PREFIX):]
            suffix = Path(filename_hint).suffix.lower() if filename_hint else ""
            mime_type, viewable_inline = _DOC_MIME_TYPES.get(suffix, (None, False))
            if mime_type is None:
                raise ValidationError(f"unsupported document type: {suffix or '(unknown)'}")

            result = {
                "mime_type": mime_type,
                "filename": filename_hint or file_id,
                "viewable_inline": viewable_inline,
            }
            if not viewable_inline:
                from services.doc_indexing_service import extract_text_from_bytes

                try:
                    contents = self._load_bytes(filepath, kind="document", drive_override=drive_override)
                    text = extract_text_from_bytes(contents, suffix)
                    result["text_preview"] = text[: self._doc_preview_chars]
                    result["text_truncated"] = len(text) > self._doc_preview_chars
                except Exception:
                    result["text_preview"] = ""
                    result["text_truncated"] = False
            return result

        path = Path(filepath) if filepath else None
        if not path or not path.is_file():
            raise NotFoundError("not found")

        mime_type, viewable_inline = _DOC_MIME_TYPES.get(path.suffix.lower(), (None, False))
        if mime_type is None:
            raise ValidationError(f"unsupported document type: {path.suffix}")

        result = {
            "mime_type": mime_type,
            "filename": path.name,
            "viewable_inline": viewable_inline,
        }

        if not viewable_inline:
            # DOCX can't be embedded natively — extract a text preview so
            # the frontend still has *something* to show without a full
            # Office-document renderer.
            from services.doc_indexing_service import extract_text

            try:
                text = extract_text(path)
                result["text_preview"] = text[: self._doc_preview_chars]
                result["text_truncated"] = len(text) > self._doc_preview_chars
            except Exception:
                result["text_preview"] = ""
                result["text_truncated"] = False

        return result

    def resolve_raw_document(self, filepath: str, filename_hint: str = "") -> Union[LocalDocSource, DriveDocSource]:
        """Validate a document reference and resolve its MIME type, ready
        for GET /doc/raw to stream. Returns LocalDocSource for a document
        still on local disk (routes/media_routes.py hands `.path` straight
        to FileResponse, which streams it with Range-request support on
        its own) or DriveDocSource for a Drive-backed one — there's no
        local file in that case, so the route instead calls
        download_doc_range below with `.file_id` and streams the result
        itself, forwarding the incoming request's Range header the same
        way FileResponse would have.

        `filename_hint` — see get_document's docstring for why a
        Drive-backed document needs one and a local one doesn't."""
        if filepath.startswith(_DRIVE_URI_PREFIX):
            file_id = filepath[len(_DRIVE_URI_PREFIX):]
            suffix = Path(filename_hint).suffix.lower() if filename_hint else ""
            mime_type, _ = _DOC_MIME_TYPES.get(suffix, (None, False))
            if mime_type is None:
                raise ValidationError(f"unsupported document type: {suffix or '(unknown)'}")
            return DriveDocSource(file_id=file_id, mime_type=mime_type, filename=filename_hint or file_id)

        path = Path(filepath) if filepath else None
        if not path or not path.is_file():
            raise NotFoundError("not found")

        mime_type, _ = _DOC_MIME_TYPES.get(path.suffix.lower(), (None, False))
        if mime_type is None:
            raise ValidationError(f"unsupported document type: {path.suffix}")

        return LocalDocSource(path=path, mime_type=mime_type)

    def download_doc_range(self, file_id: str, range_header: Optional[str],
                            drive_override: Optional[DriveStorage] = None) -> DriveRangeResult:
        """Blocking passthrough to DriveStorage.download_bytes_range,
        kept on MediaService rather than called directly from
        routes/media_routes.py so that route never needs to import
        DriveStorage itself — this class is the one seam that already
        knows Drive exists (see _load_bytes above), and stays that way.
        Called only for a DriveDocSource from resolve_raw_document.
        `drive_override` — see _load_bytes above."""
        drive = drive_override if drive_override is not None else self._drive
        if drive is None:
            raise NotFoundError("this document is stored in Google Drive, but Drive storage isn't configured")
        try:
            return drive.download_bytes_range(file_id, range_header)
        except DriveStorageError as exc:
            raise NotFoundError(str(exc))

    def peek_thumbnail(self, filepath: str) -> Optional[str]:
        """A thumbnail made earlier, or None. Cheap; call before queueing work."""
        return self._thumb_cache.get((filepath, self._thumb_max_px))

    def get_thumbnail(self, filepath: str, drive_override: Optional[DriveStorage] = None) -> str:
        from PIL import Image
        import io
        import base64

        key = (filepath, self._thumb_max_px)
        cached = self._thumb_cache.get(key)
        if cached is not None:
            return cached
        image = Image.open(io.BytesIO(self._load_bytes(filepath, kind="image", drive_override=drive_override)))
        _decode_no_larger_than(image, self._thumb_max_px)
        image = image.convert("RGB")
        image.thumbnail((self._thumb_max_px, self._thumb_max_px))
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=75)
        result = f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode()}"
        self._thumb_cache.put(key, result)
        return result

    def get_original_image(self, filepath: str, drive_override: Optional[DriveStorage] = None) -> dict:
        """The "full quality" copy the viewer fetches once a photo is zoomed in.

        A JPEG / PNG / WebP up to `original_max_bytes` goes out exactly as it
        was stored (no re-encode, nothing lost). Anything else — a very large
        file, another format (TIFF, BMP, HEIC via Pillow if available), or a
        JPEG carrying an EXIF rotation flag — is re-encoded at quality 92,
        capped at `original_max_px` on the long side. The EXIF case is
        deliberate: get_thumbnail / get_full_image ignore that flag, so the
        original must too, or it would appear turned relative to the preview
        and to any rotation saved in the app."""
        from PIL import Image
        import io
        import base64

        raw = self._load_bytes(filepath, kind="image", drive_override=drive_override)
        image = Image.open(io.BytesIO(raw))
        mime = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}.get(image.format or "")
        if mime and len(raw) <= self._original_max_bytes and _exif_orientation(image) in (None, 1):
            return {
                "data": f"data:{mime};base64,{base64.b64encode(raw).decode()}",
                "width": image.width, "height": image.height, "exact": True,
            }

        _decode_no_larger_than(image, self._original_max_px)
        image = image.convert("RGB")
        longest = max(image.size)
        if longest > self._original_max_px:
            scale = self._original_max_px / longest
            image = image.resize((int(image.width * scale), int(image.height * scale)), Image.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=92)
        return {
            "data": f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode()}",
            "width": image.width, "height": image.height, "exact": False,
        }

    def get_full_image(self, filepath: str, drive_override: Optional[DriveStorage] = None) -> dict:
        from PIL import Image
        import io
        import base64

        image = Image.open(io.BytesIO(self._load_bytes(filepath, kind="image", drive_override=drive_override)))
        _decode_no_larger_than(image, self._full_image_max_px)
        image = image.convert("RGB")
        width, height = image.size
        longest = max(width, height)
        if longest > self._full_image_max_px:
            scale = self._full_image_max_px / longest
            image = image.resize((int(width * scale), int(height * scale)), Image.LANCZOS)

        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=88)
        return {
            "data": f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode()}",
            "width": image.width,
            "height": image.height,
        }


def _decode_no_larger_than(image, target_px: int) -> None:
    """For a JPEG, ask the decoder to produce a 1/2, 1/4 or 1/8 size picture
    straight away - as long as it stays at least `target_px` on both sides.
    A 12 MP photo wanted as a 480 px thumbnail then costs ~0.2 MP of memory
    instead of 12 MP (36 MB), and decodes several times faster. Other formats
    ignore this and decode in full, as before."""
    try:
        image.draft("RGB", (target_px, target_px))
    except Exception:
        pass


def _exif_orientation(image) -> Optional[int]:
    """The EXIF orientation flag (1 = upright), or None when there is none or
    it can't be read."""
    try:
        return image.getexif().get(0x0112)
    except Exception:
        return None
