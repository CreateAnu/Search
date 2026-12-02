'use strict';

/* ============================================================================
 * login.js — the whole of login.html's behavior: sign in with Google,
 * connect Drive, then pick or create the folder that becomes this
 * account's storage. Three small steps, each gated on the previous one
 * actually finishing — see renderStep().
 *
 * ORPHANED as of the profile-panel rework: the header no longer links
 * here (see partials/partial-header.html), home.html is the real sign-in
 * entry point now (home.js), and Drive connect + photo import moved into
 * the post-sign-in profile panel (features/profile/profile.js) instead of
 * gating entry to the app. This file still runs fine on its own if
 * someone opens login.html directly, but step 3 below (auth-folder-view)
 * was already unreachable before this rework too — see
 * onConnectDriveClick()'s comment for why. Left in place rather than
 * deleted; nothing currently points here.
 *
 * tenancyManager (providers/tenancy-provider.js) and driveManager
 * (providers/drive-provider.js) hold the two separate OAuth sessions this
 * flow needs; this file is just the DOM flow around them, same split as
 * admin-page.js vs admin-provider.js/drive-provider.js.
 * ========================================================================== */
import { el, log, logError } from './lib/ui-helpers.js';
import { showToast } from './lib/toast.js';
import { tenancyManager } from './providers/tenancy-provider.js';
import { driveManager } from './providers/drive-provider.js';

function renderStep(step) {
  el('auth-signin-view').style.display = step === 1 ? '' : 'none';
  el('auth-drive-view').style.display  = step === 2 ? '' : 'none';
  el('auth-folder-view').style.display = step === 3 ? '' : 'none';
  el('auth-done-view').style.display   = step === 4 ? '' : 'none';

  for (const dot of document.querySelectorAll('.auth-step')) {
    const n = Number(dot.dataset.step);
    dot.classList.toggle('done', n < step);
    dot.classList.toggle('active', n === step);
  }

  if (step === 3) {
    el('auth-drive-email').textContent = driveManager.email;
  }
}

async function onSignInClick() {
  const errEl = el('auth-signin-error');
  errEl.classList.remove('visible');
  const btn = el('auth-signin-btn');
  btn.disabled = true;
  try {
    await tenancyManager.connect();
    log(`signed in as "${tenancyManager.user?.email}"`, 'ok');

    // Returning user who already picked a folder last time — no need to
    // put them through Drive-connect again, straight to the app.
    if (tenancyManager.hasStorageFolder) {
      renderStep(4);
      showToast(`Welcome back, ${tenancyManager.user?.email}`, { type: 'success' });
      goToApp();
      return;
    }
    renderStep(2);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'sign-in failed');
  } finally {
    btn.disabled = false;
  }
}

async function onConnectDriveClick() {
  const errEl = el('auth-drive-error');
  errEl.classList.remove('visible');
  const btn = el('auth-drive-btn');
  btn.disabled = true;
  try {
    await driveManager.connect(tenancyManager.token);
    log(`drive: connected as "${driveManager.email}"`, 'ok');
    // No separate "pick or create a folder" step: the backend already
    // creates a dedicated Drive root folder for this tenant automatically
    // during the OAuth callback itself (see
    // backend/controllers/drive_auth_controller.py's handle_callback,
    // "{email} archive") and there's no endpoint to persist a
    // user-chosen one instead (POST /tenancy/storage-folder, what this
    // used to call, doesn't exist on the backend — it always 404'd here
    // regardless of which folder got picked or created). Straight to
    // done once Drive itself is connected.
    renderStep(4);
    goToApp();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'drive connect failed');
  } finally {
    btn.disabled = false;
  }
}

function setPickedFolder(folder) {
  el('auth-folder-id').value = folder.id;
  el('auth-picked-folder-name').textContent = folder.name;
  el('auth-picked-folder').classList.add('visible');
}

async function onPickFolderClick() {
  const btn = el('auth-pick-folder-btn');
  const errEl = el('auth-folder-error');
  errEl.classList.remove('visible');
  btn.disabled = true;
  try {
    const folder = await driveManager.pickFolder();
    if (folder) setPickedFolder(folder);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'folder picker failed');
  } finally {
    btn.disabled = false;
  }
}

async function onCreateFolderClick() {
  const name = window.prompt('Name for the new folder', 'My Storage');
  if (!name || !name.trim()) return;
  const btn = el('auth-create-folder-btn');
  const errEl = el('auth-folder-error');
  errEl.classList.remove('visible');
  btn.disabled = true;
  try {
    const folder = await driveManager.createFolder(name.trim());
    setPickedFolder(folder);
    log(`drive: created folder "${folder.name}"`, 'ok');
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'folder creation failed');
  } finally {
    btn.disabled = false;
  }
}

async function onConnectFolderClick() {
  const statusEl = el('auth-folder-status');
  const errEl = el('auth-folder-error');
  const resultEl = el('auth-folder-result');
  errEl.classList.remove('visible');
  resultEl.classList.remove('visible');

  const btn = el('auth-folder-connect-btn');
  btn.disabled = true;
  statusEl.classList.add('visible');
  try {
    await tenancyManager.setStorageFolder(el('auth-folder-id').value, driveManager.token);
    resultEl.textContent = 'Folder connected.';
    resultEl.classList.add('visible');
    log('tenancy: storage folder connected', 'ok');
    showToast('Folder connected', { type: 'success' });
    renderStep(4);
    goToApp();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'could not connect that folder');
  } finally {
    btn.disabled = false;
    statusEl.classList.remove('visible');
  }
}

// Hands the tenancy session token to index.html through the URL fragment
// (never a query param — same reasoning as AppConfig's apiBase, and same
// spot the OAuth callback pages already put a token) so the header there
// can show "Signed in as ..." without making the user sign in twice.
// features/profile/profile.js reads and immediately strips this on boot
// (home.js does the same thing for its own sign-in redirect).
// A fragment survives exactly one navigation and is never persisted —
// consistent with every other token in this app being memory-only.
function goToApp() {
  setTimeout(() => {
    window.location.href = `index.html#session_token=${encodeURIComponent(tenancyManager.token)}`;
  }, 900);
}

Object.assign(window, {
  onSignInClick, onConnectDriveClick,
  onPickFolderClick, onCreateFolderClick, onConnectFolderClick,
});

renderStep(1);
