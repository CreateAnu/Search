'use strict';

/* ============================================================================
 * admin-provider.js — admin auth *state*: the bearer token from POST
 * /admin/login, held in memory only (never localStorage/sessionStorage), so
 * closing or reloading the tab always requires signing in again. That's
 * deliberate, not an oversight — the backend's token has no server-side
 * revocation (see backend/utils/admin_auth.py), so keeping it out of any
 * persistent storage is what makes that acceptable. Talks to the API via an
 * injected client, same Loose-coupling pattern as dataset-provider.js.
 *
 * The sign-in/upload/Drive-connect flow lives in admin-page.js (admin.html),
 * which reads this provider's singleton, adminManager.
 * ========================================================================== */
import { api, ApiError, ValidationError, requireNonEmptyText } from '../lib/api-client.js';
import { splitFilesByType } from '../lib/file-types.js';
import { createProgressTracker } from '../lib/upload-progress.js';
import { AppConfig } from '../config/app-config.js';

export class AdminManager {
  #api;
  #token = null;
  #username = null;

  constructor(apiClient) { this.#api = apiClient; }

  get isLoggedIn() { return !!this.#token; }
  get username()   { return this.#username; }

  async login(username, password) {
    const user = requireNonEmptyText(username, 'username', 100);
    const pass = requireNonEmptyText(password, 'password', 200);
    const { token } = await this.#api.adminLogin(user, pass);
    this.#token = token;
    this.#username = user;
    return this;
  }

  logout() {
    this.#token = null;
    this.#username = null;
  }

  async uploadImages(datasetId, folderName, files) {
    if (!this.#token) throw new ValidationError('Sign in first');
    if (!files || !files.length) throw new ValidationError('Select at least one photo to upload');
    return this.#api.adminUploadImages(datasetId, folderName, files, this.#token);
  }

  /** One file input, two backend pipelines: splits whatever was selected
   * into photos and documents (lib/file-types.js) and uploads each group
   * to its own endpoint, combining their byte-level progress into a
   * single tracker (lib/upload-progress.js) so the caller only has to
   * render one progress bar. Runs both requests concurrently rather than
   * one after the other — half a batch of documents shouldn't sit
   * waiting on a slow batch of photos that has nothing to do with it.
   *
   * `onUpdate`, if given, receives {phase, percent, elapsedMs, etaMs} —
   * see lib/upload-progress.js. Returns { images, docs, unsupported,
   * errors }: `images`/`docs` are that endpoint's stats object or null if
   * that group was empty or failed outright; `errors` lists which group(s)
   * failed (empty on full success) so a partial failure — one pipeline
   * choking while the other succeeds — still surfaces useful results
   * instead of losing everything to a single throw. Only throws if
   * *nothing* succeeded (both attempted groups failed, or every selected
   * file was an unsupported type).
   */
  async uploadMixed(datasetId, folderName, fileList, onUpdate = null) {
    if (!this.#token) throw new ValidationError('Sign in first');
    const allFiles = Array.from(fileList || []);
    if (!allFiles.length) throw new ValidationError('Select at least one file to upload');

    const { images, docs, unsupported } = splitFilesByType(allFiles);
    if (!images.length && !docs.length) {
      throw new ValidationError('None of the selected files are a supported photo or document type');
    }

    const imageBytes = images.reduce((sum, f) => sum + f.size, 0);
    const docBytes = docs.reduce((sum, f) => sum + f.size, 0);
    const totalBytes = imageBytes + docBytes || 1; // guard against an all-zero-byte selection

    const tracker = onUpdate ? createProgressTracker({
      imageCount: images.length,
      docCount: docs.length,
      embedSecondsPerImage: AppConfig.embedSecondsPerImage,
      embedSecondsPerDocument: AppConfig.embedSecondsPerDocument,
      onUpdate,
    }) : null;

    let imageLoaded = 0;
    let docLoaded = 0;
    const reportCombined = () => tracker?.onByteProgress((imageLoaded + docLoaded) / totalBytes);

    const tasks = [];
    if (images.length) {
      tasks.push(this.#api.adminUploadImages(datasetId, folderName, images, this.#token, (fraction) => {
        imageLoaded = fraction * imageBytes;
        reportCombined();
      }).then((stats) => ({ group: 'images', stats }), (error) => ({ group: 'images', error })));
    }
    if (docs.length) {
      tasks.push(this.#api.adminUploadDocuments(datasetId, folderName, docs, this.#token, (fraction) => {
        docLoaded = fraction * docBytes;
        reportCombined();
      }).then((stats) => ({ group: 'docs', stats }), (error) => ({ group: 'docs', error })));
    }
    // Neither group ever rejects here (errors are caught into the
    // {group, error} shape above) — Promise.all is safe and simpler than
    // allSettled, and still lets one group's failure leave the other's
    // result intact below.
    const settled = await Promise.all(tasks);

    const result = { images: null, docs: null, unsupported, errors: [] };
    for (const entry of settled) {
      if (entry.error) result.errors.push({ group: entry.group, message: entry.error.message, status: entry.error.status });
      else result[entry.group] = entry.stats;
    }

    if (!result.images && !result.docs) {
      tracker?.fail();
      // Prefer surfacing a 429 if either group hit one — that's the
      // status callers (see admin-page.js/profile.js's catch blocks)
      // check for to show a rate-limit-specific popup instead of a
      // generic error banner.
      const status = result.errors.find((e) => e.status === 429)?.status ?? result.errors[0]?.status ?? null;
      throw new ApiError(result.errors.map((e) => e.message).join(' ') || 'Upload failed', { status });
    }

    tracker?.finish();
    return result;
  }

  async syncWithDrive(folderName) {
    if (!this.#token) throw new ValidationError('Sign in first');
    return this.#api.adminDriveSync(folderName, this.#token);
  }
}

export const adminManager = new AdminManager(api);
