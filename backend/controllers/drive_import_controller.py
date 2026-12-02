"""Import already-existing Google Drive files (selected client-side via
the frontend's Google Picker widget — see GET /auth/google/picker-token
and frontend/features/drive-import/drive-import.js) into the signed-in
tenant's own dataset. This is the "index what I already have on Drive"
feature (POST /drive/import, /import-folder, /import-root) — an
explicit, on-demand action a tenant triggers themselves.

Deliberately mirrors admin_controller.upload_images's shape (stage bytes
locally -> call index_controller.index_folder -> clean up the local
staging copy) since it's the exact same downstream indexing pipeline —
the only real differences are (1) where the bytes come from
(DriveStorage.download_bytes off a file the user already owns, not
UploadFile.read() off a browser upload) and (2) what happens on failure.
An upload that fails can safely delete the Drive copy it just created
(see upload_images's rollback) — an *import* must never delete anything
from the user's Drive on failure, since these files existed before this
app ever touched them. Only the local staging copy is ever removed here,
in every code path, success or failure.

dataset_id is deliberately NOT caller-supplied here, unlike
upload_images's dataset_id param. Trusting a client-supplied dataset_id
would let one signed-in tenant's import write into another tenant's
dataset. Every import instead lands in `tenant_dataset_id`, resolved
server-side from the caller's TenantContext (dependencies.get_tenant_context)
by routes/drive_import_routes.py — which they can't spoof, since it comes
from their verified sign-in session, not a request body field.

This used to mint a separate `drive-{google_user_id}` dataset per
connected Google account and then splice it into
DatasetSessionManager's process-wide *active* set so it would show up
anywhere at all (see services/dataset_session.py's module docstring on
why "active" is server-global, not per-caller). That's what actually
caused cross-account data bleed in practice: the moment a second Google
account connected Drive and imported anything, its dataset joined the
same global active list every *other* unscoped request — including a
different signed-in tenant's own search/album/document calls — was
defaulting to, so its photos started showing up in results they never
asked for. Landing every import straight in the caller's own
tenant.default_dataset_id (created once at sign-in — see
services/tenancy/tenancy_service.ensure_default_tenant_and_dataset) and
relying on the tenant-scoped controllers forcing dataset_id to that same
id (see controllers/request_helpers.py's tenant_context override) makes
touching the active set here both unnecessary and the wrong tool for the
job: get_or_build works for any dataset_id whether or not it's "active"
(see services/dataset_session.py), so a signed-in tenant's own requests
always reach their own data without depending on mutable global server
state at all. folder_name stays freely chosen, same as upload_images —
it's just an event/album grouping within that tenant's own dataset.
"""
from __future__ import annotations

from pathlib import Path

from fastapi.concurrency import run_in_threadpool

from config import Settings
from controllers import index_controller
from controllers.admin_controller import (
    VALID_IMAGE_EXTENSIONS, _looks_like_a_real_document, _looks_like_a_real_image, _safe_folder_name,
)
from services.dataset_session import DatasetSessionManager
from services.doc_indexing_service import VALID_DOC_EXTENSIONS
from services.drive_storage import DriveStorage, DriveStorageError
from services.import_jobs import ImportJobStatus
from utils.exceptions import ValidationError

# How many files download_bytes+index_folder handles per call inside
# run_import_folder_job below — small enough that ImportJobStatus.processed
# (and so the frontend's progress bar — see login.js/app.js) advances in
# reasonably fine-grained steps for a large folder, large enough that a
# few-hundred-file folder doesn't spend most of its time in per-batch
# indexing overhead instead of actual embedding work.
_FOLDER_IMPORT_BATCH_SIZE = 10


async def list_importable_files(drive: DriveStorage, folder_id: str) -> list[dict]:
    """Shared by GET /drive/folder-check and POST /drive/import-folder
    (routes/drive_import_routes.py) — lists a Drive folder's contents and
    filters down to what this app can actually import, in the same
    {file_id, name, url} shape import_drive_files below already expects
    (url left blank; only used for the picker-selected path's drive_url,
    which isn't meaningful for a whole-folder import the same way).
    Filtering here (not just inside import_drive_files) is what lets
    folder-check report an accurate "0 importable files" for e.g. a
    folder full of Google Docs-native files or unsupported formats,
    rather than a raw file count that would overpromise."""
    all_files = await run_in_threadpool(drive.list_folder_files, folder_id)
    return _importable(all_files)


def _importable(files: list[dict]) -> list[dict]:
    """The extension filter list_importable_files/list_importable_tree
    both apply, factored out once both existed so it can't drift between
    the single-folder and whole-root listing paths. `created_time` rides
    along (Drive's raw createdTime string, or None if the caller's own
    `files` didn't have one), same as it always carried the `url` field
    for a whole-folder listing even though nothing downstream reads it.

    Covers both images and documents (VALID_IMAGE_EXTENSIONS +
    VALID_DOC_EXTENSIONS) — same two types the browser-upload path
    (admin_controller.upload_images / upload_documents) already accepts.
    Each entry carries a `kind` ("image" or "doc") so
    _run_import_batches below can route it to the matching pipeline
    (import_drive_files vs import_drive_documents) without re-deriving
    the extension check a second time.
    """
    result = []
    for f in files:
        suffix = Path(f.get("name") or "").suffix.lower()
        if suffix in VALID_IMAGE_EXTENSIONS:
            kind = "image"
        elif suffix in VALID_DOC_EXTENSIONS:
            kind = "doc"
        else:
            continue
        result.append({
            "file_id": f["id"], "name": f["name"], "url": "", "created_time": f.get("createdTime"), "kind": kind,
        })
    return result


async def list_importable_tree(drive: DriveStorage, root_folder_id: str, root_folder_name: str) -> list[dict]:
    """Used by POST /drive/import-root (a manual, on-demand "index what's
    already in this whole folder tree" call — see that route). Walks a
    tenant-picked *root* folder (DriveStorage.list_folder_tree) and turns
    it into one album per immediate subfolder, filtered down to
    importable images and documents the same way list_importable_files
    filters a single folder.

    Returns a list of {"folder_name", "files"} — "files" in the same
    {file_id, name, url} shape list_importable_files returns, ready to
    hand straight to import_drive_files. One entry per non-empty
    subfolder (album name = that subfolder's own name), plus, only when
    the root itself has any importable loose files sitting directly in
    it (not inside any subfolder), one more entry named `root_folder_name`
    for those — so nothing importable inside the connected root is
    silently skipped just for not living in a subfolder. Empty
    subfolders (no importable files) are dropped rather than creating an
    empty album for them."""
    tree = await run_in_threadpool(drive.list_folder_tree, root_folder_id)

    albums: list[dict] = []
    root_files = _importable(tree["root_files"])
    if root_files:
        albums.append({"folder_name": root_folder_name, "files": root_files})
    for sub in tree["subfolders"]:
        sub_files = _importable(sub["files"])
        if sub_files:
            albums.append({"folder_name": sub["name"], "files": sub_files})
    return albums


async def _run_import_batches(
    config: Settings, sessions: DatasetSessionManager, drive: DriveStorage,
    tenant_dataset_id: str, folder_name: str, files: list[dict], status: ImportJobStatus,
) -> None:
    """The batch-at-a-time loop shared by run_import_folder_job (one
    album) and run_import_root_job (several albums, one call of this per
    album) below — factored out once both existed so there's exactly one
    place that walks `files` in chunks of _FOLDER_IMPORT_BATCH_SIZE,
    calling import_drive_files/import_drive_documents (the same
    download-stage-index pipelines the Picker-based import paths use)
    and advancing `status` as it goes.

    `files` can be a mix of images and documents — each entry's `kind`
    (set by _importable above) decides which pipeline it goes through;
    images and documents are batched and imported separately (each still
    in chunks of _FOLDER_IMPORT_BATCH_SIZE) so a mixed folder doesn't
    need a combined import function that understands both. A whole
    failed batch (e.g. one oversized file tripping
    config.admin_upload_max_total_mb) is counted as `failed` and the
    loop moves on to the next batch rather than aborting the whole
    import — a single bad file (or one transient Drive error) shouldn't
    cost the tenant every other item in this album, let alone every
    other album in the root."""
    status.current_folder = folder_name
    images = [f for f in files if f.get("kind") != "doc"]  # default to image for any pre-kind caller/test data
    docs = [f for f in files if f.get("kind") == "doc"]
    for kind_files, import_fn, counter_attr in (
        (images, import_drive_files, "imported_images"),
        (docs, import_drive_documents, "imported_docs"),
    ):
        for i in range(0, len(kind_files), _FOLDER_IMPORT_BATCH_SIZE):
            batch = kind_files[i:i + _FOLDER_IMPORT_BATCH_SIZE]
            try:
                result = await import_fn(config, sessions, drive, tenant_dataset_id, folder_name, batch)
                status.imported += result["imported"]
                setattr(status, counter_attr, getattr(status, counter_attr) + result["imported"])
                status.rejected += result["rejected"]
            except ValidationError as exc:
                status.failed += len(batch)
                status.error = str(exc)
            status.processed += len(batch)


async def run_import_folder_job(
    config: Settings, sessions: DatasetSessionManager, drive: DriveStorage,
    tenant_dataset_id: str, folder_name: str, files: list[dict], status: ImportJobStatus,
) -> None:
    """The actual background work behind POST /drive/import-folder —
    created as a fire-and-forget asyncio.Task by that route (see
    routes/drive_import_routes.py), which has already called
    ImportJobStore.start() — and so already knows `status.total` — before
    this ever starts running. One album (`folder_name`); see
    run_import_root_job below for the "one root, several albums" variant
    POST /drive/import-root uses."""
    status.folders_total = 1
    await _run_import_batches(config, sessions, drive, tenant_dataset_id, folder_name, files, status)
    status.folders_done = 1
    status.done = True


async def run_import_root_job(
    config: Settings, sessions: DatasetSessionManager, drive: DriveStorage,
    tenant_dataset_id: str, albums: list[dict], status: ImportJobStatus,
) -> None:
    """The background work behind POST /drive/import-root — imports a
    whole Drive root as several albums (one per immediate subfolder,
    plus one for the root's own loose files if any — see
    list_importable_tree) by calling _run_import_batches once per album,
    in order, rather than a separate "import a whole tree" implementation.
    `albums` is precomputed by the caller rather than recomputed here so
    `status.total` — set by the caller from that same list, before this
    starts running, same contract run_import_folder_job already has —
    matches exactly what this loop is about to walk.

    Also idempotent by construction as a second line of defense: each
    staged file's id is derived from its Drive file_id (see
    import_drive_files), so even a file that somehow made it through
    twice would just skip re-embedding via IndexingService.index_folder's
    own existence check rather than duplicate anything."""
    status.folders_total = len(albums)
    for album in albums:
        await _run_import_batches(
            config, sessions, drive, tenant_dataset_id, album["folder_name"], album["files"], status,
        )
        status.folders_done += 1
    status.done = True


async def import_drive_files(
    config: Settings, sessions: DatasetSessionManager, drive: DriveStorage,
    tenant_dataset_id: str, folder_name: str, files: list[dict],
) -> dict:
    if not files:
        raise ValidationError("at least one file is required")
    if len(files) > config.admin_upload_max_files:
        raise ValidationError(f"too many files in one import (max {config.admin_upload_max_files})")

    folder_name = _safe_folder_name(folder_name)
    dataset_id = tenant_dataset_id

    # Same "local disk is a short-lived staging area, Drive is the
    # system of record" pattern as upload_images — the embedding step
    # needs a real file path to read; nothing here survives past this
    # request (see the `finally` block below).
    upload_dir = config.datasets_dir / dataset_id / "_uploads" / folder_name
    upload_dir.mkdir(parents=True, exist_ok=True)

    max_file_bytes = config.admin_upload_max_file_mb * 1024 * 1024
    max_total_bytes = config.admin_upload_max_total_mb * 1024 * 1024

    saved = rejected = 0
    total_bytes = 0
    written_paths: list[Path] = []
    drive_refs: dict[str, dict] = {}

    try:
        for picked in files:
            file_id = (picked.get("file_id") or "").strip()
            original_name = Path(picked.get("name") or "").name
            drive_url = picked.get("url") or ""
            if not file_id or not original_name:
                rejected += 1
                continue

            # pickDriveFiles's own Picker view is configured to only
            # offer images (see
            # frontend/features/drive-import/drive-import.js) and
            # _run_import_batches only ever routes kind="image" entries
            # here, so this should rarely trip — kept as defense in
            # depth rather than trusting the client-side filter alone,
            # same reasoning as
            # _looks_like_a_real_image below.
            suffix = Path(original_name).suffix.lower()
            if suffix not in VALID_IMAGE_EXTENSIONS:
                rejected += 1
                continue

            try:
                contents = await run_in_threadpool(drive.download_bytes, file_id)
            except DriveStorageError as exc:
                raise ValidationError(f"could not download '{original_name}' from Google Drive: {exc}")

            if len(contents) > max_file_bytes:
                raise ValidationError(
                    f"'{original_name}' is over the {config.admin_upload_max_file_mb:.0f} MB per-file limit"
                )
            total_bytes += len(contents)
            if total_bytes > max_total_bytes:
                raise ValidationError(
                    f"import exceeds the {config.admin_upload_max_total_mb:.0f} MB total limit for one batch"
                )

            if not _looks_like_a_real_image(contents):
                rejected += 1
                continue

            # Prefixed with (part of) the file's own Drive id rather than
            # a random uuid (upload_images' approach) — file_id is already
            # a unique, filesystem-safe token, so this doubles as a
            # traceable link back to the source file without needing a
            # second lookup, and re-importing the same file twice in one
            # batch can't collide on staged filename either.
            dest_name = f"{file_id[:8]}_{original_name}"
            dest_path = upload_dir / dest_name

            dest_path.write_bytes(contents)
            written_paths.append(dest_path)
            drive_refs[dest_name] = {"file_id": file_id, "drive_url": drive_url}
            saved += 1
    except ValidationError:
        # Only the local staging copy is ever rolled back — see module
        # docstring for why the source Drive file must never be touched,
        # unlike upload_images' rollback (which deletes Drive files it
        # just created itself).
        for path in written_paths:
            path.unlink(missing_ok=True)
        raise

    if saved == 0:
        raise ValidationError(
            f"no valid image files selected ({rejected} rejected — checked extension and actual image content)"
        )

    try:
        # Same call upload_images makes, into the exact same pipeline —
        # see services/indexing_service.py's module docstring for why
        # this is a single implementation shared by every caller.
        stats = await index_controller.index_folder(
            sessions, {"dataset_id": dataset_id, "folder": str(upload_dir), "drive_refs": drive_refs},
        )
    finally:
        for path in written_paths:
            path.unlink(missing_ok=True)
        try:
            upload_dir.rmdir()
        except OSError:
            pass  # non-empty (shouldn't happen) or already gone — either way, fine

    return {**stats, "dataset_id": dataset_id, "imported": saved, "rejected": rejected}


async def import_drive_documents(
    config: Settings, sessions: DatasetSessionManager, drive: DriveStorage,
    tenant_dataset_id: str, folder_name: str, files: list[dict],
) -> dict:
    """Document counterpart to import_drive_files above — same
    download-stage-index shape (drive.download_bytes -> local staging
    copy -> index_controller.index_doc_folder -> staging cleanup), same
    dataset_id-from-caller-context contract (see module docstring), same
    never-touch-the-source-Drive-file-on-failure rule. Only real
    differences from import_drive_files: VALID_DOC_EXTENSIONS instead of
    VALID_IMAGE_EXTENSIONS, config.admin_upload_max_doc_file_mb /
    admin_upload_max_doc_total_mb instead of the image-sized limits (a
    multi-hundred-page PDF is nowhere near a photo's size), and
    index_doc_folder instead of index_folder. Called by
    _run_import_batches for any file _importable tagged kind="doc" —
    same batching, same per-batch failure isolation as the image path.
    """
    if not files:
        raise ValidationError("at least one file is required")
    if len(files) > config.admin_upload_max_files:
        raise ValidationError(f"too many files in one import (max {config.admin_upload_max_files})")

    folder_name = _safe_folder_name(folder_name)
    dataset_id = tenant_dataset_id

    # Same short-lived staging pattern as import_drive_files — see that
    # function's comment just above its own upload_dir.
    upload_dir = config.datasets_dir / dataset_id / "_uploads" / folder_name
    upload_dir.mkdir(parents=True, exist_ok=True)

    max_file_bytes = config.admin_upload_max_doc_file_mb * 1024 * 1024
    max_total_bytes = config.admin_upload_max_doc_total_mb * 1024 * 1024

    saved = rejected = 0
    total_bytes = 0
    written_paths: list[Path] = []
    drive_refs: dict[str, dict] = {}

    try:
        for picked in files:
            file_id = (picked.get("file_id") or "").strip()
            original_name = Path(picked.get("name") or "").name
            drive_url = picked.get("url") or ""
            if not file_id or not original_name:
                rejected += 1
                continue

            # pickDriveDocuments's own Picker view is configured to only
            # offer documents (see
            # frontend/features/drive-import/drive-import.js) and
            # _run_import_batches only ever routes kind="doc" entries
            # here, so this should rarely trip — kept as defense in
            # depth rather than trusting the client-side filter alone,
            # same reasoning as import_drive_files' VALID_IMAGE_EXTENSIONS
            # check.
            suffix = Path(original_name).suffix.lower()
            if suffix not in VALID_DOC_EXTENSIONS:
                rejected += 1
                continue

            try:
                contents = await run_in_threadpool(drive.download_bytes, file_id)
            except DriveStorageError as exc:
                raise ValidationError(f"could not download '{original_name}' from Google Drive: {exc}")

            if len(contents) > max_file_bytes:
                raise ValidationError(
                    f"'{original_name}' is over the {config.admin_upload_max_doc_file_mb:.0f} MB per-file limit"
                )
            total_bytes += len(contents)
            if total_bytes > max_total_bytes:
                raise ValidationError(
                    f"import exceeds the {config.admin_upload_max_doc_total_mb:.0f} MB total limit for one batch"
                )

            if not _looks_like_a_real_document(contents, suffix):
                rejected += 1
                continue

            # Same file_id-prefixed staging name as import_drive_files,
            # same reasoning (traceable back to source, collision-proof
            # within one batch).
            dest_name = f"{file_id[:8]}_{original_name}"
            dest_path = upload_dir / dest_name

            dest_path.write_bytes(contents)
            written_paths.append(dest_path)
            drive_refs[dest_name] = {"file_id": file_id, "drive_url": drive_url}
            saved += 1
    except ValidationError:
        for path in written_paths:
            path.unlink(missing_ok=True)
        raise

    if saved == 0:
        raise ValidationError(
            f"no valid document files selected ({rejected} rejected — checked extension and actual file content)"
        )

    try:
        # Same call POST /index-doc-folder and admin_controller.
        # upload_documents make, into the exact same pipeline — see
        # services/doc_indexing_service.py's module docstring.
        stats = await index_controller.index_doc_folder(
            sessions, {"dataset_id": dataset_id, "folder": str(upload_dir), "drive_refs": drive_refs},
        )
    finally:
        for path in written_paths:
            path.unlink(missing_ok=True)
        try:
            upload_dir.rmdir()
        except OSError:
            pass  # non-empty (shouldn't happen) or already gone — either way, fine

    return {**stats, "dataset_id": dataset_id, "imported": saved, "rejected": rejected}
