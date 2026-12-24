"""Admin login, and browser-uploaded photos/documents -> the existing index
pipelines.

`upload_images` deliberately does not reimplement embedding/upserting: it
saves the uploaded files into a folder under config.datasets_dir, then
calls `index_controller.index_folder` — the exact same function
POST /index already calls — so an upload from the browser goes through
the identical batch-embed-then-upsert path as `scripts/load_dataset.py`
and the existing folder-path route. See services/indexing_service.py's
module docstring for why that's a single implementation to begin with.

`upload_documents` mirrors that shape for PDF/DOCX/TXT/MD files, calling
`index_controller.index_doc_folder` instead — see its own docstring below
for the one significant way it *doesn't* mirror upload_images (documents
aren't staged-then-deleted the way photos are, because nothing downstream
of DocIndexingService can read a document back from Drive).
"""
from __future__ import annotations

import io
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image, UnidentifiedImageError

from config import Settings
from controllers import index_controller
from services.dataset_registry import _validate_dataset_id
from services.dataset_session import DatasetSessionManager
from services.doc_indexing_service import VALID_DOC_EXTENSIONS
from services.drive_storage import DriveStorage, DriveStorageError
from services.threshold_calibration import image_to_image_stats, suggest_threshold, text_to_image_stats
from utils import login_lockout
from utils.admin_auth import check_password, issue_token, verify_password
from utils.exceptions import NotFoundError, ValidationError

VALID_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
_FOLDER_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9 _-]{0,61}[a-zA-Z0-9]$")


class TooManyAttemptsError(Exception):
    """Raised by login() when the caller is currently locked out."""

    def __init__(self, retry_after_seconds: float):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"too many failed attempts, retry in {retry_after_seconds:.0f}s")


def _password_ok(password: str, config: Settings) -> bool:
    if config.admin_password_hash:
        return verify_password(password, config.admin_password_hash)
    # Fallback path only reached when no hash is configured — the 503
    # guard in routes/admin_routes.py already refuses to serve login at
    # all in that case unless admin_password was also changed from its
    # shipped default, so this isn't reachable with the default password.
    return check_password(password, config.admin_password)


def login(config: Settings, data: dict, client_key: str) -> dict:
    locked, retry_after = login_lockout.is_locked(client_key)
    if locked:
        raise TooManyAttemptsError(retry_after)

    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    # Both checks always run (no `and` short-circuit) so a wrong username
    # takes the same amount of work — and thus the same amount of time —
    # as a wrong password, instead of leaking via timing which one failed.
    username_ok = check_password(username, config.admin_username)
    password_ok = _password_ok(password, config)

    if not (username_ok and password_ok):
        login_lockout.register_failure(client_key, config.admin_login_max_attempts, config.admin_login_lockout_minutes)
        raise ValidationError("invalid username or password")

    login_lockout.register_success(client_key)
    # Explicit, not relying on issue_token's default — this is the one login
    # flow that exists today, and it grants admin. A future non-admin login
    # (once upload is ready to open up) would call issue_token with a
    # different role here, or from its own controller function.
    token = issue_token(username, config.admin_token_secret, config.admin_token_ttl_minutes, role="admin")
    return {"token": token, "expires_in_minutes": config.admin_token_ttl_minutes}


def _safe_folder_name(raw: str) -> str:
    """A caller-supplied album/event name — validated against the same
    shape as dataset ids (services/dataset_registry.py's
    _DATASET_ID_PATTERN), just with spaces allowed, so it can't smuggle a
    path (`../`, an absolute path, etc.) into where files get written."""
    name = (raw or "").strip()
    if not name:
        # No name given — still need somewhere collision-free to put this
        # batch's files; timestamp it instead of guessing.
        name = f"upload-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    if not _FOLDER_NAME_PATTERN.match(name):
        raise ValidationError(
            "folder_name must be 2-63 characters: letters, digits, spaces, '_' or '-', "
            "starting and ending with a letter or digit"
        )
    return name


def _looks_like_a_real_image(contents: bytes) -> bool:
    """Defense in depth beyond the extension check: actually decode the
    header/structure via Pillow rather than trusting the client-supplied
    filename. Image.verify() also enforces Pillow's own
    Image.MAX_IMAGE_PIXELS ceiling, so an oversized decompression-bomb
    image gets rejected here too, not just at embed time."""
    try:
        Image.open(io.BytesIO(contents)).verify()
        return True
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        # DecompressionBombError subclasses Exception (not OSError/ValueError),
        # so without naming it an oversized image would be a 500, not the
        # clean rejection this function's docstring promises.
        return False


def _looks_like_a_real_document(contents: bytes, suffix: str) -> bool:
    """Document counterpart to _looks_like_a_real_image above: sniff the
    actual bytes rather than trusting the client-supplied filename/suffix,
    so a renamed or corrupt file doesn't get written to disk and silently
    fail later at extract_text() time (or worse, get served back as
    something it isn't via /doc/raw).

    - PDF: real PDFs start with the '%PDF-' header.
    - DOCX: a zip archive (starts with the 'PK' local-file-header magic)
      that python-docx can actually open — catches a renamed .zip/.xlsx
      that has the right magic bytes but isn't a real Word document.
    - TXT/MD: no magic bytes to check, so just rule out binary content —
      reject a stray null byte and anything that isn't valid UTF-8 text.
    """
    if suffix == ".pdf":
        return contents.startswith(b"%PDF-")
    if suffix == ".docx":
        if not contents.startswith(b"PK\x03\x04"):
            return False
        try:
            import docx  # local import, same lazy-load pattern as doc_indexing_service._extract_docx_text

            docx.Document(io.BytesIO(contents))
            return True
        except Exception:
            return False
    if suffix in (".txt", ".md"):
        if b"\x00" in contents:
            return False
        try:
            contents.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


async def upload_images(
    config: Settings, sessions: DatasetSessionManager, dataset_id: str, folder_name: str, files: list[UploadFile],
    drive_storage: Optional[DriveStorage] = None,
) -> dict:
    if not files:
        raise ValidationError("at least one file is required")
    if len(files) > config.admin_upload_max_files:
        raise ValidationError(f"too many files in one upload (max {config.admin_upload_max_files})")
    if drive_storage is None:
        # Fail closed, not onto a silent local-only fallback — see
        # config.py's drive_configured. Uploads are meant to land in Drive,
        # never local disk; if that's not configured, refuse rather than
        # quietly doing the opposite of what was asked for.
        raise ValidationError(
            "Google Drive storage isn't configured on this server (set GOOGLE_OAUTH_TOKEN_FILE "
            "and GOOGLE_DRIVE_ROOT_FOLDER_ID — run scripts/drive_auth_setup.py once to create "
            "the token file) — uploads are stored in Drive, not on local disk, so this can't "
            "proceed until both are set."
        )

    folder_name = _safe_folder_name(folder_name)
    # _validate_dataset_id (services/dataset_registry.py) rejects anything
    # outside letters/digits/_/- — this used to be skipped here, which let
    # a caller-supplied dataset_id like "../../../../tmp/x" walk upload_dir
    # out of config.datasets_dir entirely. Validating before it's used to
    # build any path closes that.
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)

    # Local storage here is a short-lived staging area, never the system of
    # record: each accepted file is pushed to Drive first, then written
    # here purely because the embedding step below needs a real file path
    # to read. The whole folder is removed once indexing finishes — see the
    # `finally` block — so nothing local survives past this request.
    upload_dir = config.datasets_dir / dataset_id / "_uploads" / folder_name
    upload_dir.mkdir(parents=True, exist_ok=True)

    max_file_bytes = config.admin_upload_max_file_mb * 1024 * 1024
    max_total_bytes = config.admin_upload_max_total_mb * 1024 * 1024

    saved = rejected = 0
    total_bytes = 0
    written_paths: list[Path] = []
    drive_refs: dict[str, dict] = {}
    uploaded_drive_ids: list[str] = []

    try:
        for upload in files:
            # UploadFile.filename is caller-controlled — take only the name
            # component (no directory traversal) and reject anything without
            # an image extension IndexingService would skip anyway.
            original_name = Path(upload.filename or "").name
            suffix = Path(original_name).suffix.lower()
            if suffix not in VALID_IMAGE_EXTENSIONS:
                rejected += 1
                continue

            contents = await upload.read()

            if len(contents) > max_file_bytes:
                raise ValidationError(
                    f"'{original_name}' is over the {config.admin_upload_max_file_mb:.0f} MB per-file limit"
                )
            total_bytes += len(contents)
            if total_bytes > max_total_bytes:
                raise ValidationError(
                    f"upload exceeds the {config.admin_upload_max_total_mb:.0f} MB total limit for one batch"
                )

            if not _looks_like_a_real_image(contents):
                # Extension lied about the content — don't write it, don't
                # count it as uploaded, but don't fail the whole batch over
                # one bad file either.
                rejected += 1
                continue

            # A random prefix avoids two browser uploads with the same
            # filename (e.g. two different phones both producing "IMG_0001.jpg")
            # colliding — now in Drive (two files can share a name there
            # without clobbering) as well as in the local staging folder.
            dest_name = f"{uuid.uuid4().hex[:8]}_{original_name}"

            try:
                drive_result = await run_in_threadpool(
                    drive_storage.upload_bytes, contents, dest_name, dataset_id, folder_name,
                )
            except DriveStorageError as exc:
                raise ValidationError(f"could not store '{original_name}' to Google Drive: {exc}")
            uploaded_drive_ids.append(drive_result["file_id"])
            drive_refs[dest_name] = drive_result

            dest_path = upload_dir / dest_name
            dest_path.write_bytes(contents)
            written_paths.append(dest_path)
            saved += 1
    except ValidationError:
        # Fail the whole batch cleanly rather than leaving a partially
        # written folder (or partial Drive uploads) that a retry would then
        # add to rather than replace — either every accepted file from this
        # request ends up indexed, or none do, in both stores.
        for path in written_paths:
            path.unlink(missing_ok=True)
        for file_id in uploaded_drive_ids:
            await run_in_threadpool(drive_storage.delete, file_id)
        raise

    if saved == 0:
        raise ValidationError(
            f"no valid image files in upload ({rejected} rejected — checked extension and actual image content)"
        )

    try:
        # Same call POST /index makes, plus drive_refs so the resulting
        # records point at Drive instead of upload_dir — see
        # controllers/index_controller.py and IndexingService.index_folder's
        # docstring.
        stats = await index_controller.index_folder(
            sessions, {"dataset_id": dataset_id, "folder": str(upload_dir), "drive_refs": drive_refs},
        )
        # A brand-new dataset_id (a new album/event) gets built and cached
        # by get_or_build above, but that alone doesn't make it visible —
        # GET /albums with no explicit dataset_id only shows the *active*
        # set (services/dataset_session.py's resolve_dataset_ids), and
        # nothing else in this request path ever adds to it. Without this,
        # an upload to a new album succeeds and indexes cleanly but never
        # shows up until someone separately calls POST /datasets/active —
        # same fix DatasetSessionManager.merge() already applies to a
        # dataset it just created, for the same reason.
        if dataset_id not in sessions.active_dataset_ids:
            await sessions.set_active_datasets(sessions.active_dataset_ids + [dataset_id])
    finally:
        # Local copies were staging only for embedding — remove them
        # whether indexing succeeded or not. Note: if a specific file's
        # embedding failed (counted in stats.failed, not raised), its Drive
        # copy is intentionally left in place rather than rolled back —
        # rare in practice since it already passed Pillow validation, and
        # not worth the extra Drive round-trips/id-tracking to handle here.
        for path in written_paths:
            path.unlink(missing_ok=True)
        try:
            upload_dir.rmdir()
        except OSError:
            pass  # non-empty (shouldn't happen) or already gone — either way, fine

    return {**stats, "dataset_id": dataset_id, "uploaded": saved, "rejected": rejected}


async def upload_documents(
    config: Settings, sessions: DatasetSessionManager, dataset_id: str, folder_name: str, files: list[UploadFile],
    drive_storage: Optional[DriveStorage] = None,
) -> dict:
    """Browser-uploaded PDF/DOCX/TXT/MD files -> the existing doc-index
    pipeline (index_controller.index_doc_folder — the same function
    POST /index-doc-folder already calls).

    Now mirrors upload_images' shape exactly: each accepted file is
    pushed to Drive first, written locally only as short-lived staging
    for the extract-text-then-embed step below (DocIndexingService.
    index_folder needs a real path to read), then the whole staging
    folder is removed once indexing finishes. The indexed record's
    `filepath` metadata carries `drive://<file_id>` instead of that now-
    deleted local path — see DocIndexingService.index_folder's own
    `drive_refs` docstring — and GET /doc/raw / POST /doc/view
    (routes/media_routes.py, services/media_service.py) read a
    Drive-backed document back via DriveStorage.download_bytes_range,
    Range-request support included, the same way MediaService already
    does for photos via download_bytes.

    Fails closed without Drive configured, also matching upload_images:
    there's no local-disk fallback anymore, so a missing Drive config
    means this can't proceed rather than silently keeping files on disk
    where nothing would ever serve them back from again.
    """
    if not files:
        raise ValidationError("at least one file is required")
    if len(files) > config.admin_upload_max_files:
        raise ValidationError(f"too many files in one upload (max {config.admin_upload_max_files})")
    if drive_storage is None:
        raise ValidationError(
            "Google Drive storage isn't configured on this server (set GOOGLE_OAUTH_TOKEN_FILE "
            "and GOOGLE_DRIVE_ROOT_FOLDER_ID — run scripts/drive_auth_setup.py once to create "
            "the token file) — uploads are stored in Drive, not on local disk, so this can't "
            "proceed until both are set."
        )

    folder_name = _safe_folder_name(folder_name)
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)

    # Short-lived staging only, same as upload_images' upload_dir — never
    # documents' system of record. See docstring above.
    upload_dir = config.datasets_dir / dataset_id / "_uploads" / folder_name
    upload_dir.mkdir(parents=True, exist_ok=True)

    # Deliberately config.admin_upload_max_doc_*, not the *_max_file_mb /
    # *_max_total_mb pair upload_images uses — those are sized for photos
    # (25 MB/300 MB by default) and would reject an ordinary multi-hundred-
    # page scanned PDF. See config.py's field comments.
    max_file_bytes = config.admin_upload_max_doc_file_mb * 1024 * 1024
    max_total_bytes = config.admin_upload_max_doc_total_mb * 1024 * 1024

    saved = rejected = 0
    total_bytes = 0
    written_paths: list[Path] = []
    drive_refs: dict[str, dict] = {}
    uploaded_drive_ids: list[str] = []

    try:
        for upload in files:
            original_name = Path(upload.filename or "").name
            suffix = Path(original_name).suffix.lower()
            if suffix not in VALID_DOC_EXTENSIONS:
                rejected += 1
                continue

            contents = await upload.read()

            if len(contents) > max_file_bytes:
                raise ValidationError(
                    f"'{original_name}' is over the {config.admin_upload_max_doc_file_mb:.0f} MB per-file limit"
                )
            total_bytes += len(contents)
            if total_bytes > max_total_bytes:
                raise ValidationError(
                    f"upload exceeds the {config.admin_upload_max_doc_total_mb:.0f} MB total limit for one batch"
                )

            if not _looks_like_a_real_document(contents, suffix):
                # Extension lied about the content — don't write it, don't
                # count it as uploaded, but don't fail the whole batch over
                # one bad file either. Same posture as upload_images.
                rejected += 1
                continue

            # Random prefix avoids two uploads with the same filename
            # colliding — in Drive as well as in the local staging folder.
            dest_name = f"{uuid.uuid4().hex[:8]}_{original_name}"

            try:
                drive_result = await run_in_threadpool(
                    drive_storage.upload_bytes, contents, dest_name, dataset_id, folder_name,
                )
            except DriveStorageError as exc:
                raise ValidationError(f"could not store '{original_name}' to Google Drive: {exc}")
            uploaded_drive_ids.append(drive_result["file_id"])
            drive_refs[dest_name] = drive_result

            dest_path = upload_dir / dest_name
            dest_path.write_bytes(contents)
            written_paths.append(dest_path)
            saved += 1
    except ValidationError:
        # Fail the whole batch cleanly rather than leaving a partial local
        # staging folder or partial Drive uploads a retry would add to.
        for path in written_paths:
            path.unlink(missing_ok=True)
        for file_id in uploaded_drive_ids:
            await run_in_threadpool(drive_storage.delete, file_id)
        raise

    if saved == 0:
        raise ValidationError(
            f"no valid document files in upload ({rejected} rejected — checked extension and actual file content)"
        )

    try:
        # Same call POST /index-doc-folder makes, plus drive_refs so the
        # resulting records point at Drive instead of upload_dir — see
        # controllers/index_controller.py and
        # DocIndexingService.index_folder's docstring.
        stats = await index_controller.index_doc_folder(
            sessions, {"dataset_id": dataset_id, "folder": str(upload_dir), "drive_refs": drive_refs},
        )
        if dataset_id not in sessions.active_dataset_ids:
            await sessions.set_active_datasets(sessions.active_dataset_ids + [dataset_id])
    finally:
        # Local copies were staging only for text-extraction/embedding —
        # remove them whether indexing succeeded or not, same as
        # upload_images. A specific file's failed embedding (counted in
        # stats.failed, not raised) leaves its Drive copy in place rather
        # than rolling it back — same trade-off upload_images makes.
        for path in written_paths:
            path.unlink(missing_ok=True)
        try:
            upload_dir.rmdir()
        except OSError:
            pass

    return {**stats, "dataset_id": dataset_id, "uploaded": saved, "rejected": rejected}


async def sync_with_drive(
    sessions: DatasetSessionManager, dataset_id: str, folder_name: str,
    drive_storage: Optional[DriveStorage] = None,
) -> dict:
    """Reconciles already-indexed photos against Drive's current state —
    see IndexingService.sync_with_drive for what this actually removes
    and why. Same fail-closed posture as upload_images above: refuses
    outright rather than silently no-op'ing when Drive storage isn't
    configured, since a caller who clicked "Sync with Drive" and got a
    quiet 0-removed back would reasonably read that as "nothing was
    stale," not "this server can't check."
    """
    if drive_storage is None:
        raise ValidationError(
            "Google Drive storage isn't configured on this server (set GOOGLE_OAUTH_TOKEN_FILE "
            "and GOOGLE_DRIVE_ROOT_FOLDER_ID — run scripts/drive_auth_setup.py once to create "
            "the token file) — there's nothing to check indexed photos against."
        )
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)
    bundle = await sessions.get_or_build(dataset_id)
    result = await bundle.indexing_service.sync_with_drive(drive_storage, folder_name=(folder_name or "").strip() or None)
    return {**result, "dataset_id": dataset_id}


async def calibrate_threshold(
    sessions: DatasetSessionManager,
    dataset_id: str,
    labeled_queries: Optional[dict],
    negatives_per_query: int = 200,
    seed: int = 0,
) -> dict:
    """The admin-panel counterpart to scripts/calibrate_threshold.py's CLI
    — see services/threshold_calibration.py for the actual math, unchanged
    here. Runs against whatever is already indexed; nothing extra to set
    up beyond an indexed dataset (and, for the real text-to-image numbers,
    `labeled_queries` — the same {query text: [expected file_ids]} shape
    the CLI's queries.json uses).

    Both stats calls are synchronous numpy work over every embedding in
    the dataset — run_in_threadpool keeps that off the event loop the same
    way image/doc search's embedding calls already are (see
    ImageSearchService.search_by_text), so one calibration run doesn't
    stall every other concurrent request.
    """
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)
    bundle = await sessions.get_or_build(dataset_id)

    count = await bundle.image_store.count()
    if count == 0:
        raise ValidationError(f"dataset '{dataset_id}' has no indexed images yet — index a folder first")

    image_data = await bundle.image_store.get_all_with_embeddings()

    proxy_pos, proxy_neg = await run_in_threadpool(image_to_image_stats, image_data, seed=seed)

    result: dict = {
        "dataset_id": dataset_id,
        "indexed_count": count,
        "image_to_image_proxy": {
            "same_folder": proxy_pos.to_dict() if proxy_pos else None,
            "different_folder": proxy_neg.to_dict() if proxy_neg else None,
        },
        "text_to_image": None,
        "suggested_threshold": None,
    }

    labeled_queries = labeled_queries or {}
    if labeled_queries:
        positives, negatives = await run_in_threadpool(
            text_to_image_stats, image_data, sessions.embedder, labeled_queries,
            negatives_per_query=negatives_per_query, seed=seed,
        )
        result["text_to_image"] = {
            "true_positives": positives.to_dict() if positives else None,
            "true_negatives": negatives.to_dict() if negatives else None,
        }
        result["suggested_threshold"] = suggest_threshold(positives, negatives)

    return result


async def reclassify_photo_to_document(
    sessions: DatasetSessionManager, dataset_id: str, file_id: str,
    *, drive_storage: DriveStorage | None = None,
) -> dict:
    """Manually move one already-indexed photo into Documents
    (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 3) — see
    services/document_photo_router.py's `convert()` for what this
    actually does (OCR -> chunk -> embed -> upsert, pointing the new
    doc record straight at the original photo's own bytes rather than
    a file of its own — DRIVE_LABELS_SELECTION_PLAN.md Issue 6), and
    its module docstring for why the original photo's bytes are never
    deleted anywhere in this path.

    Unlike auto-classification at ingest time, this never checks the
    classifier's own word-count/confidence thresholds first: the person
    calling this endpoint already decided the photo belongs in
    Documents, and this is the manual override for exactly the cases
    the classifier gets wrong (a document too short to clear the
    threshold, or a low-quality scan the classifier isn't confident
    about) — see `services/document_photo_classifier.py`'s own
    docstring for how those thresholds work when the classifier decides
    on its own instead.

    `drive_storage` — see DocumentPhotoRouter.load_photo_bytes's own
    docstring on `drive_override`; passed straight through to it.
    routes/tenant_storage_routes.py's per-tenant caller passes that
    tenant's own connected Drive; routes/admin_routes.py's admin-only
    caller passes nothing, falling back to the dataset's router's own
    server-global Drive config.
    """
    file_id = (file_id or "").strip()
    if not file_id:
        raise ValidationError("file_id is required")
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)
    bundle = await sessions.get_or_build(dataset_id)

    record = bundle.image_catalog.load().get(file_id)
    if record is None:
        raise NotFoundError(f"no indexed photo '{file_id}' in dataset '{dataset_id}'")

    image_bytes = await run_in_threadpool(
        bundle.document_photo_router.load_photo_bytes, record.get("filepath", ""),
        drive_override=drive_storage,
    )

    filename = record.get("filename") or Path(file_id).name
    folder_name = record.get("folder_name") or str(Path(file_id).parent)
    year = record.get("year", "")

    doc_record = await bundle.document_photo_router.convert(
        image_bytes=image_bytes, filename=filename, folder_name=folder_name, year=year, source_image=record,
    )
    if doc_record is None:
        # Most commonly: this photo genuinely has no legible text (or
        # rapidocr_onnxruntime isn't installed — see
        # DocumentPhotoRouter.classify's own docstring for that setup
        # case). Refuse rather than delete a working image record for a
        # document that would come out with zero searchable text.
        raise ValidationError(
            "could not extract any text from this photo — it may not actually contain readable "
            "text, or document-photo classification isn't set up on this server"
        )

    await bundle.image_store.delete([file_id])
    bundle.image_catalog.remove_many([file_id])

    return {"dataset_id": dataset_id, "file_id": doc_record["file_id"], "source_type": "photo"}


async def reclassify_document_to_photo(
    sessions: DatasetSessionManager, dataset_id: str, file_id: str,
    *, drive_storage: DriveStorage | None = None,
) -> dict:
    """Manually move a converted document back into Photos — the reverse
    of reclassify_photo_to_document above. Only works on a document that
    was itself produced by a photo -> document conversion (`source_type
    == "photo"`, set by `DocumentPhotoRouter.convert`); a real document
    uploaded directly as a PDF/DOCX/etc. was never a photo and has
    nothing to revert to — see `DocumentPhotoRouter.revert_to_photo`'s
    own docstring for the ValidationError/NotFoundError it raises for
    that and other failure cases (original image bytes no longer
    reachable, etc.), which this function passes straight through.

    `drive_storage` — same reasoning as reclassify_photo_to_document
    above; passed straight through to revert_to_photo's own
    drive_override.
    """
    file_id = (file_id or "").strip()
    if not file_id:
        raise ValidationError("file_id is required")
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)
    bundle = await sessions.get_or_build(dataset_id)

    record = bundle.doc_catalog.load().get(file_id)
    if record is None:
        raise NotFoundError(f"no indexed document '{file_id}' in dataset '{dataset_id}'")

    image_record = await bundle.document_photo_router.revert_to_photo(
        doc_record=record, drive_override=drive_storage,
    )

    return {
        "dataset_id": dataset_id,
        "file_id": f"{image_record['folder_name']}/{image_record['filename']}",
        "source_type": "image",
    }


async def bulk_delete_photos(sessions: DatasetSessionManager, dataset_id: str, file_ids: list) -> dict:
    """Removes each of `file_ids` from the image vector store + catalog
    only — DRIVE_LABELS_SELECTION_PLAN.md Issue 4's "delete", bulk
    version, backing the selection tray's Delete button
    (routes/tenant_storage_routes.py's POST /tenant-storage/images/delete).

    Index-only: never touches the underlying file in Drive or on local
    disk. This is the decision Issue 4 flagged as needing to be made
    before building ("does delete only remove the item from this app's
    index... or does it also delete the file from Drive itself?"),
    resolved here as index-only — same posture the reclassify/move
    actions already take (DocumentPhotoRouter never deletes the
    original photo either), and the lower-risk option given how
    unrecoverable a real Drive delete would be. A tenant's own Drive
    stays theirs to manage; this app only manages what it's indexed
    from it.

    Per-item try/except (mirroring IndexingService.index_folder's
    batch-embed fallback posture) so one bad id in a bulk selection
    doesn't fail the whole request — the frontend's bulk-delete flow
    (features/selection/selection.js's bulkDelete) needs a partial
    deleted/failed breakdown to show a clear summary, not an
    all-or-nothing error.
    """
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)
    file_ids = [f.strip() for f in (file_ids or []) if isinstance(f, str) and f.strip()]
    if not file_ids:
        raise ValidationError("file_ids is required")
    bundle = await sessions.get_or_build(dataset_id)

    catalog = bundle.image_catalog.load()
    deleted, failed = [], []
    for file_id in file_ids:
        if file_id not in catalog:
            failed.append({"file_id": file_id, "error": "not found"})
            continue
        try:
            await bundle.image_store.delete([file_id])
            bundle.image_catalog.remove_many([file_id])
            deleted.append(file_id)
        except Exception as exc:  # noqa: BLE001 — one bad id must not sink the rest of the batch
            failed.append({"file_id": file_id, "error": str(exc)})
    return {"dataset_id": dataset_id, "deleted": deleted, "failed": failed}


async def bulk_delete_documents(sessions: DatasetSessionManager, dataset_id: str, file_ids: list) -> dict:
    """Same as bulk_delete_photos above, for the doc store/catalog.
    Deletes every chunk of each named document (chunk_total from its
    own catalog record, same chunk_id derivation
    DocumentPhotoRouter.revert_to_photo already uses), not just its
    first chunk — leaving the rest of a multi-chunk PDF's text
    orphaned in the vector store would make it still show up in
    search results with no catalog entry / no way to open it."""
    dataset_id = _validate_dataset_id((dataset_id or "").strip() or sessions.active_dataset_id)
    file_ids = [f.strip() for f in (file_ids or []) if isinstance(f, str) and f.strip()]
    if not file_ids:
        raise ValidationError("file_ids is required")
    bundle = await sessions.get_or_build(dataset_id)

    catalog = bundle.doc_catalog.load()
    deleted, failed = [], []
    for file_id in file_ids:
        record = catalog.get(file_id)
        if record is None:
            failed.append({"file_id": file_id, "error": "not found"})
            continue
        try:
            chunk_total = record.get("chunk_total", 1)
            chunk_ids = [f"{file_id}::{idx:04d}" for idx in range(chunk_total)]
            await bundle.doc_store.delete(chunk_ids)
            bundle.doc_catalog.remove_many([file_id])
            deleted.append(file_id)
        except Exception as exc:  # noqa: BLE001 — one bad id must not sink the rest of the batch
            failed.append({"file_id": file_id, "error": str(exc)})
    return {"dataset_id": dataset_id, "deleted": deleted, "failed": failed}