'use strict';

/* ============================================================================
 * storage-provider.js — upload + Drive-sync for the *signed-in tenant's
 * own* dataset. Mirrors admin-provider.js's AdminManager one-for-one in
 * shape, but there's no token of its own to hold here: every call
 * authenticates as whichever tenant tenancyManager currently has signed
 * in (see #requireToken below), same as drive-provider.js and unlike
 * AdminManager's separate, self-held admin bearer token.
 *
 * The UI lives in storage.js (storage.html) — a dedicated page, same
 * reasoning as admin.html and login.html each being their own page
 * rather than a modal (see either file's header comment): this needs
 * its own upload-progress state and isn't something to cram into
 * index.html's header.
 * ========================================================================== */
import { api, ValidationError } from '../lib/api-client.js';
import { tenancyManager } from './tenancy-provider.js';

// Matches admin.html's own file input accept list — anything else the
// browser lets through a drag-drop or a loose accept match falls into
// `unsupported` below rather than silently being dropped.
const _DOC_EXTENSIONS = new Set(['pdf', 'docx', 'txt', 'md']);

export function splitFilesByType(fileList) {
  const images = [];
  const docs = [];
  const unsupported = [];
  for (const file of fileList) {
    const ext = (file.name.split('.').pop() || '').toLowerCase();
    if (_DOC_EXTENSIONS.has(ext)) docs.push(file);
    else if (file.type.startsWith('image/')) images.push(file);
    else unsupported.push(file);
  }
  return { images, docs, unsupported };
}

export class StorageManager {
  #api;

  constructor(apiClient) { this.#api = apiClient; }

  #requireToken() {
    if (!tenancyManager.isSignedIn) throw new ValidationError('Sign in first');
    return tenancyManager.token;
  }

  /** Splits `fileList` into images vs documents (by extension/MIME —
   * see splitFilesByType above) and uploads each group to its own
   * pipeline in turn, since the backend keeps them as two separate
   * endpoints (backend/routes/tenant_storage_routes.py — same split
   * admin.html's routes already use). `onProgress`, if given, is called
   * with a single 0..1 fraction spanning *both* uploads together, so the
   * caller's progress bar reads as one continuous operation rather than
   * visibly resetting partway through. Returns {images, docs, unsupported}
   * — `images`/`docs` are each either the backend's index-stats object
   * for that group, or null if that group was empty. Throws
   * ValidationError up front if nothing uploadable was selected at all. */
  /** UI_UX_MOTION_REDESIGN_PLAN.md §4b: takes two independent progress
   * callbacks instead of one combined fraction + internal span-weighting
   * — each type's own upload is a real, separate HTTP request already
   * (see below), so there's no reason to merge their progress into one
   * number before profile.js gets to see it; two honest bars need two
   * honest callbacks. Either callback is simply never invoked if that
   * type isn't part of this particular upload. */
  async uploadFiles(folderName, fileList, { onImageProgress = null, onDocProgress = null } = {}) {
    const token = this.#requireToken();
    const { images, docs, unsupported } = splitFilesByType(Array.from(fileList || []));
    if (!images.length && !docs.length) {
      throw new ValidationError('Select at least one supported photo or document to upload');
    }

    const result = { images: null, docs: null, unsupported: unsupported.length };
    if (images.length) {
      result.images = await this.#api.tenantUploadImages(folderName, images, token, onImageProgress);
    }
    if (docs.length) {
      result.docs = await this.#api.tenantUploadDocuments(folderName, docs, token, onDocProgress);
    }
    return result;
  }

  async syncWithDrive(folderName) {
    const token = this.#requireToken();
    return this.#api.tenantDriveSync(folderName, token);
  }
}

export const storageManager = new StorageManager(api);
