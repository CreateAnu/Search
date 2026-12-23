'use strict';

/* ============================================================================
 * drive-provider.js — multi-tenant Google Drive connection *state*.
 *
 * As of V2_MULTI_TENANCY_PLAN.md Step 5, there is no Drive-specific
 * session token anymore: /auth/google/status, /picker-token, /disconnect,
 * and the import routes all authenticate with the same tenancy sign-in
 * bearer token used everywhere else (dependencies.get_tenant_context) —
 * see backend/routes/drive_auth_routes.py's module docstring and
 * backend/dependencies.py's require_tenant_user. This provider holds a
 * copy of that token (in memory only, same posture as tenancy-provider.js
 * — closing or reloading the tab always means reconnecting) purely so its
 * own methods don't all need it passed in separately every time.
 *
 * The handshake: connect(tenantToken) first makes a real fetch() (POST
 * /auth/google/login-ticket, Authorization header attached) to trade that
 * token for a short-lived, single-purpose ticket, then opens GET
 * /auth/google/login?ticket=... in a popup rather than navigating the
 * whole app there and back — see lib/api-client.js's driveLoginTicket/
 * getDriveLoginUrl for why the *real* session token never appears in a
 * URL. The backend redirects that popup to drive-callback.html
 * (a separate, tiny page — see that file) with the *outcome* (connected +
 * email, or an error — never a token, there isn't one to hand back) in
 * the URL fragment; that page's only job is to postMessage the fragment
 * straight back to window.opener (this page, still running) and close
 * itself.
 *
 * The UI flow (a section of the signed-in admin view) lives in
 * admin-page.js, which reads this provider's singleton, driveManager —
 * both the connect/disconnect flow above and pickAndImportFiles() below,
 * which layers Google's Picker widget (features/drive-import/drive-import.js)
 * on top of an already-connected account to import existing Drive photos
 * without a browser file upload round trip.
 * ========================================================================== */
import { api, ValidationError } from '../lib/api-client.js';

/** Thrown by DriveManager.connect() when the Drive consent step simply
 * didn't complete in a way that usually means "this Google account isn't an
 * approved tester" while the OAuth app is in Testing mode: Google shows its
 * own "Access blocked" page in the popup (unreadable from here — it's on
 * accounts.google.com), the user closes it, and the only signal we get is the
 * popup closing without a result — or the callback reporting a denial.
 * `reason` is 'closed' or 'denied'. home.js turns this into the "Request
 * access" dialog instead of a red error line. */
export class DriveConnectIncompleteError extends ValidationError {
  constructor(reason, message) {
    super(message);
    this.name = 'DriveConnectIncompleteError';
    this.reason = reason;
  }
}

// Same wording the backend uses when Google returns no code (consent
// denied/cancelled), plus an explicit access_denied in case it's ever
// passed through as-is.
const _DENIED_PATTERN = /access[_ ]denied|missing 'code'|\bdenied\b/i;
import { pickDriveDocuments, pickDriveFiles, pickDriveFolder, pickDriveMixed } from '../features/drive-import/drive-import.js';
import { createProgressTracker } from '../lib/upload-progress.js';
import { AppConfig } from '../config/app-config.js';

// Same real doc extensions/mime types pickDriveMixed's Picker view is
// restricted to (see that function's doc comment for why native Google
// Docs/Sheets/Slides aren't in this set) — kept as its own mime-type set
// here, not derived from pickDriveMixed's, so this file doesn't need to
// reach into that module's internals just to classify a result it
// already returned.
const _DOC_MIME_TYPES = new Set([
  'application/pdf',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document', // .docx
  'text/plain',                                                              // .txt
  'text/markdown',                                                           // .md
]);

// Drive-pick counterpart to storage-provider.js's splitFilesByType — same
// three-way split (images / docs / unsupported), classified by mime_type
// (what Picker's own callback data actually gives us) instead of a local
// File object's name+type. Used by pickAndImportMixed below.
function splitDrivePicksByType(files) {
  const images = [];
  const docs = [];
  const unsupported = [];
  for (const f of files) {
    if ((f.mime_type || '').startsWith('image/')) images.push(f);
    else if (_DOC_MIME_TYPES.has(f.mime_type)) docs.push(f);
    else unsupported.push(f);
  }
  return { images, docs, unsupported };
}

// Plain Drive API v3 call to create a folder — deliberately not routed
// through the backend (unlike every other Drive operation in this file):
// this only ever needs the same short-lived access_token the Picker
// already uses, so a dedicated backend endpoint would just be a pass-
// through. Returns {id, name}.
async function createDriveFolder(accessToken, name) {
  const res = await fetch('https://www.googleapis.com/drive/v3/files?fields=id,name', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${accessToken}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ name, mimeType: 'application/vnd.google-apps.folder' }),
  });
  if (!res.ok) throw new ValidationError('Could not create the folder in Google Drive — try again');
  return res.json();
}

const _CALLBACK_ORIGIN = window.location.origin;
const _POPUP_FEATURES = 'width=480,height=640,menubar=no,toolbar=no,status=no';

// importRootFolder()'s progress poll below is exactly the kind of loop
// that can turn one 429 (this app's own backend/middleware/rate_limit.py,
// or Google's Drive API quota surfacing through a long-running server-side
// import) into a flickering retry storm if it just keeps hammering the
// endpoint every tick regardless of outcome. A batch large enough to
// plausibly hit either quota gets a heads-up before the import even
// starts; a poll that starts failing gets a shrinking number of chances,
// each waited-out longer than the last, before this gives up on
// *checking in* (not on the import itself, which keeps running
// server-side either way) and hands the caller one clear, final status
// instead of an endless stream of errors.
const _LARGE_BATCH_WARNING_THRESHOLD = 100;
const _MAX_CONSECUTIVE_POLL_FAILURES = 3;
const _POLL_INTERVAL_MS = 1500;

export class DriveManager {
  #api;
  #tenantToken = null;
  #email = null;

  constructor(apiClient) { this.#api = apiClient; }

  get isConnected() { return !!this.#tenantToken; }
  get email()        { return this.#email; }
  // Kept as `.token` for existing call sites (e.g. login.js's
  // setStorageFolder call) — it's the caller's tenancy sign-in token,
  // not a Drive-specific one; see this class's docstring.
  get token()        { return this.#tenantToken; }

  /** Opens the OAuth consent flow in a popup and resolves once
   * drive-callback.html hands the outcome back via postMessage — rejects
   * if the popup is blocked, the user closes it early, or Google/the
   * backend returns an error. `tenantToken` is the caller's own sign-in
   * session token (tenancyManager.token) — required both to mint the
   * short-lived popup ticket below (see api-client.js's
   * driveLoginTicket/getDriveLoginUrl) and afterwards, as the credential
   * every subsequent Drive-scoped call in this class uses. */
  async connect(tenantToken) {
    if (!tenantToken) throw new ValidationError('Sign in first');
    // A real fetch() (Authorization header goes through fine here),
    // unlike the popup navigation right below — see api-client.js's
    // driveLoginTicket docstring for why this step exists at all.
    // `email` — the account this same sign-in session already
    // established; passed to getDriveLoginUrl as login_hint so Google's
    // popup defaults to it instead of asking again — see that method's
    // docstring for why this doesn't skip the actual consent screen.
    const { ticket, email } = await this.#api.driveLoginTicket(tenantToken);

    return new Promise((resolve, reject) => {
      const popup = window.open(this.#api.getDriveLoginUrl(ticket, email), 'drive-oauth', _POPUP_FEATURES);
      if (!popup) {
        reject(new ValidationError('Your browser blocked the popup — allow popups for this site and try again'));
        return;
      }

      let settled = false;
      const cleanup = () => {
        settled = true;
        window.removeEventListener('message', onMessage);
        clearInterval(watcher);
      };

      const onMessage = async (event) => {
        if (event.origin !== _CALLBACK_ORIGIN) return; // ignore anything not from our own drive-callback.html
        const data = event.data;
        if (!data || data.source !== 'drive-oauth-callback') return;
        cleanup();
        if (data.error || !data.connected) {
          const msg = data.error || 'Drive connection failed';
          reject(_DENIED_PATTERN.test(msg)
            ? new DriveConnectIncompleteError('denied', msg)
            : new ValidationError(msg));
          return;
        }
        try {
          await this.#adopt(tenantToken, data.email);
          resolve(this);
        } catch (err) {
          reject(err);
        }
      };
      window.addEventListener('message', onMessage);

      // The popup closing (by the callback page itself, or by hand,
      // before ever posting a message) is the only sign a blocked popup
      // or an abandoned flow gives us — poll for it since there's no
      // 'close' event to listen for on a cross-origin-then-same-origin
      // popup like this one.
      const watcher = setInterval(() => {
        if (popup.closed && !settled) {
          cleanup();
          reject(new DriveConnectIncompleteError('closed', 'Drive connection window was closed before finishing'));
        }
      }, 500);
    });
  }

  /** Adopts the tenancy token as this connection's credential. Always
   * calls GET /auth/google/status (not just when `knownEmail` is
   * absent) — a fresh OAuth connect() (`knownEmail` set from the
   * callback fragment) still needs this to double-check the connection
   * is actually live server-side, not just to learn the email. */
  async #adopt(tenantToken, knownEmail) {
    this.#tenantToken = tenantToken;
    try {
      const status = await this.#api.driveStatus(tenantToken);
      this.#email = knownEmail || status.email;
    } catch (err) {
      this.#tenantToken = null;
      this.#email = null;
      throw err;
    }
  }

  /** Drive counterpart to tenancyManager.restoreSession() — the fix for
   * Issue 1b in DRIVE_LABELS_SELECTION_PLAN.md: a plain reload used to
   * always start "Drive not connected" even seconds after a real
   * connect(), because nothing on the frontend ever asked GET
   * /auth/google/status on boot — the only place #adopt() ever got
   * called was from connect() itself, after a fresh OAuth popup round
   * trip. The backend has always persisted the connection permanently,
   * server-side, in the drive_connections table (see
   * routes/drive_auth_routes.py) — this was purely missing frontend
   * wiring, not a backend gap. Same best-effort posture as
   * restoreSession(): resolves `true` on success, `false` on any
   * failure (no connection on file for this tenant — a real 404 — or
   * anything else, e.g. a dropped connection) rather than throwing;
   * "not connected yet" is an ordinary outcome here, not an error to
   * surface. Call this right after tenancyManager.restoreSession()
   * resolves true — see home.js and features/profile/profile.js's
   * initFromRedirect(). */
  async restoreConnection(tenantToken) {
    if (!tenantToken) return false;
    try {
      await this.#adopt(tenantToken);
      return true;
    } catch {
      return false;
    }
  }

  async disconnect() {
    if (!this.#tenantToken) return;
    await this.#api.driveDisconnect(this.#tenantToken);
    this.#tenantToken = null;
    this.#email = null;
  }

  /** Clears local Drive connection state without calling the backend —
   * used when the tenancy session itself ends (features/profile/profile.js's
   * sign-out), since a Drive connection is only ever meaningful scoped to
   * the tenant token that authorized it; an explicit disconnect() there
   * would be both unnecessary (the token's already gone) and one extra
   * network call on the way out. */
  reset() {
    this.#tenantToken = null;
    this.#email = null;
  }

  /** Opens Google's file picker for the connected account and imports
   * whatever gets selected — see backend/controllers/drive_import_controller.py
   * for why the caller never gets to choose which dataset it lands in.
   * Returns the backend's {dataset_id, imported, rejected, added, skipped,
   * failed} summary, or null if the picker was cancelled without picking
   * anything.
   *
   * `onUpdate`, if given, gets the same {phase, percent, elapsedMs, etaMs}
   * shape admin-provider.js's uploadMixed reports — but starts straight in
   * the "processing" phase (see lib/upload-progress.js): a Drive import
   * sends file *references* in a small JSON body, not file bytes, so
   * there's no upload transfer to show real progress for — only the
   * server-side embedding that follows it, same blind stretch a local
   * upload has after its own bytes finish sending. */
  async pickAndImportFiles(folderName, onUpdate = null, onFilesPicked = null) {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const { access_token, developer_key, app_id } = await this.#api.drivePickerToken(this.#tenantToken);
    const files = await pickDriveFiles(access_token, developer_key, app_id);
    if (!files.length) return null;
    // Fired once, right after picking and before the import POST fires —
    // the one moment this method knows the batch size but hasn't sent
    // anything yet. Kept separate from `onUpdate` (whose shape is fixed
    // by createProgressTracker below) so a caller can show a fair
    // warning for a large pick without that tracker needing to know
    // about it — see features/profile/profile.js's
    // onChooseDriveFilesClick/onStartDriveFilesClick (which currently
    // call pickFilesMixed/commitPickedMixed below, not this images-only
    // variant, but follow the same split).
    onFilesPicked?.(files.length);
    const tracker = onUpdate ? createProgressTracker({
      imageCount: files.length,
      embedSecondsPerImage: AppConfig.embedSecondsPerImage,
      onUpdate,
    }) : null;
    tracker?.beginProcessing();
    try {
      const result = await this.#api.driveImportFiles(folderName, files, this.#tenantToken);
      tracker?.finish();
      return result;
    } catch (err) {
      tracker?.fail();
      throw err;
    }
  }

  /** Documents counterpart to pickAndImportFiles above — see
   * features/drive-import/drive-import.js's pickDriveDocuments
   * (V3_GOOGLE_SURFACES_PLAN.md Step 8). Same picker-token reuse, same
   * cancelled-picker-returns-null contract, same processing-phase-only
   * progress tracking (see pickAndImportFiles's doc comment). */
  async pickAndImportDocuments(folderName, onUpdate = null) {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const { access_token, developer_key, app_id } = await this.#api.drivePickerToken(this.#tenantToken);
    const files = await pickDriveDocuments(access_token, developer_key, app_id);
    if (!files.length) return null;
    const tracker = onUpdate ? createProgressTracker({
      docCount: files.length,
      embedSecondsPerDocument: AppConfig.embedSecondsPerDocument,
      onUpdate,
    }) : null;
    tracker?.beginProcessing();
    try {
      const result = await this.#api.driveImportDocuments(folderName, files, this.#tenantToken);
      tracker?.finish();
      return result;
    } catch (err) {
      tracker?.fail();
      throw err;
    }
  }

  /** Combined counterpart to pickAndImportFiles/pickAndImportDocuments
   * above — one Picker session (features/drive-import/drive-import.js's
   * pickDriveMixed) offering both images and documents together, split
   * by mime_type (splitDrivePicksByType above, mirroring storage-
   * provider.js's splitFilesByType for local uploads) and imported
   * through each type's own endpoint in turn — same two-endpoint split
   * the backend keeps for every other upload/import path in this app.
   * This is what pickFilesMixed/commitPickedMixed below split into two
   * steps for features/profile/profile.js's onChooseDriveFilesClick/
   * onStartDriveFilesClick; pickAndImportFiles/pickAndImportDocuments
   * above still exist for any caller that specifically wants one type
   * only, and this one-shot version still exists for any caller that
   * wants pick+import in a single call.
   *
   * Returns the same {images, docs, unsupported} shape
   * storageManager.uploadFiles does — images/docs are each either the
   * backend's stats object for that group or null if that group was
   * empty — or null if the picker was cancelled without picking
   * anything. */
  async pickAndImportMixed(folderName, onUpdate = null, onFilesPicked = null) {
    const picked = await this.pickFilesMixed();
    if (!picked) return null;
    onFilesPicked?.(picked.images.length + picked.docs.length);
    return this.commitPickedMixed(folderName, picked, onUpdate);
  }

  /** Decoupled first half of pickAndImportMixed() above — opens the same
   * mixed image/document Picker session and returns the split
   * `{images, docs, unsupported}` file list without importing anything
   * yet, or null if the picker was cancelled. Pairs with
   * commitPickedMixed() below — lets features/profile/profile.js's
   * Insert Files From Drive section show *how many* files got picked and
   * let the person confirm with a separate "Start" before anything
   * actually uploads. */
  async pickFilesMixed() {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const { access_token, developer_key, app_id } = await this.#api.drivePickerToken(this.#tenantToken);
    const picked = await pickDriveMixed(access_token, developer_key, app_id);
    if (!picked.length) return null;
    return splitDrivePicksByType(picked);
  }

  /** The commit half of pickAndImportMixed() — imports a file list
   * already chosen via pickFilesMixed() above, same two-endpoint split
   * (images/docs) every other upload/import path in this app uses.
   * Returns the same `{images, docs, unsupported}` stats shape
   * pickAndImportMixed() does. */
  async commitPickedMixed(folderName, { images, docs, unsupported }, onUpdate = null) {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const tracker = onUpdate ? createProgressTracker({
      imageCount: images.length,
      docCount: docs.length,
      embedSecondsPerImage: AppConfig.embedSecondsPerImage,
      embedSecondsPerDocument: AppConfig.embedSecondsPerDocument,
      onUpdate,
    }) : null;
    tracker?.beginProcessing();
    const result = { images: null, docs: null, unsupported: unsupported.length };
    try {
      if (images.length) result.images = await this.#api.driveImportFiles(folderName, images, this.#tenantToken);
      if (docs.length) result.docs = await this.#api.driveImportDocuments(folderName, docs, this.#tenantToken);
      tracker?.finish();
      return result;
    } catch (err) {
      tracker?.fail();
      throw err;
    }
  }

  /** Storage-folder step of login.js's onboarding flow — opens Google's
   * folder picker for the connected account. Returns {id, name}, or null
   * if the picker was cancelled without picking anything. */
  async pickFolder() {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const { access_token, developer_key, app_id } = await this.#api.drivePickerToken(this.#tenantToken);
    return pickDriveFolder(access_token, developer_key, app_id);
  }

  /** The separate "index what I already have on Drive" action for a
   * whole picked root folder (features/profile/profile.js's Insert Files
   * From Drive section, the "Index a whole folder…" link) — opens the
   * same folder picker pickFolder() does, but for a *root*: every
   * immediate subfolder becomes its own album (see backend/controllers/
   * drive_import_controller.list_importable_tree), imported once, right
   * now, as a background job. Returns null if the picker was cancelled;
   * otherwise `{folder: {id, name}, status}`, where `status` is the
   * *final* ImportJobStatus (backend/services/import_jobs.py's to_dict
   * shape) once the background import this kicks off actually finishes
   * — `onUpdate`, if given, is called with each intermediate status
   * (`{total, processed, imported, folders_total, folders_done,
   * current_folder, done, ...}`) as this polls GET /drive/import-progress
   * roughly every 1.5s until `done` is true, so a caller can show a live
   * "album 2 of 5" readout rather than a blind spinner. */
  async importRootFolder(onUpdate = null) {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const folder = await this.pickFolder();
    if (!folder) return null;
    let status = await this.#api.driveImportRootFolder(folder.id, folder.name, this.#tenantToken);

    // Fair warning up front, not just an apology after the fact: a batch
    // this size is exactly the case that can run long enough to trip a
    // rate limit partway through. `warning` rides on the same status
    // object `onUpdate` already gets called with, so a caller (see
    // features/profile/profile.js's onImportRootClick) can surface it
    // without a separate code path.
    if (status.total > _LARGE_BATCH_WARNING_THRESHOLD) {
      status = { ...status, warning:
        `Importing ${status.total} files — a batch this size can run into Google's rate limits partway through. ` +
        `It'll keep going in the background either way; this tab just checks in on it periodically.` };
    }
    onUpdate?.(status);
    status = await this.#pollImportProgress(status, onUpdate);
    return { folder, status };
  }

  /** Backs importRootFolder above — hands off a background import job
   * (POST /drive/import-root returns the job's freshly-started status;
   * the actual work happens after that response, server-side) and polls
   * GET /drive/import-progress until it's done, with a shrinking-
   * patience backoff on a flaky connection. Resolves with the final
   * status; never throws (a poll that can't recover is reported back via
   * `pollingStopped` on that status instead). */
  async #pollImportProgress(status, onUpdate) {
    let consecutivePollFailures = 0;
    while (!status.done) {
      await new Promise((resolve) => setTimeout(resolve, _POLL_INTERVAL_MS));
      try {
        status = await this.#api.driveImportProgress(this.#tenantToken);
        consecutivePollFailures = 0;
        onUpdate?.(status);
      } catch (err) {
        consecutivePollFailures += 1;
        if (consecutivePollFailures <= _MAX_CONSECUTIVE_POLL_FAILURES) {
          // A handful of grace attempts, each waiting longer than the
          // last (3s, 6s, 12s) instead of the usual 1.5s tick — the
          // #request layer already backed off once for a 429 on this
          // very call (see api-client.js), so a failure surfacing all
          // the way up here means that wasn't enough; slow down further
          // rather than resume hammering it every 1.5s.
          await new Promise((resolve) => setTimeout(resolve, _POLL_INTERVAL_MS * 2 ** consecutivePollFailures));
          continue;
        }
        // Grace attempts exhausted — stop *polling*, not the import
        // itself (it's a server-side background job; this tab losing
        // touch with it doesn't pause it). Hand back one final,
        // clearly-marked status instead of throwing, so the caller can
        // show a single calm popup and move on rather than being stuck
        // re-rendering the same error every 1.5 seconds.
        status = {
          ...status,
          done: true,
          pollingStopped: true,
          rateLimited: err.status === 429,
          error: err.message,
        };
        onUpdate?.(status);
        break;
      }
    }
    return status;
  }

  /** Other half of the storage-folder step: create a brand new folder
   * instead of picking an existing one. Returns {id, name}. */
  async createFolder(name) {
    if (!this.#tenantToken) throw new ValidationError('Connect Google Drive first');
    const { access_token } = await this.#api.drivePickerToken(this.#tenantToken);
    return createDriveFolder(access_token, name);
  }
}

export const driveManager = new DriveManager(api);
