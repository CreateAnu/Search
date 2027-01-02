'use strict';

/* ============================================================================
 * Smart_PY2.0 — Archive Explorer front-end
 * API layer: typed errors, input validation, and the ApiClient.
 *
 * This is the ONLY file in the app that knows an HTTP endpoint exists.
 * Everything else (rendering, state, search strategies) imports from here
 * and talks to `api`, never to `fetch()` directly.
 *
 * Endpoint resolution + tunables live in config/app-config.js — this file
 * just consumes AppConfig, it doesn't decide it.
 * ========================================================================== */
import { AppConfig } from '../config/app-config.js';

/* ── ERRORS (Defensibility) ─────────────────────────────────────────────────
 * Distinguishing "you gave me bad input" from "the network/server failed"
 * lets callers react appropriately instead of grep-ing an error string. */
export class ValidationError extends Error {
  constructor(message, field = null) {
    super(message);
    this.name = 'ValidationError';
    this.field = field;
  }
}

export class ApiError extends Error {
  constructor(message, { status = null, endpoint = null, code = null } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.endpoint = endpoint;
    // Machine-readable reason some routes send alongside "error" (e.g.
    // "daily_limit" from /descriptions/*); null when the server sent none.
    this.code = code;
  }
}

/* ── VALIDATION HELPERS (DRY / KISS) ────────────────────────────────────────
 * Small pure functions used anywhere user input needs checking before it's
 * trusted by a store or sent to the server. Paired with ValidationError
 * above, so they live alongside it. */
export function requireNonEmptyText(value, fieldName, maxLength = AppConfig.maxQueryLength) {
  const trimmed = String(value ?? '').trim();
  if (!trimmed) throw new ValidationError(`${fieldName} is required`, fieldName);
  if (trimmed.length > maxLength) throw new ValidationError(`${fieldName} is too long`, fieldName);
  return trimmed;
}

export function clampInt(value, min, max) {
  const n = Math.trunc(Number(value));
  if (Number.isNaN(n)) return min;
  return Math.min(max, Math.max(min, n));
}

/* ── MEDIA REF ENCODING ──────────────────────────────────────────────────
 * Mirrors backend/controllers/media_controller.py's decode_media_ref.
 * GET /thumb/{token} and GET /full/{token} carry the file reference as a
 * URL-safe base64 token in the path segment rather than a raw filepath
 * in a POST JSON body (restored REST semantics — see
 * backend/smart-py3-fix-plan.md #6). A raw filepath can't ride in a
 * single URL path segment as-is: a Windows path's backslashes and
 * drive-letter colon break path parsing, and a POSIX path's `/` would
 * fragment across segments. Standard base64 has the same problem (`+`,
 * `/`), so this uses the URL-safe alphabet and strips the `=` padding
 * (meaningless in a path segment; the backend re-derives it on decode). */
function encodeMediaRef(filepath) {
  const bytes = new TextEncoder().encode(filepath);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

// Cheap, undecoded peek at a bearer token's role segment — same trick
// backend/middleware/rate_limit.py's _peek_bearer_role uses server-side
// (see backend/utils/admin_auth.py's wire-format docstring: the role
// segment is plaintext, only the signature is secret). Never a
// validation and never trusted for anything security-relevant — a
// forged or expired token is still rejected by the backend exactly as
// before; this only ever changes which *message* an already-401'd
// request surfaces to a guest.
function _isGuestBearerToken(headers) {
  const authorization = headers?.Authorization || headers?.authorization || '';
  if (!authorization.startsWith('Bearer ')) return false;
  const parts = authorization.slice('Bearer '.length).split('.');
  return parts.length === 4 && parts[1] === 'guest';
}

/* ── API CLIENT (Cohesion/SRP, Loose coupling, Defensibility) ──────────────
 * Every fetch() call in the whole app funnels through here. This means:
 *   - one place to add a timeout, one place to add bounded retries
 *   - one place that decides what an "error" response looks like
 *   - callers depend on a small method surface, not on URL strings —
 *     the backend routes can change shape without touching UI code
 *   - nothing here ever logs a full response body (avoids leaking any
 *     sensitive fields the backend might one day include) */
export class ApiClient {
  #baseUrl;
  #timeoutMs;
  #uploadTimeoutMs;
  #maxRetries;

  constructor({ baseUrl, timeoutMs = 15000, uploadTimeoutMs = timeoutMs, maxRetries = 2 }) {
    this.#baseUrl = baseUrl;
    this.#timeoutMs = timeoutMs;
    this.#uploadTimeoutMs = uploadTimeoutMs;
    this.#maxRetries = Math.max(0, maxRetries);
  }

  async #request(path, { method = 'GET', json = null, form = null, headers = null, retryable = method === 'GET', credentials = undefined } = {}) {
    const url = `${this.#baseUrl}${path}`;
    const totalAttempts = retryable ? this.#maxRetries + 1 : 1;
    let lastError;

    for (let attempt = 0; attempt < totalAttempts; attempt++) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), this.#timeoutMs);
      // Set only when this attempt comes back 429 — the one failure mode
      // where retrying *at all* is only safe with a real pause first (see
      // below). Every other retryable failure keeps the old immediate-
      // retry behavior.
      let rateLimitedDelayMs = null;
      try {
        const baseHeaders = json ? { 'Content-Type': 'application/json' } : {};
        const mergedHeaders = { ...baseHeaders, ...(headers || {}) };
        const res = await fetch(url, {
          method,
          headers: Object.keys(mergedHeaders).length ? mergedHeaders : undefined,
          body: json ? JSON.stringify(json) : (form ?? undefined),
          signal: controller.signal,
          // Left undefined (fetch's own 'same-origin' default) for every
          // existing call below — this app's API lives on a different
          // subdomain (APP_DOMAIN vs API_DOMAIN, see deploy/Caddyfile),
          // so 'same-origin' already means "never send cookies here",
          // i.e. no behavior change for any call site that doesn't pass
          // this explicitly. Only signinSession()/signinLogout() below
          // pass 'include' — they're the two calls that need
          // routes/signin_routes.py's httpOnly _SESSION_COOKIE to ride
          // along, since unlike every other route here they authenticate
          // off a cookie instead of a caller-supplied bearer token.
          credentials,
        });

        // Bulk operations (e.g. a large Drive import's progress poll —
        // see providers/drive-provider.js's importRootFolder) can trip
        // either Google's own per-minute Drive API quota or this app's
        // self-protective backend/middleware/rate_limit.py. Either way,
        // an instant retry is exactly the wrong move — it just adds to
        // the pile-up that produced the 429 in the first place, which is
        // how a single rate-limit response turns into a tight, flickering
        // retry storm. Honor the server's Retry-After if it sent one
        // (rate_limit.py always does); otherwise back off a little more
        // each attempt. Capped at 8s so one #request call can't leave a
        // caller hanging for minutes — a caller polling in its own loop
        // (like importRootFolder) is expected to make its own longer-term
        // call on whether to keep trying at all.
        if (res.status === 429) {
          const headerSeconds = Number(res.headers.get('Retry-After'));
          rateLimitedDelayMs = Math.min(
            8000,
            Number.isFinite(headerSeconds) && headerSeconds > 0 ? headerSeconds * 1000 : 1000 * 2 ** attempt
          );
        }

        let data;
        try {
          data = await res.json();
        } catch {
          throw new ApiError('Server returned an unreadable response', { status: res.status, endpoint: path });
        }
        // Most routes return {"error": "..."}; a few (e.g. admin login's
        // lockout, raised as a plain FastAPI HTTPException rather than the
        // app's own error type) fall back to FastAPI's default {"detail": "..."}
        // shape instead — check both so that message isn't lost.
        const message = data?.error || data?.detail;
        if (!res.ok) {
          // A guest token's TTL (backend/config.py's
          // guest_session_token_ttl_minutes) expiring mid-session is the
          // only realistic way a guest sees a 401 at all — a guest never
          // signs in wrong and never gets admin-locked-out, and every
          // locked write already fails earlier with its own clear 403
          // (providers/guest-lock-provider.js). Left alone, this would
          // otherwise surface the backend's real-tenant-flavored message
          // ("sign-in required — visit GET /auth/signin/login", "token
          // expired", etc.) verbatim in whichever grid/panel triggered it
          // — confusing given a guest never saw a sign-in screen to begin
          // with. Rewritten once here, the single choke point every call
          // in this file already goes through, so every existing call
          // site's `err.message`-displaying code (search.js, albums.js,
          // documents.js, ...) picks it up without needing its own guest-
          // specific branch.
          const guestExpiredMessage = res.status === 401 && _isGuestBearerToken(mergedHeaders)
            ? 'Your demo session has ended — refresh the page to start a new one.'
            : null;
          throw new ApiError(guestExpiredMessage || message || `Request failed (${res.status})`, { status: res.status, endpoint: path, code: data?.error_code || null });
        }
        if (data?.error)  throw new ApiError(data.error, { status: res.status, endpoint: path, code: data?.error_code || null });
        return data;

      } catch (err) {
        lastError = err instanceof ApiError
          ? err
          : new ApiError(err.name === 'AbortError' ? 'Request timed out' : 'Network error — is the server running?', { endpoint: path });
      } finally {
        clearTimeout(timer);
      }

      if (rateLimitedDelayMs && attempt < totalAttempts - 1) {
        await new Promise((resolve) => setTimeout(resolve, rateLimitedDelayMs));
      }
    }
    throw lastError;
  }

  // File uploads go through XMLHttpRequest instead of #request/fetch, for
  // two things fetch can't give us here:
  //   1. Real upload progress — xhr.upload.onprogress fires as bytes
  //      actually leave the browser, which is what a "your file is still
  //      uploading" indicator needs. fetch() has no equivalent for a
  //      FormData body.
  //   2. A timeout sized for uploads, not quick JSON calls — #timeoutMs
  //      above (15s by default) exists to fail fast on a hung search
  //      request, and would otherwise abort a large, perfectly-healthy
  //      upload well before it finishes. #uploadTimeoutMs is deliberately
  //      much longer (see AppConfig.uploadTimeoutMs's comment) so the
  //      thing that actually ends an upload is the admin session expiring
  //      or the transfer genuinely stalling — not an arbitrary clock.
  // Same response contract as #request (ApiError on any failure, parsed
  // JSON body on success) so callers don't need to know which transport
  // handled a given call. Never retried, same as every other non-GET call
  // here — a retried upload could double-submit a large batch.
  #uploadForm(path, { form, headers = null, onProgress = null, timeoutMs = this.#uploadTimeoutMs } = {}) {
    const url = `${this.#baseUrl}${path}`;
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', url, true);
      xhr.timeout = timeoutMs;
      for (const [key, value] of Object.entries(headers || {})) {
        xhr.setRequestHeader(key, value);
      }
      if (onProgress) {
        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable) onProgress(event.loaded / event.total);
        };
      }
      xhr.onload = () => {
        let data;
        try {
          data = JSON.parse(xhr.responseText);
        } catch {
          reject(new ApiError('Server returned an unreadable response', { status: xhr.status, endpoint: path }));
          return;
        }
        const message = data?.error || data?.detail;
        const ok = xhr.status >= 200 && xhr.status < 300;
        if (!ok)          { reject(new ApiError(message || `Request failed (${xhr.status})`, { status: xhr.status, endpoint: path })); return; }
        if (data?.error)  { reject(new ApiError(data.error, { status: xhr.status, endpoint: path })); return; }
        resolve(data);
      };
      xhr.onerror   = () => reject(new ApiError('Network error — is the server running?', { endpoint: path }));
      xhr.ontimeout = () => reject(new ApiError('Upload timed out', { endpoint: path }));
      xhr.onabort   = () => reject(new ApiError('Upload cancelled', { endpoint: path }));
      xhr.send(form);
    });
  }

  // `token`, if given, is a tenant sign-in session token (see
  // providers/tenancy-provider.js) — sent as `Authorization: Bearer` so the
  // backend can scope the request to that tenant's own dataset instead of
  // falling back to whatever's globally "active" on the server process
  // (see backend/controllers/request_helpers.py's module docstring).
  // Omitted (or null, e.g. a signed-out visitor) keeps every call below
  // working exactly as before tenant sign-in existed.
  #authHeaders(token) { return token ? { Authorization: `Bearer ${token}` } : null; }

  getStatus(token = null)            { return this.#request('/status', { headers: this.#authHeaders(token) }); }
  getFolders(token = null)           { return this.#request('/folders', { headers: this.#authHeaders(token) }); }
  // GET, not POST — filepath rides in the path segment as a URL-safe
  // base64 token (see encodeMediaRef above), not a JSON body. Plain GETs
  // now, so these also pick up #request's default retry-on-GET behavior
  // for free (POST was never retried, to avoid double-submitting a
  // mutation — these were never a mutation, just modeled as one).
  getThumb(filepath, token = null)   { return this.#request(`/thumb/${encodeMediaRef(filepath)}`, { headers: this.#authHeaders(token) }); }
  getFull(filepath, token = null)    { return this.#request(`/full/${encodeMediaRef(filepath)}`, { headers: this.#authHeaders(token) }); }
  // The untouched file (or a high-quality copy of it) — fetched only once a photo is zoomed in.
  getOriginal(filepath, token = null) { return this.#request(`/original/${encodeMediaRef(filepath)}`, { headers: this.#authHeaders(token) }); }
  searchText(query, n, threshold, token = null) {
    return this.#request('/search/text', { method: 'POST', json: { query, n, threshold }, headers: this.#authHeaders(token) });
  }
  searchDoc(query, n, threshold, token = null) {
    return this.#request('/search/doc', { method: 'POST', json: { query, n, threshold }, headers: this.#authHeaders(token) });
  }
  // Metadata only (mime type, viewable_inline, and — for non-inline types
  // like DOCX — a text preview). Does NOT return the file's bytes; use
  // getDocRawUrl() below to actually display or download it.
  // `filename`: only matters for a Drive-backed document (filepath is
  // `drive://<file_id>`, with no extension in it to go on) — the backend
  // uses this purely to pick a MIME type, same allow-list a local file's
  // own suffix would resolve to. Pass whatever filename the caller
  // already has (e.g. a DocHit's own `.filename`); harmless to omit for a
  // local-path document, which resolves its type from the real path
  // instead.
  viewDoc(filepath, filename = '', token = null) {
    return this.#request('/doc/view', { method: 'POST', json: { filepath, filename }, headers: this.#authHeaders(token) });
  }
  // A plain URL, not a fetch — point an <iframe src> or <a href> straight
  // at this so the browser streams the file (with Range-request support,
  // whether the source is local disk or Google Drive — see GET /doc/raw)
  // instead of us round-tripping it through a base64 JSON blob.
  // This is the one place outside the constructor that touches #baseUrl
  // directly, since a URL (not a parsed response) is genuinely what the
  // caller needs here. `filename` — same Drive-backed-MIME-type role as
  // viewDoc's above.
  getDocRawUrl(filepath, filename = '', download = false, ticket = '') {
    const params = new URLSearchParams({ filepath });
    if (filename) params.set('filename', filename);
    if (download) params.set('download', '1');
    // `ticket` — see getDocRawTicket below: this URL is handed to a raw
    // <a href>/<iframe src>/pdf.js's own fetch, none of which can carry
    // an Authorization header the way every other call here does, so a
    // signed-in caller has to pass its short-lived stand-in this way
    // instead. Omitted entirely for an unauthenticated deployment (no
    // sign-in configured), where /doc/raw never asked for one.
    if (ticket) params.set('ticket', ticket);
    return `${this.#baseUrl}/doc/raw?${params.toString()}`;
  }
  // Real fetch() (Authorization header goes through fine) that trades the
  // caller's sign-in bearer token for the short-lived ticket getDocRawUrl
  // above embeds in the URL instead — see
  // backend/routes/media_routes.py's doc_raw_ticket docstring for why
  // GET /doc/raw needs this at all. Callers with no token (not signed in,
  // or sign-in not configured on this deployment) should skip this
  // entirely and call getDocRawUrl with no ticket.
  getDocRawTicket(token = null) {
    return this.#request('/doc/raw-ticket', { method: 'POST', headers: this.#authHeaders(token) });
  }
  getDocFolders(token = null)        { return this.#request('/documents', { headers: this.#authHeaders(token) }); }
  getDocFolderFiles(folderName, datasetId, token = null) {
    const params = new URLSearchParams({ folder_name: folderName });
    if (datasetId) params.set('dataset_id', datasetId);
    return this.#request(`/documents/list?${params.toString()}`, { headers: this.#authHeaders(token) });
  }
  // Omitting folder_name gets every indexed file across every active
  // dataset, flattened into one list — no per-folder grouping.
  getAllDocuments(token = null)      { return this.#request('/documents/list', { headers: this.#authHeaders(token) }); }
  searchImage(file, n, threshold, token = null) {
    const form = new FormData();
    form.append('file', file);
    form.append('n', n);
    form.append('threshold', threshold);
    return this.#request('/search/image', { method: 'POST', form, headers: this.#authHeaders(token) });
  }
  getAlbums(token = null)            { return this.#request('/albums', { headers: this.#authHeaders(token) }); }
  getAlbumPhotos(folderName, datasetId, token = null) {
    const params = new URLSearchParams({ folder_name: folderName });
    if (datasetId) params.set('dataset_id', datasetId);
    return this.#request(`/albums/photos?${params.toString()}`, { headers: this.#authHeaders(token) });
  }
  listDatasets(token = null)         { return this.#request('/datasets', { headers: this.#authHeaders(token) }); }
  // Replaces the server's *whole* active set — pass every dataset that
  // should be browsable at once (search/albums/status all fan out
  // across it). A single-id array still works for "activate just this one".
  // `token`, if given, is a tenant sign-in session token (see
  // providers/tenancy-provider.js) — sent as `Authorization: Bearer`, same
  // header every other authenticated route in this app uses. The backend
  // then restricts the requested ids to that tenant's own dataset (see
  // backend/controllers/dataset_controller.py's set_active_dataset) — an
  // unauthenticated call (token omitted) keeps working exactly as before,
  // for the admin/archival flows that never sign in at all.
  setActiveDatasets(datasetIds, token = null) {
    return this.#request('/datasets/active', {
      method: 'POST', json: { dataset_ids: datasetIds },
      headers: token ? { Authorization: `Bearer ${token}` } : null,
    });
  }
  mergeDatasets(sources, target)     { return this.#request('/datasets/merge', { method: 'POST', json: { sources, target } }); }

  // ── admin (providers/admin-provider.js) ──────────────────────────────────
  // Everything below requires the Bearer token from adminLogin() — see
  // backend/routes/admin_routes.py's require_role("admin"). Never retried
  // (retryable defaults to false for POST already): retrying a failed login
  // would burn an extra attempt against the server's lockout counter, and
  // retrying a failed upload could double-submit the same batch.
  adminLogin(username, password) {
    return this.#request('/admin/login', { method: 'POST', json: { username, password } });
  }
  adminUploadImages(datasetId, folderName, files, token, onProgress = null) {
    const form = new FormData();
    form.append('dataset_id', datasetId || '');
    form.append('folder_name', folderName || '');
    for (const file of files) form.append('files', file);
    return this.#uploadForm('/admin/upload/images', {
      form, headers: { Authorization: `Bearer ${token}` }, onProgress,
    });
  }
  // Same shape as adminUploadImages, hitting the doc-index pipeline
  // instead — see backend/controllers/admin_controller.py's
  // upload_documents docstring for why PDFs/DOCX/TXT/MD get a separate
  // endpoint rather than being folded into /admin/upload/images.
  adminUploadDocuments(datasetId, folderName, files, token, onProgress = null) {
    const form = new FormData();
    form.append('dataset_id', datasetId || '');
    form.append('folder_name', folderName || '');
    for (const file of files) form.append('files', file);
    return this.#uploadForm('/admin/upload/documents', {
      form, headers: { Authorization: `Bearer ${token}` }, onProgress,
    });
  }
  // Removes indexed photos that were deleted or moved to Trash directly
  // in Drive — see backend/services/indexing_service.py's sync_with_drive
  // for what "stale" means here. Checks the single-tenant Drive account
  // (the same one adminUploadImages writes to), not a connected
  // multi-tenant account — see routes/admin_routes.py's admin_drive_sync
  // docstring comment for why those are deliberately kept separate.
  adminDriveSync(folderName, token) {
    return this.#request('/admin/drive-sync', {
      method: 'POST', json: { folder_name: folderName || '' }, headers: { Authorization: `Bearer ${token}` },
    });
  }

  // ── per-tenant storage page (providers/storage-provider.js, storage.html) ──
  // Same underlying upload/sync pipeline as adminUploadImages/
  // adminUploadDocuments/adminDriveSync above (admin_controller.py's
  // upload_images/upload_documents/sync_with_drive, reused as-is on the
  // backend) — these hit a separate set of routes, tenant-authenticated
  // and always scoped to the caller's own dataset + own connected Drive
  // rather than the operator's, so there's no dataset_id param to pass
  // here at all (see backend/routes/tenant_storage_routes.py's module
  // docstring for why that's forced server-side, never client-supplied).
  tenantUploadImages(folderName, files, token, onProgress = null) {
    const form = new FormData();
    form.append('folder_name', folderName || '');
    for (const file of files) form.append('files', file);
    return this.#uploadForm('/tenant-storage/upload/images', {
      form, headers: { Authorization: `Bearer ${token}` }, onProgress,
    });
  }
  tenantUploadDocuments(folderName, files, token, onProgress = null) {
    const form = new FormData();
    form.append('folder_name', folderName || '');
    for (const file of files) form.append('files', file);
    return this.#uploadForm('/tenant-storage/upload/documents', {
      form, headers: { Authorization: `Bearer ${token}` }, onProgress,
    });
  }
  tenantDriveSync(folderName, token) {
    return this.#request('/tenant-storage/drive-sync', {
      method: 'POST', json: { folder_name: folderName || '' }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Manual photo<->document reclassify (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
  // step 3) — signed-in-tenant-with-Drive-connected counterpart of the
  // admin-only POST /admin/images|documents/reclassify, same reasoning as
  // the three methods just above (backend/routes/tenant_storage_routes.py).
  // No dataset_id here either — forced server-side to this tenant's own.
  tenantReclassifyPhotoToDocument(fileId, token) {
    return this.#request('/tenant-storage/images/reclassify', {
      method: 'POST', json: { file_id: fileId }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  tenantReclassifyDocumentToPhoto(fileId, token) {
    return this.#request('/tenant-storage/documents/reclassify', {
      method: 'POST', json: { file_id: fileId }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Bulk delete (DRIVE_LABELS_SELECTION_PLAN.md Issue 4 step 2) — one
  // request per type, not per item, unlike the reclassify pair above
  // (see features/selection/selection.js's bulkDelete for why Move
  // stayed a loop but Delete got a real bulk endpoint). Same
  // signed-in-tenant-with-Drive-connected gating and forced-dataset_id
  // reasoning as every other /tenant-storage/* method here. Response:
  // {"dataset_id", "deleted": [file_id, ...], "failed": [{"file_id",
  // "error"}, ...]} — never all-or-nothing, see
  // admin_controller.bulk_delete_photos/bulk_delete_documents.
  tenantBulkDeleteImages(fileIds, token) {
    return this.#request('/tenant-storage/images/delete', {
      method: 'POST', json: { file_ids: fileIds }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Turn photos for display. degrees: 90 | -90 | 180. The file is never
  // changed; resolves to {rotations: {id: 0|90|180|270}}.
  tenantRotateImages(ids, degrees, token) {
    return this.#request('/tenant-storage/images/rotate', {
      method: 'POST', json: { ids, degrees }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  tenantBulkDeleteDocuments(fileIds, token) {
    return this.#request('/tenant-storage/documents/delete', {
      method: 'POST', json: { file_ids: fileIds }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Labels (DRIVE_LABELS_SELECTION_PLAN.md Issue 3) — sign-in only, no
  // Drive-connected requirement, unlike every /tenant-storage/* method
  // above (see backend/routes/tenant_storage_routes.py's own comment on
  // that route group). Still under /tenant-storage since a label is
  // still scoped to the caller's own tenant, forced server-side from
  // the token the same way every other tenant-storage route is — never
  // a client-supplied tenant/dataset id.
  // Resolves to a bare array ([{name, count}, ...]), not {labels: [...]}
  // — see backend/controllers/label_controller.list_labels, whose
  // return value routes/tenant_storage_routes.py's list_labels route
  // sends back as the whole JSON body, unwrapped.
  tenantLabelsList(token) {
    return this.#request('/tenant-storage/labels', { headers: { Authorization: `Bearer ${token}` } });
  }
  // items: the same shape selection.js's applyTag already builds
  // ({id, dataset_id, filename, drive_url, filepath, modality, doc_type,
  // year, folder_name, event, similarity, match}) — creates `name` for
  // this tenant if it doesn't exist yet, upserts every item onto it.
  tenantLabelsApply(name, items, token) {
    return this.#request('/tenant-storage/labels', {
      method: 'POST', json: { name, items }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  tenantLabelsGet(name, token) {
    return this.#request(`/tenant-storage/labels/${encodeURIComponent(name)}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  }
  tenantLabelsDelete(name, token) {
    return this.#request(`/tenant-storage/labels/${encodeURIComponent(name)}`, {
      method: 'DELETE', headers: { Authorization: `Bearer ${token}` },
    });
  }

  // ── descriptions (features/description/description.js) ───────────────────
  // Short per-photo / per-document text that feeds search. Signed-in
  // tenants only (guests get 401/403). Error bodies carry error_code
  // ("daily_limit", "disabled", "not_configured", ...) — see ApiError.code.
  #authed(token, extra = {}) {
    return { ...extra, headers: { Authorization: `Bearer ${token}` } };
  }
  descriptionSettings(token) {
    return this.#request('/descriptions/settings', this.#authed(token));
  }
  descriptionSetEnabled(enabled, token) {
    return this.#request('/descriptions/settings', this.#authed(token, { method: 'PUT', json: { enabled: !!enabled } }));
  }
  descriptionSaveContext(text, token) {
    return this.#request('/descriptions/context', this.#authed(token, { method: 'PUT', json: { text } }));
  }
  descriptionAlbums(token) {
    return this.#request('/descriptions/albums', this.#authed(token));
  }
  // folders = photo albums, docFolders = document folders (either may be empty).
  descriptionStart(folders, token, docFolders = []) {
    return this.#request('/descriptions/start', this.#authed(token, { method: 'POST', json: { folders, doc_folders: docFolders } }));
  }
  descriptionPause(token) {
    return this.#request('/descriptions/pause', this.#authed(token, { method: 'POST', json: {} }));
  }
  descriptionProgress(token) {
    return this.#request('/descriptions/progress', this.#authed(token));
  }
  // kind: 'image' (id = photo id) | 'doc' (id = document file_id). Empty
  // text clears the description.
  descriptionSave(kind, id, text, token) {
    return this.#request('/descriptions/item', this.#authed(token, { method: 'PUT', json: { kind, id, text } }));
  }
  // kind: 'image' (default) | 'doc' — the AI writes the description now.
  descriptionDescribe(id, token, kind = 'image') {
    return this.#request('/descriptions/item/describe', this.#authed(token, { method: 'POST', json: { id, kind } }));
  }

  // ── multi-tenant Google Drive (providers/drive-provider.js) ──────────────
  // GET /login isn't fetched — it's a real browser redirect to Google's
  // consent screen, so drive-provider.js just needs the URL to point a
  // popup at. Same reasoning as getDocRawUrl() above. Two-step handshake,
  // not one URL: GET /login is a real top-level navigation (a popup, not
  // a fetch()), so it can't carry an Authorization header the way every
  // other tenant-scoped call here does, and the raw session token has no
  // business sitting in a URL/server log/Referer header either.
  // driveLoginTicket() is a real fetch() (the header goes through fine)
  // that trades the session for a short-lived, single-purpose ticket —
  // and also returns the email that session is signed in as (see
  // backend/routes/drive_auth_routes.py's login_ticket docstring: not a
  // credential, just the account Google should default the popup to,
  // instead of asking a signed-in tenant to pick or re-enter it as if
  // this were the first time). getDriveLoginUrl(ticket, loginHint) is the
  // URL to point the popup at, carrying the ticket — never the real
  // session token. See backend/routes/drive_auth_routes.py's
  // login()/login_ticket() for the other end of this handoff.
  driveLoginTicket(token) {
    return this.#request('/auth/google/login-ticket', { method: 'POST', headers: { Authorization: `Bearer ${token}` } });
  }
  getDriveLoginUrl(ticket, loginHint = '') {
    const params = new URLSearchParams({ ticket });
    if (loginHint) params.set('login_hint', loginHint);
    return `${this.#baseUrl}/auth/google/login?${params.toString()}`;
  }
  driveStatus(token) {
    return this.#request('/auth/google/status', { headers: { Authorization: `Bearer ${token}` } });
  }
  driveDisconnect(token) {
    return this.#request('/auth/google/disconnect', { method: 'DELETE', headers: { Authorization: `Bearer ${token}` } });
  }
  // A short-lived Google access token + Picker's developer_key — see
  // backend/routes/drive_auth_routes.py's picker_token() docstring for
  // why this is a *different* token from the session token passed in.
  drivePickerToken(token) {
    return this.#request('/auth/google/picker-token', { headers: { Authorization: `Bearer ${token}` } });
  }
  // files: [{file_id, name, mime_type, url}, ...] straight from Google
  // Picker's own callback shape — see features/drive-import/drive-import.js.
  // No dataset_id param: the backend derives it from the token itself
  // (see backend/controllers/drive_import_controller.py).
  driveImportFiles(folderName, files, token) {
    return this.#request('/drive/import', {
      method: 'POST', json: { folder_name: folderName, files }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Documents counterpart to driveImportFiles above — see
  // features/drive-import/drive-import.js's pickDriveDocuments and
  // backend/controllers/drive_import_controller.import_drive_documents
  // (V3_GOOGLE_SURFACES_PLAN.md Step 8). Same shape, same no-dataset_id
  // reasoning.
  driveImportDocuments(folderName, files, token) {
    return this.#request('/drive/import-documents', {
      method: 'POST', json: { folder_name: folderName, files }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // The separate "index what I already have" action for a whole picked
  // root folder — one album per immediate subfolder (see
  // backend/controllers/drive_import_controller.list_importable_tree),
  // started as a background job. Returns the same {total, processed,
  // imported, ...} shape POST /drive/import-folder does, plus
  // folders_total/folders_done/current_folder for a multi-album progress
  // readout — see GET /drive/import-progress below, which this same job
  // shows up in.
  driveImportRootFolder(folderId, folderName, token) {
    return this.#request('/drive/import-root', {
      method: 'POST', json: { folder_id: folderId, folder_name: folderName },
      headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Polled the same way a POST /drive/import-folder job is — see
  // features/profile/profile.js's onStartDriveFilesClick/onImportRootClick.
  driveImportProgress(token) {
    return this.#request('/drive/import-progress', { headers: { Authorization: `Bearer ${token}` } });
  }

  // ── sign-in / tenancy (providers/tenancy-provider.js) ─────────────────────
  // A per-person Google identity, separate from both admin auth above and
  // multi-tenant Drive above it — see
  // backend/V2_MULTI_TENANCY_PLAN.md and backend/controllers/signin_controller.py.
  // GET /login isn't fetched — same reasoning as getDriveLoginUrl(): it's a
  // real browser redirect to Google's consent screen, so
  // tenancy-provider.js just needs the URL to point a popup at.
  getSignInLoginUrl()                { return `${this.#baseUrl}/auth/signin/login`; }
  // { user: {id, email}, tenant: {id, name, default_dataset_id} } — the
  // caller's own tenant, resolved server-side from the token. Never takes
  // a tenant/user id as a param; there's nothing to name here, only who
  // you already are (see backend/controllers/tenancy_controller.py).
  tenancyMe(token) {
    return this.#request('/tenancy/me', { headers: { Authorization: `Bearer ${token}` } });
  }
  tenancyAddMember(email, role, token) {
    return this.#request('/tenancy/members', {
      method: 'POST', json: { email, role }, headers: { Authorization: `Bearer ${token}` },
    });
  }
  // Persists which Drive folder this tenant's stuff lives in — the one
  // new endpoint the "sign in → connect Drive → pick a folder" onboarding
  // flow needs that didn't exist anywhere else in this file (see
  // providers/tenancy-provider.js's setStorageFolder()). `driveToken` is
  // the Drive session token from providers/drive-provider.js's connect()
  // (NOT the tenancy sign-in token) — the backend needs it to know *which*
  // connected Drive account this folder_id belongs to, since the Drive
  // connect step and the tenancy sign-in step are two separate OAuth
  // handshakes with two separate tokens. Backend TODO: this route doesn't
  // exist yet — see providers/tenancy-provider.js's header comment for the
  // expected contract.
  tenancySetStorageFolder(folderId, driveToken, tenancyToken) {
    return this.#request('/tenancy/storage-folder', {
      method: 'POST',
      json: { folder_id: folderId, drive_session_token: driveToken },
      headers: { Authorization: `Bearer ${tenancyToken}` },
    });
  }
  // The counterpart to tenancyManager's in-memory-only token: a fresh
  // page load has no token yet, but the browser may still be holding
  // routes/signin_routes.py's httpOnly session cookie from an earlier
  // sign-in. credentials: 'include' is what actually sends that cookie
  // cross-subdomain (APP_DOMAIN -> API_DOMAIN) — 'same-origin' (every
  // other call in this file) never would. Rejects with an ApiError
  // (401 "not signed in") when there's no cookie or it's expired; that's
  // an ordinary signed-out state for callers to swallow, not a real error.
  signinSession() {
    return this.#request('/auth/signin/session', { credentials: 'include' });
  }
  // Clears that cookie server-side. No token param — there's nothing to
  // send, the cookie itself is the only thing identifying the session,
  // and it's httpOnly so this is the only way to remove it at all.
  signinLogout() {
    return this.#request('/auth/signin/logout', { method: 'POST', credentials: 'include' });
  }

  // ── guest / demo mode (providers/tenancy-provider.js's connectAsGuest) ──
  // See GUEST_DEMO_MODE_PLAN.md §3.2/§4.1. No params, no popup, no
  // credentials: 'include' — this is a same-tab POST that hands back a
  // short-lived, role="guest" bearer token straight away, nothing riding
  // on a cookie the way signinSession()/signinLogout() above do. Rejects
  // with an ApiError (503, "guest/demo mode isn't enabled on this
  // server") when backend/config.py's guest_mode_configured is False —
  // home.js's onGuestClick surfaces that as a toast the same way any
  // other startup failure would.
  guestSession() {
    return this.#request('/auth/guest/session', { method: 'POST' });
  }
}

export const api = new ApiClient({
  baseUrl: AppConfig.apiBase,
  timeoutMs: AppConfig.requestTimeoutMs,
  uploadTimeoutMs: AppConfig.uploadTimeoutMs,
  maxRetries: AppConfig.maxRetries,
});