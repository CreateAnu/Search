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
that's why this isn't `google.oauth2.service_account`. Using OAuth means
writes land under *your* account and count against *your* quota, same as
if you'd dragged the file into Drive yourself.

The interactive consent step (the browser popup that asks you to approve
access) can only happen once, out of band — it can't run inside this
async server process. `scripts/drive_auth_setup.py` is the one-time CLI
that does that consent and writes the resulting refresh token to
GOOGLE_OAUTH_TOKEN_FILE. This class only ever *reads* that file and
silently refreshes it — it never launches a browser or blocks on input,
so server startup stays unattended after that one-time setup.

Talks to the Drive v3 REST API directly over plain `requests` instead of
`google-api-python-client` (`googleapiclient`/`httplib2`) — that package
drags in a heavy transitive tree (google-api-core, protobuf, proto-plus,
googleapis-common-protos, uritemplate, httplib2, google-auth-httplib2)
for what is, underneath, just a handful of plain HTTP calls (list/create/
upload/download/delete against a REST API `requests` already talks to
everywhere else in this codebase — see HostedNomicEmbeddingProvider in
embedding_providers.py for the same pattern). `google-auth` +
`google-auth-oauthlib` stay: they're what actually loads/refreshes the
OAuth credential and mint the bearer token every call below sends; only
the "wrap every REST call in a generated client" layer is gone. See
V1_SCOPE_DECISIONS.md §1's optional/minor items.

Every method here is blocking (plain `requests`, not an async client) —
so every call site must run these through `run_in_threadpool`, same
convention indexing_service.py already uses for the (also blocking)
embedding calls.
"""
from __future__ import annotations

import json
import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials

# Kept identical to the scope scripts/drive_auth_setup.py requests consent
# for — a token minted under a narrower scope won't satisfy this one, and
# vice versa (Drive will reject the mismatch at refresh time). This is the
# single-tenant/operator path's scope only.
_SCOPES = ["https://www.googleapis.com/auth/drive"]

# Multi-tenant/self-serve path (controllers/drive_auth_controller.py,
# routes/drive_auth_routes.py) requests this narrower scope instead —
# access to files this app itself creates/opens, not the user's whole
# Drive. Deliberately different from _SCOPES above: self-serve signups
# from arbitrary users are exactly the case Google's stricter
# verification tiers exist for, and full `drive` access sits in a much
# heavier one than `drive.file` does. The trade-off: a user connecting
# this way can never grant access to files already sitting in their
# Drive from before they connected — only ones this app uploads from
# here on. See V1_SCOPE_DECISIONS.md §2 / V2_MULTI_TENANCY_PLAN.md.
DRIVE_FILE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]

_API_BASE = "https://www.googleapis.com/drive/v3"
_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"

# googleapiclient used to default to num_retries=10 for these calls (its
# own default of 0 was too eager to give up on a routine socket/SSL read
# timeout, which happens on a normal home/office connection talking to
# Drive) — this is that same retry budget, reimplemented as a plain
# backoff loop, same pattern as HostedNomicEmbeddingProvider._post_with_retry
# in embedding_providers.py.
_MAX_ATTEMPTS = 10
# httplib2's own default timeout wasn't a fixed, generous value across
# versions/platforms — set one explicitly rather than inherit whatever
# that happened to be.
_TIMEOUT_SECONDS = 60
# 403 covers Drive's own rate-limit responses (userRateLimitExceeded /
# rateLimitExceeded show up as 403, not 429, on this API) as well as
# genuine permission errors — only the rate-limit *reason* is retried;
# a real permission 403 raises immediately via _raise_for_status.
_RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}


class DriveStorageError(Exception):
    """Raised for any Drive API failure — auth, network, quota, not-found.
    Callers treat this like any other upstream-storage failure (e.g. a
    disk-full OSError used to be) — see admin_controller.upload_images's
    rollback handling."""


@dataclass(frozen=True)
class DriveRangeResult:
    """Return shape for download_bytes_range below — enough to
    reconstruct a matching HTTP response (200 or 206) without the caller
    (services/media_service.py) needing to know anything about how Drive
    itself formats a partial-content reply."""
    content: bytes
    status_code: int              # 200 (full body) or 206 (partial)
    content_range: Optional[str]  # e.g. "bytes 200-999/146515" — set only on 206
    total_size: int                # full file size, known either way


class DriveStorage:
    """One user-authorized account + one root folder. Folder layout mirrors
    the local one it replaces: root_folder_id / dataset_id / folder_name /
    <files>, so the archive stays browsable in the Drive UI the same way
    it was browsable on disk.

    root_folder_id is just a normal folder in the authorized account's My
    Drive (or one they have Editor on) — no Shared Drive needed."""

    def __init__(
        self,
        *,
        root_folder_id: str,
        token_file: Optional[Path] = None,
        credentials: Optional[Credentials] = None,
        on_refresh: Optional[Callable[[Credentials], None]] = None,
    ):
        """Two ways to construct this, matching the two Drive integrations:

        - `token_file` (single-tenant/operator path, app.py's lifespan):
          the cached credential is lazily loaded from disk on first use
          and a refresh is persisted back to the same file — exactly the
          original behavior, unchanged.
        - `credentials` (multi-tenant/self-serve path,
          dependencies.get_user_drive_storage): an already-loaded
          `Credentials` object, built fresh per request from a
          DriveCredentialsStore row. `on_refresh`, if given, is called
          with the refreshed credentials instead of writing to a file —
          the multi-tenant caller uses it to persist back to Postgres.
          If omitted, a refresh under this mode simply isn't persisted
          anywhere (fine for a short-lived object that's about to be
          discarded, not fine for anything long-lived).

        Exactly one of `token_file`/`credentials` must be given.
        """
        if token_file is None and credentials is None:
            raise ValueError("DriveStorage needs either token_file or credentials")
        self._token_file = token_file
        self._root_folder_id = root_folder_id
        self._credentials = credentials
        self._on_refresh = on_refresh
        self._session = requests.Session()
        self._folder_id_cache: dict[tuple[str, str], str] = {}

    @classmethod
    def from_credentials(
        cls,
        credentials: Credentials,
        root_folder_id: str,
        on_refresh: Optional[Callable[[Credentials], None]] = None,
    ) -> "DriveStorage":
        """Multi-tenant constructor — see dependencies.get_user_drive_storage.
        Cheap to call per-request (no network I/O unless a refresh is
        actually due), unlike the single-tenant instance which is built
        once in app.py's lifespan and lives in app.state for the whole
        process."""
        return cls(root_folder_id=root_folder_id, credentials=credentials, on_refresh=on_refresh)

    def create_root_folder(self, name: str) -> str:
        """One-off helper for a brand-new multi-tenant connection (see
        controllers/drive_auth_controller.handle_callback) — creates (or
        finds, if called again) a folder directly under the authorized
        account's My Drive root and returns its id, for storing as that
        user's root_folder_id from then on. Not used by the
        single-tenant path, which gets its root folder id from
        GOOGLE_DRIVE_ROOT_FOLDER_ID instead."""
        return self._get_or_create_folder(name, "root")

    # ── auth ──────────────────────────────────────────────────────────
    def _ensure_credentials(self) -> Credentials:
        """Loads the cached credential on first call (from disk, or
        already provided at construction — see __init__); on every call
        (cheap — `.valid`/`.expired` are local timestamp checks, no
        network round trip unless a refresh is actually due) makes sure
        it's still valid, refreshing and persisting the rotated token if
        not. googleapiclient's AuthorizedHttp used to do this refresh
        transparently before every call; this reproduces that same
        "always current" guarantee explicitly instead."""
        if self._credentials is None:
            if self._token_file is None:
                raise DriveStorageError("DriveStorage has neither a token_file nor credentials configured")
            if not self._token_file.exists():
                raise DriveStorageError(
                    f"no Google Drive credential at '{self._token_file}'. Run "
                    f"`python scripts/drive_auth_setup.py` once to sign in and "
                    f"create it, then restart the server."
                )
            try:
                self._credentials = Credentials.from_authorized_user_file(
                    str(self._token_file), scopes=_SCOPES
                )
            except Exception as exc:
                raise DriveStorageError(
                    f"could not read Google Drive credential from '{self._token_file}': {exc}. "
                    f"Re-run `python scripts/drive_auth_setup.py` to recreate it."
                ) from exc

        creds = self._credentials
        if creds.valid:
            return creds

        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(GoogleAuthRequest())
            except Exception as exc:
                raise DriveStorageError(
                    f"Google Drive credential could not be refreshed ({exc}). "
                    f"Re-run `python scripts/drive_auth_setup.py` to re-authorize, or, "
                    f"for a multi-tenant connection, reconnect via GET /auth/google/login."
                ) from exc
            # Refreshing rotates the access token (and sometimes the
            # refresh token) — persist so the next call doesn't have to
            # refresh again immediately, and so a rotated refresh token
            # isn't silently lost. Single-tenant: write the token file
            # back out, same as always. Multi-tenant: on_refresh persists
            # to Postgres instead — see dependencies.get_user_drive_storage.
            if self._on_refresh is not None:
                self._on_refresh(creds)
            elif self._token_file is not None:
                self._token_file.write_text(creds.to_json(), encoding="utf-8")
            return creds

        raise DriveStorageError(
            "Google Drive credential is invalid and has no refresh token. "
            "Re-run `python scripts/drive_auth_setup.py` to re-authorize, or, "
            "for a multi-tenant connection, reconnect via GET /auth/google/login."
        )

    def _auth_header(self) -> dict:
        return {"Authorization": f"Bearer {self._ensure_credentials().token}"}

    def get_access_token(self) -> str:
        """A currently-valid Google OAuth access token, refreshing first
        via `_ensure_credentials` if the cached one has expired — same
        refresh-and-persist path every other call on this class already
        goes through. Blocking — call via run_in_threadpool, same as
        every other method here.

        Used by GET /auth/google/picker-token to hand the frontend a
        live Google token for initializing the Picker widget with. This
        is deliberately NOT the same as this app's own Bearer session
        token (see controllers/drive_auth_controller.issue_token) —
        that's an HMAC token only this server can verify and Google has
        never seen; Picker needs an actual Google-issued token instead."""
        return self._ensure_credentials().token

    # ── HTTP plumbing ─────────────────────────────────────────────────
    def _request(self, method: str, url: str, *, context: str, not_found_ok: bool = False, **kwargs) -> requests.Response:
        """Issue one Drive REST call with retry/backoff, raising
        `DriveStorageError` (with `context` describing what was being
        attempted) once attempts are exhausted or a non-retryable error
        response comes back. Mirrors HostedNomicEmbeddingProvider's
        `_post_with_retry` in embedding_providers.py.

        not_found_ok=True hands a 404 response back to the caller instead
        of raising — for callers like get_file_metadata below, where "the
        file is gone" is an expected, meaningful outcome to check for, not
        a failure to report as a generic DriveStorageError. Never retried
        either way: a 404 isn't transient the way a rate limit or a 5xx is."""
        extra_headers = kwargs.pop("headers", {})
        last_error = "unknown error"
        for attempt in range(_MAX_ATTEMPTS):
            headers = {**self._auth_header(), **extra_headers}
            try:
                response = self._session.request(
                    method, url, headers=headers, timeout=_TIMEOUT_SECONDS, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout, OSError) as exc:
                last_error = str(exc)
                time.sleep(2 ** attempt)
                continue

            if response.status_code == 429 or (
                response.status_code == 403 and _is_rate_limit(response)
            ):
                retry_after = float(response.headers.get("Retry-After", 2 ** attempt))
                last_error = f"{response.status_code} rate limited (retry-after {retry_after}s)"
                time.sleep(retry_after)
                continue

            if response.status_code >= 500:
                last_error = f"{response.status_code}: {response.text[:300]}"
                time.sleep(2 ** attempt)
                continue

            if not_found_ok and response.status_code == 404:
                return response

            if not response.ok:
                raise DriveStorageError(
                    f"{context}: Drive API returned {response.status_code}: {response.text[:300]}"
                )

            return response

        raise DriveStorageError(f"{context}: Drive API unreachable after {_MAX_ATTEMPTS} attempts: {last_error}")

    def _get_or_create_folder(self, name: str, parent_id: str) -> str:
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
        response = self._request(
            "GET", f"{_API_BASE}/files",
            context=f"could not look up Drive folder '{name}'",
            params={
                "q": query, "fields": "files(id)", "pageSize": 1,
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            },
        )
        matches = response.json().get("files", [])
        if matches:
            return matches[0]["id"]

        response = self._request(
            "POST", f"{_API_BASE}/files",
            context=f"could not create Drive folder '{name}'",
            params={"fields": "id", "supportsAllDrives": "true"},
            json={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
        )
        return response.json()["id"]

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
        """Blocking — call via run_in_threadpool. Returns {"file_id", "drive_url"}.

        Uses Drive's "multipart upload" (uploadType=multipart): one
        multipart/related body with a JSON metadata part and a raw-bytes
        media part, hand-built below since `requests`' own `files=` param
        builds multipart/form-data, not the multipart/related this
        endpoint expects."""
        parent_id = self._target_folder_id(dataset_id, folder_name)
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        metadata = json.dumps({"name": filename, "parents": [parent_id]}).encode("utf-8")

        boundary = "drive-upload-boundary"
        body = (
            f"--{boundary}\r\n"
            f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + metadata + (
            f"\r\n--{boundary}\r\n"
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8") + content + f"\r\n--{boundary}--".encode("utf-8")

        response = self._request(
            "POST", f"{_UPLOAD_BASE}/files",
            context=f"upload failed for '{filename}'",
            params={"uploadType": "multipart", "fields": "id, webViewLink", "supportsAllDrives": "true"},
            data=body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        created = response.json()
        return {"file_id": created["id"], "drive_url": created.get("webViewLink", "")}

    def download_bytes(self, file_id: str) -> bytes:
        """Blocking — call via run_in_threadpool. Used by MediaService to
        serve thumbnails/full images straight from Drive."""
        response = self._request(
            "GET", f"{_API_BASE}/files/{file_id}",
            context=f"download failed for file_id '{file_id}'",
            params={"alt": "media", "supportsAllDrives": "true"},
        )
        return response.content

    def download_bytes_range(self, file_id: str, range_header: Optional[str] = None) -> DriveRangeResult:
        """Blocking — call via run_in_threadpool (or from code already
        running inside one — see controllers/media_controller.py, which
        wraps every MediaService call this way). Like download_bytes
        above, but forwards an HTTP Range header straight through to
        Drive's own `alt=media` download, which honors standard Range
        semantics — this is what lets GET /doc/raw
        (routes/media_routes.py) give a Drive-backed PDF the same
        page-by-page partial-streaming behavior Starlette's FileResponse
        gives a local file automatically, for PDF.js's benefit.

        Multi-range requests (`Range: bytes=0-99,200-299`) are not
        forwarded — no caller here (PDF.js) ever sends one, and building
        a multipart/byteranges response for one would be real complexity
        for a case that doesn't occur — a multi-range header is treated
        the same as no Range header at all: a full 200 response.
        """
        headers = {}
        if range_header and "," not in range_header:
            headers["Range"] = range_header
        response = self._request(
            "GET", f"{_API_BASE}/files/{file_id}",
            context=f"download failed for file_id '{file_id}'",
            params={"alt": "media", "supportsAllDrives": "true"},
            headers=headers,
        )
        # Drive may still answer 200 with the full body even when a Range
        # header was sent (e.g. the file is small enough it didn't bother,
        # or partial requests aren't supported for this particular file) —
        # status_code below reports Drive's actual answer either way, so
        # the route serves exactly what Drive returned rather than
        # asserting 206 happened just because it was requested.
        content_range = response.headers.get("Content-Range")
        if content_range:
            # "bytes 200-999/146515" -> 146515
            total_size = int(content_range.rsplit("/", 1)[-1])
        else:
            total_size = int(response.headers.get("Content-Length") or len(response.content))
        return DriveRangeResult(
            content=response.content,
            status_code=response.status_code,
            content_range=content_range,
            total_size=total_size,
        )

    def list_folder_files(self, folder_id: str) -> list[dict]:
        """Blocking — call via run_in_threadpool. Used by the login.html
        onboarding flow (see routes/drive_import_routes.py's
        /drive/folder-check and /drive/import-folder) to see whether a
        tenant-picked folder already has files worth importing, and then
        to actually list what to import — unlike upload_bytes/
        download_bytes above, which only ever touch a file this app
        already knows the id of, this walks an arbitrary folder the
        tenant chose via Google's folder picker. Paginates via
        `nextPageToken` since a real photo archive easily exceeds one
        response page (Drive's default/max is 1000 files/page). Returns
        a flat list of `{id, name, mimeType, createdTime}` — trashed
        files and sub-folders themselves are excluded by the query
        below, but this does NOT recurse into sub-folders (matches
        Picker's own single-folder-level selection semantics elsewhere
        in this app). `createdTime` (RFC3339 UTC, e.g.
        "2026-01-01T00:00:00.000Z" — lexicographically sortable as-is)
        is what services/drive_sync_worker.py uses to tell "existed
        before this folder was connected for sync" apart from "arrived
        afterwards" — see controllers/drive_import_controller.new_since.
        Every other caller here just ignores the extra field."""
        files: list[dict] = []
        page_token: Optional[str] = None
        safe_folder_id = folder_id.replace("'", "\\'")
        query = (
            f"'{safe_folder_id}' in parents and trashed = false "
            "and mimeType != 'application/vnd.google-apps.folder'"
        )
        while True:
            params = {
                "q": query, "fields": "nextPageToken, files(id, name, mimeType, createdTime)",
                "pageSize": 1000, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            response = self._request(
                "GET", f"{_API_BASE}/files", context=f"could not list Drive folder '{folder_id}'",
                params=params,
            )
            body = response.json()
            files.extend(body.get("files", []))
            page_token = body.get("nextPageToken")
            if not page_token:
                return files

    def list_subfolders(self, folder_id: str) -> list[dict]:
        """Blocking — call via run_in_threadpool. Immediate child folders
        of `folder_id` only (mimeType = folder) — this is list_folder_tree
        below's only caller, and that method is itself deliberately one
        level deep (see its own docstring), so this never recurses past
        `folder_id`'s direct children either. Paginates the same way
        list_folder_files does. Returns a flat list of `{id, name}`."""
        folders: list[dict] = []
        page_token: Optional[str] = None
        safe_folder_id = folder_id.replace("'", "\\'")
        query = (
            f"'{safe_folder_id}' in parents and trashed = false "
            "and mimeType = 'application/vnd.google-apps.folder'"
        )
        while True:
            params = {
                "q": query, "fields": "nextPageToken, files(id, name)",
                "pageSize": 1000, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            response = self._request(
                "GET", f"{_API_BASE}/files", context=f"could not list subfolders of Drive folder '{folder_id}'",
                params=params,
            )
            body = response.json()
            folders.extend(body.get("files", []))
            page_token = body.get("nextPageToken")
            if not page_token:
                return folders

    def list_folder_tree(self, root_folder_id: str) -> dict:
        """Blocking — call via run_in_threadpool. Used by
        controllers/drive_import_controller.list_importable_tree
        (POST /drive/import-root, plus the periodic sync loop in
        services/drive_sync_worker.py) to turn a tenant-picked *root*
        folder into "one album per immediate subfolder" — see
        services/indexing_service.py's index_all_subfolders, which this
        mirrors for local disk.

        One level deep, same posture as list_folder_files: the root's
        own loose files, plus, for each of the root's immediate
        subfolders, that subfolder's own files — but this does NOT walk
        into a sub-subfolder. That's a deliberate scope limit, not an
        oversight — matches the one-level-deep album convention
        this app already uses for local folders, and keeps this method's
        Drive API cost at a flat "1 + (number of immediate subfolders)"
        calls (each itself paginated by list_folder_files) rather than
        an unbounded walk of however deep a tenant's own folder structure
        happens to go.

        Returns {"root_files": [...], "subfolders": [{"id", "name",
        "files": [...]}, ...]} — every files list in the same raw
        `{id, name, mimeType}` shape list_folder_files returns; the
        caller (list_importable_tree) is what filters down to actually-
        importable images."""
        root_files = self.list_folder_files(root_folder_id)
        subfolders = self.list_subfolders(root_folder_id)
        return {
            "root_files": root_files,
            "subfolders": [
                {"id": sub["id"], "name": sub["name"], "files": self.list_folder_files(sub["id"])}
                for sub in subfolders
            ],
        }

    def get_file_metadata(self, file_id: str) -> Optional[dict]:
        """Cheap existence check — id/name/trashed fields only, no bytes
        transferred (unlike download_bytes) — for reconciling an already-
        indexed record against Drive's current state (see
        IndexingService.sync_with_drive). Returns None if the file is gone:
        either permanently deleted (Drive itself 404s) or moved to Trash.
        Trash reads as "gone" here even though Drive keeps it around for a
        30-day grace period — a viewer of this archive shouldn't keep
        seeing a photo its owner already deleted, on the assumption they
        might still undo it from Drive's own Trash later. Blocking — call
        via run_in_threadpool, same as every other method here."""
        response = self._request(
            "GET", f"{_API_BASE}/files/{file_id}",
            context=f"could not check file_id '{file_id}'",
            params={"fields": "id, name, trashed", "supportsAllDrives": "true"},
            not_found_ok=True,
        )
        if response.status_code == 404:
            return None
        data = response.json()
        return None if data.get("trashed") else data

    def delete(self, file_id: str) -> None:
        """Best-effort rollback helper (e.g. admin_controller undoing a
        partially-failed upload batch) — swallow errors so a cleanup
        failure during an already-failing request doesn't mask the
        original error the caller is about to raise."""
        try:
            self._request(
                "DELETE", f"{_API_BASE}/files/{file_id}",
                context=f"delete failed for file_id '{file_id}'",
                params={"supportsAllDrives": "true"},
            )
        except Exception:
            pass


def _is_rate_limit(response: requests.Response) -> bool:
    """True if a 403 response's Drive error body names a rate-limit
    reason specifically, as opposed to a genuine permission error (which
    should raise immediately, not retry)."""
    try:
        errors = response.json().get("error", {}).get("errors", [])
    except (ValueError, AttributeError):
        return False
    return any(e.get("reason") in _RATE_LIMIT_REASONS for e in errors)
