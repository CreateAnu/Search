'use strict';

/* ============================================================================
 * admin-page.js — the whole of admin.html's behavior: sign in, sync away
 * photos deleted from Drive, and upload new ones into an album. This is a
 * real separate page (own <script type="module">, not one of index.html's
 * features/ modules spliced into a modal) — see admin.html for why.
 *
 * There used to be a "Connect Google Drive to import existing photos"
 * section here too, but it could never work: every /auth/google/* route
 * it depended on requires a signed-in *tenant* (dependencies.
 * get_tenant_context — see backend/routes/drive_auth_routes.py), and this
 * page has no tenancy sign-in at all, only the single shared admin
 * username/password (providers/admin-provider.js) — a completely
 * separate auth system. That per-account Drive-connect + import flow
 * already exists and works at storage.html/storage.js (see that page's
 * header comment) — removed the dead duplicate here rather than wiring
 * this page into tenancy sign-in too.
 *
 * There's no dataset field here — the backend targets a single default
 * dataset for uploads, so nothing on this page ever needs to name one.
 *
 * adminManager (providers/admin-provider.js) is the same provider the rest
 * of the app would use if it needed admin state — unchanged by this move
 * from modal to page, since it never assumed a DOM shape to begin with.
 * Files go straight to the backend's Google Drive-backed storage (see
 * backend/services/drive_storage.py) — the operator's own single,
 * globally configured Drive account, not any per-tenant connection;
 * nothing about that is visible here, this file just posts the files and
 * reports back the resulting index stats (added/skipped/failed/rejected).
 * ========================================================================== */
import { el, log, logStep, logError } from './lib/ui-helpers.js';
import { formatDuration } from './lib/upload-progress.js';
import { adminManager } from './providers/admin-provider.js';
import { warnIfLargeBatch, showRateLimitToast } from './lib/toast.js';

/** Drives the upload progress-bar status block (the ad-status-bar block
 * in admin.html) from a lib/upload-progress.js tracker's onUpdate
 * payload. `idPrefix` matches the block's ids exactly (e.g. 'ad-upload' →
 * #ad-upload-progress-fill / -text / -time). */
function renderProgress(idPrefix, { phase, percent, elapsedMs, etaMs, estimated }) {
  const fill = el(`${idPrefix}-progress-fill`);
  const textEl = el(`${idPrefix}-progress-text`);
  const timeEl = el(`${idPrefix}-progress-time`);
  if (!fill) return;

  fill.style.width = `${percent}%`;
  fill.classList.toggle('estimated', !!estimated);

  if (phase === 'uploading') {
    textEl.textContent = `Uploading… ${percent}%`;
    timeEl.textContent = formatDuration(elapsedMs);
  } else if (phase === 'processing') {
    textEl.textContent = `Embedding… ~${percent}%`;
    timeEl.textContent = etaMs != null ? `~${formatDuration(etaMs)} left` : formatDuration(elapsedMs);
  } else if (phase === 'done') {
    textEl.textContent = 'Done';
    timeEl.textContent = formatDuration(elapsedMs);
  }
}

/** Resets a progress block back to its pre-run state — called before each
 * new attempt so a retry never starts visually mid-bar from the last run. */
function resetProgress(idPrefix) {
  const fill = el(`${idPrefix}-progress-fill`);
  if (!fill) return;
  fill.style.width = '0%';
  fill.classList.remove('estimated');
  const timeEl = el(`${idPrefix}-progress-time`);
  if (timeEl) timeEl.textContent = '';
}

function renderAdminView() {
  const loggedIn = adminManager.isLoggedIn;
  el('ad-login-view').style.display = loggedIn ? 'none' : '';
  el('ad-upload-view').style.display = loggedIn ? '' : 'none';
  el('ad-subtitle').textContent = loggedIn ? 'Upload photos into a dataset' : 'Sign in to upload photos';
  if (loggedIn) {
    el('ad-whoami').textContent = adminManager.username;
  }
}

async function onDriveSyncClick() {
  const statusEl = el('ad-sync-status');
  const errEl = el('ad-sync-error');
  const resultEl = el('ad-sync-result');
  errEl.classList.remove('visible');
  resultEl.classList.remove('visible');

  const btn = el('ad-sync-btn');
  btn.disabled = true;
  statusEl.classList.add('visible');
  try {
    // No folder filter — reconciles every Drive-backed photo in the
    // active dataset in one pass, so a batch deleted across several
    // albums in Drive doesn't need a separate sync per album.
    const stats = await adminManager.syncWithDrive('');
    if (stats.checked === 0) {
      resultEl.textContent = 'No Drive-backed photos in this dataset to check.';
    } else if (stats.removed === 0) {
      resultEl.textContent = `Checked ${stats.checked} Drive-backed photo(s) — everything's still there.`;
    } else {
      const names = stats.removed_files.map((f) => f.filename);
      const shown = names.length > 10 ? `${names.slice(0, 10).join(', ')}, +${names.length - 10} more` : names.join(', ');
      resultEl.textContent = `Removed ${stats.removed} of ${stats.checked} photo(s) no longer in Drive: ${shown}.`;
    }
    resultEl.classList.add('visible');
    log(`drive: synced "${stats.dataset_id}" — ${stats.removed}/${stats.checked} removed`, 'ok');
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'drive sync failed');
  } finally {
    btn.disabled = false;
    statusEl.classList.remove('visible');
  }
}

async function adminLogin() {
  const errEl = el('ad-login-error');
  errEl.classList.remove('visible');
  const btn = el('ad-login-btn');
  btn.disabled = true;
  try {
    await adminManager.login(el('ad-username').value, el('ad-password').value);
    el('ad-password').value = ''; // never leave the plaintext sitting in a form field longer than needed
    renderAdminView();
    log(`admin: signed in as "${adminManager.username}"`, 'ok');
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
  } finally {
    btn.disabled = false;
  }
}

function adminLogout() {
  adminManager.logout();
  el('ad-username').value = '';
  renderAdminView();
  log('admin: signed out', '');
}

function onAdminFileChange(input) {
  const { files } = input;
  const label = el('ad-file-label');
  const zone = el('ad-upload-zone');
  if (files.length) {
    label.textContent = files.length === 1 ? files[0].name : `${files.length} files selected`;
    zone.classList.add('has-file');
  } else {
    label.textContent = 'Choose files…';
    zone.classList.remove('has-file');
  }
}

// One upload button, one file input mixing photos and documents — the
// split between the /admin/upload/images and /admin/upload/documents
// pipelines happens underneath, in adminManager.uploadMixed, not here.
async function adminUpload() {
  const statusEl = el('ad-upload-status');
  const resultEl = el('ad-upload-result');
  const errEl = el('ad-upload-error');
  resultEl.classList.remove('visible');
  errEl.classList.remove('visible');

  const files = el('ad-files').files;
  const folderName = el('ad-folder-name').value.trim();
  const btn = el('ad-upload-btn');

  btn.disabled = true;
  resetProgress('ad-upload');
  statusEl.classList.add('visible');
  const fileCount = files.length;
  const totalBytes = Array.from(files).reduce((sum, f) => sum + f.size, 0);
  logStep(`upload: sending ${fileCount} file(s) (${(totalBytes / 1e6).toFixed(1)} MB)…`);
  warnIfLargeBatch(fileCount);
  try {
    // onUpdate fires repeatedly through two phases (see
    // lib/upload-progress.js): real byte percentage while files are still
    // sending, then an estimated percentage — visually distinct, striped
    // fill — once every byte has left the browser and the server is
    // embedding/extracting with no progress signal of its own. Logged at
    // the phase boundary rather than every tick, so the on-screen log
    // stays a readable trail instead of a 250ms-interval spam.
    let loggedProcessingStart = false;
    const onUpdate = (update) => {
      renderProgress('ad-upload', update);
      if (update.phase === 'processing' && !loggedProcessingStart) {
        loggedProcessingStart = true;
        logStep(`upload: all bytes sent in ${formatDuration(update.elapsedMs)} — server embedding now…`);
      }
    };
    const { images, docs, unsupported, errors } = await adminManager.uploadMixed('', folderName, files, onUpdate);
    const lines = [];
    if (images) {
      lines.push(
        `Photos: uploaded ${images.uploaded} into "${images.dataset_id}" — ${images.added} indexed, ` +
        `${images.skipped} already indexed, ${images.failed} failed to embed, ${images.rejected} rejected (not a real image).`
      );
    }
    if (docs) {
      lines.push(
        `Documents: uploaded ${docs.uploaded} into "${docs.dataset_id}" — ${docs.added} indexed, ` +
        `${docs.skipped} already indexed, ${docs.failed} failed to read, ${docs.rejected} rejected (not a real document).`
      );
    }
    if (unsupported) {
      lines.push(`${unsupported} file(s) skipped — not a supported photo or document type.`);
    }
    if (lines.length) {
      resultEl.textContent = lines.join(' ');
      resultEl.classList.add('visible');
    }
    // A partial failure (e.g. the photo batch succeeded, the document
    // batch's request errored out) still has a real result above worth
    // showing — surface the failed half as a warning alongside it instead
    // of the old all-or-nothing behavior, where one pipeline's error
    // silently discarded the other's success.
    if (errors.length) {
      errEl.textContent = errors.map((e) => `${e.group === 'images' ? 'Photos' : 'Documents'}: ${e.message}`).join(' ');
      errEl.classList.add('visible');
      errors.forEach((e) => logError(new Error(e.message), `upload: ${e.group} batch failed`));
      if (errors.some((e) => e.status === 429)) showRateLimitToast('Part of this upload');
    }
    log(`admin: upload complete — ${lines.join(' ') || '(nothing indexed)'}`, errors.length ? 'inf' : 'ok');
    el('ad-files').value = '';
    onAdminFileChange({ files: [] });
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'upload failed');
    if (err.status === 429) showRateLimitToast('Upload');
  } finally {
    btn.disabled = false;
    statusEl.classList.remove('visible');
  }
}

Object.assign(window, {
  adminLogin, adminLogout, onAdminFileChange, adminUpload, onDriveSyncClick,
});

renderAdminView();
