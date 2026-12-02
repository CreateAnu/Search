"""Google Drive storage via a personal-account OAuth credential.

Once configured, this is where a browser upload's original file bytes
live — not on local disk. See controllers/admin_controller.py's
upload_images(): it uploads each accepted file here first, embeds off a
short-lived local temp copy (the embedding step needs a real
file path), then deletes that temp copy once indexing succeeds. The
indexed record's metadata carries this file's Drive file_id/URL instead
of a local filepath — see services/indexing_service.py's `drive_refs`
param — and services/media_service.py fetches bytes back from here (via
download_bytes) to serve thumbnails/full images, so a private archive
photo is never made Drive-public and never has a second copy on disk.

OAuth user credentials, not a service account: a service account has no
storage quota of its own outside a Shared Drive, so it can't write into a
personal "My Drive" folder (uploads fail with a storage-quota error) —
that's why this isn't `google.oauth2.service_account` anymore. Using OAuth
means writes land under *your* account and count against *your* quota,
same as if you'd dragged the file into Drive yourself.

The interactive consent step (the browser popup that asks you to approve
access) can only happen once, out of band — it can't run inside this
async server process. `scripts/drive_auth_setup.py` is the one-time CLI
that does that consent and writes the resulting refresh token to
GOOGLE_OAUTH_TOKEN_FILE. This class only ever *reads* that file and
silently refreshes it — it never launches a browser or blocks on input,
so server startup stays unattended after that one-time setup.

Every method here is blocking — google-api-python-client wraps httplib2,
not asyncio — so every call site must run these through
`run_in_threadpool`, the same convention indexing_service.py already uses
for the (also blocking) embedding calls.
"""
from __future__ import annotations

import io
import mimetypes
from pathlib import Path

import httplib2
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

# Kept identical to the scope scripts/drive_auth_setup.py requests consent
# for — a token minted under a narrower scope won't satisfy this one, and
# vice versa (Drive will reject the mismatch at refresh time).
_SCOPES = ["https://www.googleapis.com/auth/drive"]

# googleapiclient defaults to num_retries=0 (i.e. zero retries) on every
# call — a bare socket/SSL read timeout, which happens routinely on a
# normal home/office connection talking to Drive, was propagating on the
# very first hiccup instead of being retried with backoff like
# google-api-python-client already knows how to do. This is that opt-in.
_NUM_RETRIES = 3
# httplib2's own default is also not a fixed, generous value across
# versions/platforms — set one explicitly rather than inherit whatever
# that happens to be.
_TIMEOUT_SECONDS = 60
# HttpError covers HTTP-level error *responses* (4xx/5xx) — it does NOT
# cover a connection dying before any response arrives, which is exactly
# what "TimeoutError: The read operation timed out" is. socket.timeout,
# ssl.SSLError, and ConnectionError are all OSError subclasses in Python
# 3, so this one tuple catches the connection-level failures too; without
# it, a network blip that outlasted the retries above would still escape
# as a raw traceback instead of the clean DriveStorageError callers
# expect (see admin_controller.upload_images / media_service._load_image_bytes).
_DRIVE_ERRORS = (HttpError, httplib2.HttpLib2Error, OSError)


class DriveStorageError(Exception):
    """Raised for any Drive API failure — auth, network, quota, not-found.
    Callers treat this like any other upstream-storage failure (e.g. a
    disk-full OSError used to be) — see admin_controller.upload_images's
    rollback handling."""


class DriveStorage:
    """One user-authorized account + one root folder. Folder layout mirrors
    the local one it replaces: root_folder_id / dataset_id / folder_name /
    <files>, so the archive stays browsable in the Drive UI the same way
    it was browsable on disk.

    root_folder_id is just a normal folder in the authorized account's My
    Drive (or one they have Editor on) — no Shared Drive needed."""

    def __init__(self, token_file: Path, root_folder_id: str):
        self._token_file = token_file
        self._root_folder_id = root_folder_id
        self._service = None  # built lazily on first real call — see _client()
        self._folder_id_cache: dict[tuple[str, str], str] = {}

    def _load_credentials(self) -> Credentials:
        if not self._token_file.exists():
            raise DriveStorageError(
                f"no Google Drive credential at '{self._token_file}'. Run "
                f"`python scripts/drive_auth_setup.py` once to sign in and "
                f"create it, then restart the server."
            )
        try:
            creds = Credentials.from_authorized_user_file(str(self._token_file), scopes=_SCOPES)
        except Exception as exc:
            raise DriveStorageError(
                f"could not read Google Drive credential from '{self._token_file}': {exc}. "
                f"Re-run `python scripts/drive_auth_setup.py` to recreate it."
            ) from exc

        if creds.valid:
            return creds

        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(GoogleAuthRequest())
            except Exception as exc:
                raise DriveStorageError(
                    f"Google Drive credential in '{self._token_file}' could not be refreshed "
                    f"({exc}). Re-run `python scripts/drive_auth_setup.py` to re-authorize."
                ) from exc
            # Refreshing rotates the access token (and sometimes the
            # refresh token) — persist so the next boot doesn't have to
            # refresh again immediately, and so a rotated refresh token
            # isn't silently lost.
            self._token_file.write_text(creds.to_json(), encoding="utf-8")
            return creds

        raise DriveStorageError(
            f"Google Drive credential in '{self._token_file}' is invalid and has no refresh "
            f"token. Re-run `python scripts/drive_auth_setup.py` to re-authorize."
        )

    def _client(self):
        if self._service is None:
            credentials = self._load_credentials()
            try:
                # Built explicitly (rather than build(..., credentials=...),
                # which constructs its own httplib2.Http() internally with
                # whatever that version's default timeout is) so
                # _TIMEOUT_SECONDS is guaranteed, not inherited.
                http = AuthorizedHttp(credentials, http=httplib2.Http(timeout=_TIMEOUT_SECONDS))
                self._service = build("drive", "v3", http=http, cache_discovery=False)
            except Exception as exc:
                raise DriveStorageError(f"could not initialize the Google Drive client: {exc}") from exc
        return self._service

    def _get_or_create_folder(self, name: str, parent_id: str) -> str:
        service = self._client()
        # Drive query strings use single-quoted literals; a raw ' in a
        # dataset_id/folder_name would otherwise break the query syntax
        # rather than just fail to match — both are already validated
        # elsewhere (dataset_registry._validate_dataset_id / admin_controller.
        # _safe_folder_name) to a safe charset, but escaping here too costs
        # nothing and doesn't rely on remembering that elsewhere.
        safe_name = name.replace("'", "\\'")
        query = (
            f"'{parent_id}' in parents and name = '{safe_name}' "
            "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        try:
            response = service.files().list(
                q=query,
                fields="files(id)",
                pageSize=1,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute(num_retries=_NUM_RETRIES)
        except _DRIVE_ERRORS as exc:
            raise DriveStorageError(f"could not look up Drive folder '{name}': {exc}") from exc

        matches = response.get("files", [])
        if matches:
            return matches[0]["id"]

        try:
            created = service.files().create(
                body={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
                fields="id",
                supportsAllDrives=True,
            ).execute(num_retries=_NUM_RETRIES)
        except _DRIVE_ERRORS as exc:
            raise DriveStorageError(f"could not create Drive folder '{name}': {exc}") from exc
        return created["id"]

    def _target_folder_id(self, dataset_id: str, folder_name: str) -> str:
        cache_key = (dataset_id, folder_name)
        cached = self._folder_id_cache.get(cache_key)
        if cached:
            return cached
        dataset_folder_id = self._get_or_create_folder(dataset_id, self._root_folder_id)
        target_folder_id = self._get_or_create_folder(folder_name, dataset_folder_id)
        self._folder_id_cache[cache_key] = target_folder_id
        return target_folder_id

    def upload_bytes(self, content: bytes, filename: str, dataset_id: str, folder_name: str) -> dict:
        """Blocking — call via run_in_threadpool. Returns {"file_id", "drive_url"}."""
        parent_id = self._target_folder_id(dataset_id, folder_name)
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        media = MediaIoBaseUpload(io.BytesIO(content), mimetype=mime_type, resumable=False)
        try:
            created = self._client().files().create(
                body={"name": filename, "parents": [parent_id]},
                media_body=media,
                fields="id, webViewLink",
                supportsAllDrives=True,
            ).execute(num_retries=_NUM_RETRIES)
        except _DRIVE_ERRORS as exc:
            raise DriveStorageError(f"upload failed for '{filename}': {exc}") from exc
        return {"file_id": created["id"], "drive_url": created.get("webViewLink", "")}

    def download_bytes(self, file_id: str) -> bytes:
        """Blocking — call via run_in_threadpool. Used by MediaService to
        serve thumbnails/full images straight from Drive."""
        try:
            request = self._client().files().get_media(fileId=file_id, supportsAllDrives=True)
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, request)
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=_NUM_RETRIES)
            return buf.getvalue()
        except _DRIVE_ERRORS as exc:
            raise DriveStorageError(f"download failed for file_id '{file_id}': {exc}") from exc

    def delete(self, file_id: str) -> None:
        """Best-effort rollback helper (e.g. admin_controller undoing a
        partially-failed upload batch) — swallow errors so a cleanup
        failure during an already-failing request doesn't mask the
        original error the caller is about to raise."""
        try:
            self._client().files().delete(fileId=file_id, supportsAllDrives=True).execute(num_retries=_NUM_RETRIES)
        except Exception:
            pass