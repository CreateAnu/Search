'use strict';

/* ============================================================================
 * storage.js — the whole of storage.html's behavior: sync photos against
 * Drive, upload new ones, and manage the Drive connection those two
 * actions run against. The signed-in-tenant counterpart to admin-page.js
 * — see storage.html's header comment for why this is a separate page.
 *
 * tenancyManager holds the sign-in this page requires (it never signs
 * anyone in itself — see the "signed out" view below); storageManager
 * (providers/storage-provider.js) and driveManager (providers/
 * drive-provider.js) do the actual work once someone's signed in.
 *
 * Reached via a real page navigation (the profile panel's "Manage
 * storage" link, not an in-app route), so tenancyManager's in-memory
 * token from index.html never survives the trip on its own — same
 * reasoning as home.js's goToApp()/features/profile/profile.js's
 * initFromRedirect(). initFromRedirect() below mirrors that: it picks
 * the token back up from the URL fragment the link now carries.
 * ========================================================================== */
import { el, log, logError } from './lib/ui-helpers.js';
import { tenancyManager } from './providers/tenancy-provider.js';
import { driveManager } from './providers/drive-provider.js';
import { storageManager, splitFilesByType } from './providers/storage-provider.js';

/** Reads #session_token=... left in the URL by profile.js's "Manage
 * storage" link, hydrates tenancyManager from it, then strips it from
 * the address bar (a token has no business sitting in a URL a moment
 * longer than it takes to read it once). Falls back to
 * tenancyManager.restoreSession() (the httpOnly-cookie-backed check —
 * see providers/tenancy-provider.js) for a direct/bookmarked load of
 * this page with no fragment at all, same as
 * features/profile/profile.js's initFromRedirect(). */
async function initFromRedirect() {
  const params = new URLSearchParams(window.location.hash.replace(/^#/, ''));
  const token = params.get('session_token');
  if (!token) {
    await tenancyManager.restoreSession();
    return;
  }
  history.replaceState(null, '', window.location.pathname + window.location.search);
  try {
    await tenancyManager.signInWithToken(token);
  } catch {
    // Falls through to the signed-out view below, same as an expired/
    // invalid token would on any other page.
  }
}

function renderView() {
  const signedIn = tenancyManager.isSignedIn;
  el('st-signed-out-view').style.display = signedIn ? 'none' : '';
  el('st-main-view').style.display = signedIn ? '' : 'none';
  el('st-subtitle').textContent = signedIn ? 'Upload photos and manage Drive sync' : 'Sign in to manage your photos';
  if (signedIn) {
    el('st-whoami').textContent = tenancyManager.user?.email || '';
    renderDriveSection();
  }
}

function renderDriveSection() {
  const row = el('st-drive-row');
  const status = el('st-drive-status');
  const btn = el('st-drive-btn');
  const connected = driveManager.isConnected;
  row.classList.toggle('connected', connected);
  status.textContent = connected ? driveManager.email : 'Not connected';
  btn.textContent = connected ? 'Disconnect' : 'Connect';
}

async function onStorageDriveClick() {
  const btn = el('st-drive-btn');
  if (driveManager.isConnected) {
    if (!confirm(`Disconnect Google Drive (${driveManager.email})?`)) return;
    btn.disabled = true;
    try {
      await driveManager.disconnect();
      log('drive: disconnected', 'ok');
    } catch (err) {
      logError(err, 'drive disconnect failed');
    } finally {
      btn.disabled = false;
      renderDriveSection();
    }
    return;
  }

  btn.disabled = true;
  try {
    await driveManager.connect(tenancyManager.token);
    log(`drive: connected as "${driveManager.email}"`, 'ok');
  } catch (err) {
    logError(err, 'drive connect failed');
  } finally {
    btn.disabled = false;
    renderDriveSection();
  }
}

async function onStorageSyncClick() {
  const statusEl = el('st-sync-status');
  const errEl = el('st-sync-error');
  const resultEl = el('st-sync-result');
  errEl.classList.remove('visible');
  resultEl.classList.remove('visible');

  const btn = el('st-sync-btn');
  btn.disabled = true;
  statusEl.classList.add('visible');
  try {
    // No folder filter — reconciles every Drive-backed photo in this
    // tenant's own dataset in one pass, same reasoning as admin-page.js's
    // onDriveSyncClick.
    const stats = await storageManager.syncWithDrive('');
    if (stats.checked === 0) {
      resultEl.textContent = 'No Drive-backed photos to check.';
    } else if (stats.removed === 0) {
      resultEl.textContent = `Checked ${stats.checked} Drive-backed photo(s) — everything's still there.`;
    } else {
      const names = stats.removed_files.map((f) => f.filename);
      const shown = names.length > 10 ? `${names.slice(0, 10).join(', ')}, +${names.length - 10} more` : names.join(', ');
      resultEl.textContent = `Removed ${stats.removed} of ${stats.checked} photo(s) no longer in Drive: ${shown}.`;
    }
    resultEl.classList.add('visible');
    log(`drive: synced — ${stats.removed}/${stats.checked} removed`, 'ok');
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'drive sync failed');
  } finally {
    btn.disabled = false;
    statusEl.classList.remove('visible');
  }
}

function onStorageFileChange(input) {
  const { files } = input;
  const label = el('st-file-label');
  const zone = el('st-upload-zone');
  if (files.length) {
    label.textContent = files.length === 1 ? files[0].name : `${files.length} files selected`;
    zone.classList.add('has-file');
  } else {
    label.textContent = 'Choose files…';
    zone.classList.remove('has-file');
  }
}

async function onStorageUploadClick() {
  const statusEl = el('st-upload-status');
  const progressTextEl = el('st-upload-progress-text');
  const resultEl = el('st-upload-result');
  const errEl = el('st-upload-error');
  resultEl.classList.remove('visible');
  errEl.classList.remove('visible');

  const files = el('st-files').files;
  const folderName = el('st-folder-name').value.trim();
  const btn = el('st-upload-btn');

  btn.disabled = true;
  progressTextEl.textContent = 'Uploading… 0%';
  statusEl.classList.add('visible');
  try {
    // This page's progress readout is a single line of text, not the
    // split Photos/Documents bars profile.js's identical upload now
    // shows (UI_UX_MOTION_REDESIGN_PLAN.md §4b) — storage.html is the
    // admin tooling page, out of scope for that redesign, so this just
    // recombines the two real per-type fractions storageManager.
    // uploadFiles now reports independently back into the one combined
    // percent this page already displayed, rather than changing this
    // page's UI to match.
    const { images: plannedImages, docs: plannedDocs } = splitFilesByType(Array.from(files));
    const imagesSpan = plannedImages.length && plannedDocs.length ? 0.5 : 1;
    const docsBase = plannedImages.length && plannedDocs.length ? 0.5 : 0;
    const docsSpan = plannedImages.length ? 0.5 : 1;
    const renderCombined = (fraction) => {
      progressTextEl.textContent = fraction >= 1 ? 'Processing…' : `Uploading… ${Math.round(fraction * 100)}%`;
    };
    const { images, docs, unsupported } = await storageManager.uploadFiles(folderName, files, {
      onImageProgress: plannedImages.length ? (frac) => renderCombined(frac * imagesSpan) : null,
      onDocProgress: plannedDocs.length ? (frac) => renderCombined(docsBase + frac * docsSpan) : null,
    });
    const lines = [];
    if (images) {
      lines.push(
        `Photos: uploaded ${images.uploaded} — ${images.added} indexed, ${images.skipped} already indexed, ` +
        `${images.failed} failed to embed, ${images.rejected} rejected (not a real image).`
      );
    }
    if (docs) {
      lines.push(
        `Documents: uploaded ${docs.uploaded} — ${docs.added} indexed, ${docs.skipped} already indexed, ` +
        `${docs.failed} failed to read, ${docs.rejected} rejected (not a supported document).`
      );
    }
    if (unsupported) lines.push(`${unsupported} file(s) skipped — unsupported type.`);
    resultEl.textContent = lines.join(' ');
    resultEl.classList.add('visible');
    log(`upload: ${(images?.added || 0) + (docs?.added || 0)} file(s) indexed`, 'ok');
    el('st-files').value = '';
    onStorageFileChange(el('st-files'));
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'upload failed');
  } finally {
    btn.disabled = false;
    statusEl.classList.remove('visible');
  }
}

Object.assign(window, {
  onStorageDriveClick, onStorageSyncClick, onStorageFileChange, onStorageUploadClick,
});

initFromRedirect().then(renderView);
