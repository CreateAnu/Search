'use strict';

/* ============================================================================
 * profile.js — the header's account area: a plain "Sign in" link (to
 * home.html) when signed out, or a circular initials avatar when signed
 * in. Clicking the avatar opens a dropdown panel with the account email,
 * Google Drive connect status, a local-file upload (mirrors admin.html/
 * storage.html's own upload zone — same storageManager, same backend
 * routes, just embedded here instead of a separate page) plus Drive
 * photo import, and sign out.
 *
 * Replaces features/account/account.js, whose #account-chip showed the
 * raw email as text in a pill and, on click, only fired a browser
 * confirm() to sign out — no avatar, no panel. Also replaces the
 * multi-step login.html onboarding's Drive-connect step: that flow now
 * happens here, post-sign-in, rather than gating entry to the app. (The
 * old step 3 "pick or create a folder" UI in login.html was never
 * reachable in the first place — login.js's onConnectDriveClick() always
 * skipped straight from step 2 to step 4 — because the backend route it
 * depends on, POST /tenancy/storage-folder, doesn't exist yet; see
 * providers/tenancy-provider.js's setStorageFolder() and lib/api-client.js's
 * tenancySetStorageFolder(). This panel deliberately doesn't surface a
 * folder id/picker for the same reason — there's nothing real to show.)
 *
 * Local upload gets its own accordion/status trio (pf-add-*), and the two
 * Drive actions — Insert Files From Drive and its "Index a whole folder…"
 * secondary link — share a separate one (pf-drivefiles-*), since they're
 * now visually split into their own collapsible sections (see
 * partial-header.html) rather than one combined "Add photos" block. Each
 * pair still only ever runs one action at a time within itself, and the
 * two accordions still can't run concurrently with each other either —
 * see setAddPhotosBusy below.
 *
 * tenancyManager (providers/tenancy-provider.js) holds sign-in state;
 * driveManager (providers/drive-provider.js) holds the Drive connection;
 * storageManager (providers/storage-provider.js) does the local upload —
 * the same one storage.html uses, so this is exactly "what admin has",
 * not a separate reimplementation. Both tenancyManager and driveManager
 * are memory-only and this is a fresh page load, so on its own this
 * would start signed-out even right after a successful home.html sign-in
 * — initFromRedirect() below is what closes that gap, by picking up the
 * session token home.js hands off through the URL fragment.
 * ========================================================================== */
import { el, log, logError } from '../../lib/ui-helpers.js';
import { showToast, warnIfLargeBatch, showRateLimitToast } from '../../lib/toast.js';
import { createProgressTracker, formatDuration } from '../../lib/upload-progress.js';
import { AppConfig } from '../../config/app-config.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';
import { driveManager } from '../../providers/drive-provider.js';
import { storageManager, splitFilesByType } from '../../providers/storage-provider.js';
import { getMode } from '../../providers/mode-provider.js';
import { tagStore } from '../../providers/selection-provider.js';
import { loadAlbumCovers } from '../../features/albums/albums.js';
import { loadDocFolders } from '../../features/documents/documents.js';
import { initAutoDescription } from '../../features/description/description.js';

// Holds whatever the two-step Insert Files From Drive picker (see
// partial-header.html) has picked but not yet committed. Cleared back to
// null once "Start" runs (or the picker's cancelled), so a stale pick
// from a previous open of the panel can never get committed by a later,
// unrelated click.
let pendingDriveFiles = null;

/** Reads #session_token=... left in the URL by home.js's post-sign-in
 * redirect, hydrates tenancyManager from it, then strips it from the
 * address bar (history.replaceState — a token has no business sitting in
 * a URL a moment longer than it takes to read it once). No-op if the
 * fragment isn't there, e.g. a normal reload of index.html.
 *
 * &is_guest=1 alongside the token (GUEST_DEMO_MODE_PLAN.md §4.2) is
 * home.js's onGuestClick signaling that this token came from
 * connectAsGuest(), not a real Google sign-in — adopted via
 * tenancyManager.adoptGuestToken() instead of signInWithToken(), which
 * would call the normal #adopt()/tenancyMe() path and 401 trying to
 * fetch /tenancy/me for a token with no real tenant behind it. No
 * try/catch needed here the way the real sign-in branch below has one:
 * adoptGuestToken() is a synchronous local hydration, not a network
 * call, so there's nothing to fail. */
async function initFromRedirect() {
  const params = new URLSearchParams(window.location.hash.replace(/^#/, ''));
  const token = params.get('session_token');
  const isGuest = params.get('is_guest') === '1';
  if (token && isGuest) {
    history.replaceState(null, '', window.location.pathname + window.location.search);
    tenancyManager.adoptGuestToken(token);
    return;
  }
  if (token) {
    history.replaceState(null, '', window.location.pathname + window.location.search);
    try {
      await tenancyManager.signInWithToken(token);
      showToast(`Signed in as ${tenancyManager.user?.email}`, { type: 'success' });
    } catch {
      showToast('Could not restore your sign-in — please sign in again', { type: 'error' });
    }
    await bounceToDriveGateIfNeeded();
    return;
  }
  // No fragment — the common case, e.g. a plain reload of index.html.
  // Silently try the httpOnly-cookie-backed session instead (see
  // tenancyManager.restoreSession()) so a reload doesn't drop a
  // signed-in tenant back to signed-out. No toast either way: a
  // successful restore should be invisible (it's just "still signed
  // in"), and a failed one is the ordinary signed-out state, not an
  // error worth interrupting the page load for.
  await tenancyManager.restoreSession();
  await bounceToDriveGateIfNeeded();
}

/** Issue 1a's mandatory Drive-connect modal lives entirely on home.html
 * (see home.js) — landing here signed-in-but-Drive-disconnected can
 * still happen though: a direct/bookmarked load of index.html with a
 * stale-but-still-valid sign-in cookie and no Drive connection, or (see
 * onDriveClick below) right after disconnecting from this very panel.
 * Rather than duplicate the modal/copy here, bounce back to home.html,
 * which re-runs this exact isSignedIn-but-not-connected check on its
 * own boot path and shows the gate there — one implementation of the
 * gate, not two. A no-op (stays on index.html) once Drive's connected,
 * which is the ordinary case on every reload after the first. */
async function bounceToDriveGateIfNeeded() {
  if (!tenancyManager.isSignedIn) return;
  const connected = await driveManager.restoreConnection(tenancyManager.token);
  // No fragment needed on this redirect — the httpOnly cookie
  // restoreSession() above already relies on is what home.js's own boot
  // path uses to re-adopt the sign-in there; the in-memory token in
  // *this* tab has no way to travel to a fresh page load anyway.
  if (!connected) window.location.href = 'home.html';
}

/** Deterministic color from the email, so the same person's avatar looks
 * the same across sessions/tabs without needing a stored color anywhere. */
function colorForEmail(email) {
  let hash = 0;
  for (let i = 0; i < email.length; i++) hash = email.charCodeAt(i) + ((hash << 5) - hash);
  return `hsl(${Math.abs(hash) % 360}, 55%, 42%)`;
}

function paintAvatar(node, email) {
  if (!node) return;
  node.textContent = email ? email.trim().charAt(0).toUpperCase() : '?';
  node.style.background = email ? colorForEmail(email) : 'var(--on-dark-4)';
}

/** A guest has no email (tenancy-provider.js's #adoptGuest leaves #user
 * null) — paintAvatar's own '?'/grey fallback for a blank email is meant
 * for a genuine "hasn't loaded yet" gap, not an entire session that's
 * never going to have one, so this gives the drawer its own explicit
 * "guest" identity instead of quietly falling through to that fallback
 * and reading like something failed to load. */
function paintGuestAvatar(node) {
  if (!node) return;
  node.textContent = 'G';
  node.style.background = 'var(--on-dark-4)';
}

function closePanel() {
  const panel = el('pf-panel');
  const scrim = el('pf-scrim');
  const btn = el('pf-avatar-btn');
  if (!panel || !panel.classList.contains('open')) return;
  panel.classList.remove('open');
  scrim?.classList.remove('open');
  if (btn) btn.setAttribute('aria-expanded', 'false');
}

function openPanel() {
  const panel = el('pf-panel');
  const scrim = el('pf-scrim');
  const btn = el('pf-avatar-btn');
  if (!panel) return;
  panel.classList.add('open');
  scrim?.classList.add('open');
  if (btn) btn.setAttribute('aria-expanded', 'true');
  renderDriveSection(); // status can go stale while the panel's closed
}

function togglePanel() {
  const panel = el('pf-panel');
  if (!panel) return;
  if (panel.classList.contains('open')) closePanel();
  else openPanel();
}

/* ── Data Sources / Account & System tabs (UI_UX_MOTION_REDESIGN_PLAN.md
 * §4a) — every control inside either tab kept its exact pre-tab id (see
 * partial-header.html's own comment on this), so guest-lock-provider.js
 * and tour-provider.js's STEPS never needed to change; this function is
 * the only new piece of state, and it only toggles which of the two
 * .pf-tab-content blocks is visible + which .pf-tab-btn reads as active.
 * Exported so app.js can expose it to the tab buttons' inline
 * onclick="setPfTab(...)" (see partial-header.html), the same way every
 * other inline handler in this app resolves against the global scope —
 * tour-provider.js's ensureTabActive() reaches this same behavior by
 * clicking a tab button directly, not by importing this function, same
 * pattern as that file's ensureAccordionOpen(). */
export function setPfTab(name) {
  const dataBtn = el('pf-tab-data-btn');
  const accountBtn = el('pf-tab-account-btn');
  const dataPanel = el('pf-tab-data');
  const accountPanel = el('pf-tab-account');
  if (!dataBtn || !accountBtn || !dataPanel || !accountPanel) return;
  const showData = name !== 'account';
  dataBtn.classList.toggle('active', showData);
  accountBtn.classList.toggle('active', !showData);
  dataBtn.setAttribute('aria-selected', String(showData));
  accountBtn.setAttribute('aria-selected', String(!showData));
  dataPanel.classList.toggle('active', showData);
  accountPanel.classList.toggle('active', !showData);
  dataPanel.hidden = !showData;
  accountPanel.hidden = showData;
}

/* ── Drive connect ────────────────────────────────────────────────────── */
function renderDriveSection() {
  const btn = el('pf-drive-btn');
  const statusWord = el('pf-panel-status');
  const connected = driveManager.isConnected;
  // Plain button, not a toggle switch — the label itself carries the
  // action; #pf-panel-status (above, in the panel header) is what shows
  // the actual connected/not-connected state.
  btn.textContent = connected ? 'Disconnect Google Drive' : 'Connect Google Drive';
  statusWord.textContent = connected ? 'connected' : 'not connected';
  statusWord.title = connected ? driveManager.email : '';
  // Only these two are gated on Drive being connected — the local
  // "upload" accordion stays usable either way (see partial-header.
  // html's comment on why they don't share a single disabled wrapper).
  el('pf-drivefiles-choose-btn').disabled = !connected;
  el('pf-import-hint').classList.toggle('visible', !connected);
  el('pf-index-folder-btn').disabled = !connected;
  el('pf-index-folder-hint').classList.toggle('visible', !connected);
  if (!connected) {
    // A pick from a now-severed connection can't be committed — drop it
    // rather than leave a stale "Start" enabled for a file list that no
    // longer has a live Drive session behind it.
    pendingDriveFiles = null;
    resetChoosePickerLabel();
  }
  el('pf-drivefiles-start-btn').disabled = !connected || !pendingDriveFiles;
}

/** Puts the Insert Files From Drive "Choose…" button back to its
 * unpicked label — called whenever a pending pick is discarded (Drive
 * disconnected, a commit finishes, the panel starts a fresh session) so
 * the button never keeps showing a file count that's no longer actually
 * pending. */
function resetChoosePickerLabel() {
  const filesBtn = el('pf-drivefiles-choose-btn');
  if (filesBtn) filesBtn.textContent = 'Choose upto 20';
}

async function onDriveClick() {
  const btn = el('pf-drive-btn');
  if (driveManager.isConnected) {
    if (!confirm(`Disconnect Google Drive (${driveManager.email})? You'll need to reconnect it before using the app again.`)) {
      return; // plain button — nothing to revert visually, so nothing else to do here
    }
    btn.disabled = true;
    try {
      await driveManager.disconnect();
      log('drive: disconnected', 'ok');
      showToast('Drive disconnected', { type: 'info' });
      // Same "signed-in but Drive isn't connected" condition Issue 1a's
      // mandatory modal gates on — disconnecting from here hits that
      // gate exactly like a first-time user would, per
      // DRIVE_LABELS_SELECTION_PLAN.md's "who hits the modal" decision.
      // home.html re-checks this on its own boot path (there's nothing
      // left for this tab to render once it's true — every other panel
      // in index.html assumes a connected Drive), so this bounces there
      // instead of just re-rendering this row in place.
      window.location.href = 'home.html';
    } catch (err) {
      logError(err, 'drive disconnect failed');
      showToast(err.message || 'Drive disconnect failed', { type: 'error' });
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
    showToast(err.message || 'Drive connect failed', { type: 'error' });
  } finally {
    btn.disabled = false;
    renderDriveSection();
  }
}

/* ── "upload" accordion: local files from this device — see this file's
   header comment for why it gets its own status trio (pf-add-*)
   separate from the Drive actions. ─────────────────────────────────────── */
function onLocalFileChange(input) {
  const { files } = input;
  const label = el('pf-local-file-label');
  const zone = el('pf-upload-zone');
  if (files.length) {
    label.textContent = files.length === 1 ? files[0].name : `${files.length} files selected`;
    zone.classList.add('has-file');
  } else {
    label.textContent = 'Choose upto 20 files';
    zone.classList.remove('has-file');
  }
}

/** Refreshes whichever of Albums/Documents is actually on screen right
 * now, if this batch added anything to it — see this file's earlier fix
 * for why nothing does this automatically: the panel sits on top of
 * index.html itself, and mode-provider.js's loadAlbumCovers()/
 * loadDocFolders() only ever run on *switching into* that mode, never
 * on demand. Shared by both onUploadClick and onStartDriveFilesClick/
 * onImportRootClick below. */
function refreshCurrentGridIfAffected({ imagesAdded = 0, docsAdded = 0 }) {
  const mode = getMode();
  if (imagesAdded > 0 && mode === 'albums') loadAlbumCovers();
  if (docsAdded > 0 && mode === 'docs') loadDocFolders();
}

/** Local upload (its own accordion, no Drive dependency) and Insert
 * Files From Drive / Index a whole folder (both gated on driveManager.
 * isConnected) shouldn't run concurrently with each other, same
 * reasoning the old single "Add photos" block had ("only one of the two
 * ever runs at a time"). */
function setAddPhotosBusy(busy) {
  el('pf-upload-btn').disabled = busy;
  // Drive stays disabled on its own terms (not connected) regardless —
  // only re-enable it here if it's *actually* connected, so finishing a
  // local upload can't accidentally un-disable a never-connected button.
  const connected = driveManager.isConnected;
  el('pf-drivefiles-choose-btn').disabled = busy || !connected;
  el('pf-drivefiles-start-btn').disabled = busy || !connected || !pendingDriveFiles;
  el('pf-index-folder-btn').disabled = busy || !connected;
}

/** Drives a progress bar identified by its id prefix — 'pf-add' for the
 * local-upload accordion, 'pf-drivefiles' for the Insert Files From
 * Drive / Index a whole folder actions (see partial-header.html's two
 * `.pf-status.pf-status-bar` blocks). Same shape as admin-page.js's
 * renderProgress(idPrefix, {...}) — see that file's doc comment. `phase`
 * here also accepts 'indexing' for onImportRootClick's real (not
 * estimated) processed/total counts — see that function below. */
function renderProgress(prefix, { phase, percent, barPercent, elapsedMs, etaMs, estimated, label }) {
  const fill = el(`${prefix}-progress-fill`);
  const textEl = el(`${prefix}-progress-text`);
  const timeEl = el(`${prefix}-progress-time`);
  if (!fill) return;

  // barPercent (continuous across both phases), not percent (phase-
  // relative — see lib/upload-progress.js's header comment) — this is
  // what actually stops the bar snapping back toward empty the instant
  // "uploading" hands off to "processing". onImportRootClick's own call
  // below has no phase split to worry about (a single real
  // processed/total ratio the whole way) and doesn't pass barPercent at
  // all, hence the fallback.
  fill.style.width = `${barPercent ?? percent}%`;
  fill.classList.toggle('estimated', !!estimated);

  if (label) {
    // onImportRootClick passes its own label (real processed/total
    // counts, optionally with "— album X of Y") — nothing to compute
    // here, just display it.
    textEl.textContent = label;
    timeEl.textContent = elapsedMs != null ? formatDuration(elapsedMs) : '';
    return;
  }
  if (phase === 'uploading') {
    textEl.textContent = `Uploading… ${percent}%`;
    timeEl.textContent = formatDuration(elapsedMs);
  } else if (phase === 'processing') {
    textEl.textContent = `Processing… ~${percent}%`;
    timeEl.textContent = etaMs != null ? `~${formatDuration(etaMs)} left` : formatDuration(elapsedMs);
  } else {
    textEl.textContent = 'Finishing…';
    timeEl.textContent = formatDuration(elapsedMs);
  }
}

/** Resets a progress block (by the same id prefix renderProgress takes)
 * back to its pre-run state — called before each action so a retry
 * never starts visually mid-bar from the last run. */
function resetProgress(prefix) {
  const fill = el(`${prefix}-progress-fill`);
  if (!fill) return;
  fill.style.width = '0%';
  fill.classList.remove('estimated');
  const textEl = el(`${prefix}-progress-text`);
  const timeEl = el(`${prefix}-progress-time`);
  if (textEl) textEl.textContent = 'Starting…';
  if (timeEl) timeEl.textContent = '';
}

async function onUploadClick() {
  const statusEl = el('pf-add-status');
  const errEl = el('pf-add-error');
  const resultEl = el('pf-add-result');
  errEl.classList.remove('visible');
  resultEl.classList.remove('visible');

  const files = el('pf-local-files').files;
  const folderName = el('pf-add-folder-name').value.trim();

  warnIfLargeBatch(files.length, { noun: 'photo/document' });
  setAddPhotosBusy(true);
  statusEl.classList.add('visible');

  // Two independent bars, one per type actually in this batch
  // (UI_UX_MOTION_REDESIGN_PLAN.md §4b) — each is its own tracker (still
  // the same lib/upload-progress.js model every upload/import flow in
  // this app uses) rather than one shared tracker whose single number
  // used to be a span-weighted blend of both. A type with nothing to
  // upload gets its whole group hidden, not shown idling at 0%.
  const { images: plannedImages, docs: plannedDocs } = splitFilesByType(Array.from(files));
  el('pf-add-images-group').style.display = plannedImages.length ? '' : 'none';
  el('pf-add-docs-group').style.display = plannedDocs.length ? '' : 'none';
  const imageTracker = plannedImages.length ? createProgressTracker({
    imageCount: plannedImages.length,
    embedSecondsPerImage: AppConfig.embedSecondsPerImage,
    onUpdate: (p) => renderProgress('pf-add-images', p),
  }) : null;
  const docTracker = plannedDocs.length ? createProgressTracker({
    docCount: plannedDocs.length,
    embedSecondsPerDocument: AppConfig.embedSecondsPerDocument,
    onUpdate: (p) => renderProgress('pf-add-docs', p),
  }) : null;
  if (imageTracker) resetProgress('pf-add-images');
  if (docTracker) resetProgress('pf-add-docs');

  try {
    const { images, docs, unsupported } = await storageManager.uploadFiles(folderName, files, {
      onImageProgress: imageTracker ? (frac) => imageTracker.onByteProgress(frac) : null,
      onDocProgress: docTracker ? (frac) => docTracker.onByteProgress(frac) : null,
    });
    imageTracker?.finish();
    docTracker?.finish();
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
    showToast(`Uploaded ${(images?.added || 0) + (docs?.added || 0)} file(s)`, { type: 'success' });
    refreshCurrentGridIfAffected({ imagesAdded: images?.added || 0, docsAdded: docs?.added || 0 });
    el('pf-local-files').value = '';
    onLocalFileChange(el('pf-local-files'));
  } catch (err) {
    imageTracker?.fail();
    docTracker?.fail();
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'upload failed');
    if (err.status === 429) showRateLimitToast('Upload');
  } finally {
    setAddPhotosBusy(false);
    statusEl.classList.remove('visible');
  }
}

/** Step 1 of Insert Files From Drive: opens the mixed image/document
 * Picker (driveManager.pickFilesMixed()) and just remembers what came
 * back — nothing's imported yet. Updates the choose button's own label
 * to the count picked (mirrors the design reference's "Choose upto 20"
 * becoming a filled-in choice) and hands the actual import off to
 * "Start" (onStartDriveFilesClick below). */
async function onChooseDriveFilesClick() {
  const btn = el('pf-drivefiles-choose-btn');
  btn.disabled = true;
  try {
    const picked = await driveManager.pickFilesMixed();
    if (!picked) return; // picker was cancelled — leave any earlier pick as-is
    pendingDriveFiles = picked;
    const count = picked.images.length + picked.docs.length;
    warnIfLargeBatch(count, { noun: 'photo/document' });
    btn.textContent = `${count} file(s) selected`;
  } catch (err) {
    logError(err, 'drive file picker failed');
    showToast(err.message || 'Could not open the Drive picker', { type: 'error' });
  } finally {
    btn.disabled = !driveManager.isConnected;
    el('pf-drivefiles-start-btn').disabled = !driveManager.isConnected || !pendingDriveFiles;
  }
}

/** Step 2: imports whatever onChooseDriveFilesClick above picked
 * (driveManager.commitPickedMixed()). Disabled until a pick exists — see
 * setAddPhotosBusy/renderDriveSection, which both gate this on
 * pendingDriveFiles. */
async function onStartDriveFilesClick() {
  if (!pendingDriveFiles) return;
  const statusEl = el('pf-drivefiles-status');
  const errEl = el('pf-drivefiles-error');
  const resultEl = el('pf-drivefiles-result');
  errEl.classList.remove('visible');
  resultEl.classList.remove('visible');

  const folderName = el('pf-drivefiles-folder-name').value.trim();
  const picked = pendingDriveFiles;

  setAddPhotosBusy(true);
  resetProgress('pf-drivefiles');
  statusEl.classList.add('visible');
  try {
    // Drive import sends file references, not bytes — commitPickedMixed's
    // own tracker starts straight in the "processing" (estimated) phase;
    // see lib/upload-progress.js.
    const stats = await driveManager.commitPickedMixed(folderName, picked, (p) => renderProgress('pf-drivefiles', p));
    const { images, docs, unsupported } = stats;
    const lines = [];
    if (images) {
      lines.push(
        `Photos: imported ${images.imported} — ${images.added} indexed, ${images.skipped} already indexed, ` +
        `${images.failed} failed to embed, ${images.rejected} rejected (not a real image).`
      );
    }
    if (docs) {
      lines.push(
        `Documents: imported ${docs.imported} — ${docs.added} indexed, ${docs.skipped} already indexed, ` +
        `${docs.failed} failed to read, ${docs.rejected} rejected (not a supported document).`
      );
    }
    if (unsupported) lines.push(`${unsupported} file(s) skipped — unsupported type.`);
    resultEl.textContent = lines.join(' ');
    resultEl.classList.add('visible');
    const totalAdded = (images?.added || 0) + (docs?.added || 0);
    log(`drive: imported ${totalAdded} file(s) indexed`, 'ok');
    showToast(`Imported ${totalAdded} file(s)`, { type: 'success' });
    refreshCurrentGridIfAffected({ imagesAdded: images?.added || 0, docsAdded: docs?.added || 0 });
    pendingDriveFiles = null;
    resetChoosePickerLabel();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'drive import failed');
    if (err.status === 429) showRateLimitToast('Drive import');
    // Keep pendingDriveFiles on failure — a retry via "Start" shouldn't
    // force re-picking the same files from Drive all over again.
  } finally {
    setAddPhotosBusy(false);
    statusEl.classList.remove('visible');
  }
}

/** "Index a whole folder…" — the on-demand, root-with-subfolders
 * counterpart to Insert Files From Drive above it (see driveManager.
 * importRootFolder): one album per immediate subfolder, imported once,
 * right now. Running it again later just re-checks for anything new the
 * same way any re-import would. */
async function onImportRootClick() {
  const statusEl = el('pf-drivefiles-status');
  const errEl = el('pf-drivefiles-error');
  const resultEl = el('pf-drivefiles-result');
  errEl.classList.remove('visible');
  resultEl.classList.remove('visible');

  setAddPhotosBusy(true);
  resetProgress('pf-drivefiles');
  statusEl.classList.add('visible');
  const startedAt = Date.now();
  let warned = false;
  try {
    const outcome = await driveManager.importRootFolder((status) => {
      // Fair warning, once, before the batch has a chance to actually
      // hit a rate limit — see importRootFolder's _LARGE_BATCH_WARNING_THRESHOLD.
      if (status.warning && !warned) {
        warned = true;
        showToast(status.warning, { type: 'info', duration: 8000 });
      }
      const albumPart = status.folders_total > 1
        ? ` — album ${Math.min(status.folders_done + 1, status.folders_total)} of ${status.folders_total}`
        : '';
      // Real counts from the backend job, not an estimate — no striping
      // (see renderProgress's `estimated` handling), so this bar reads
      // as measured progress the whole way, same as the byte-upload
      // phase in onUploadClick above.
      renderProgress('pf-drivefiles', {
        percent: status.total > 0 ? Math.min(100, Math.round((status.processed / status.total) * 100)) : 0,
        elapsedMs: Date.now() - startedAt,
        label: status.done ? 'Finishing…' : `Importing…${albumPart} (${status.processed}/${status.total})`,
      });
    });
    if (outcome === null) return; // picker was cancelled — nothing to report
    const { folder, status } = outcome;
    if (status.pollingStopped) {
      // The import kept running server-side; this tab just stopped being
      // able to check in on it (see importRootFolder's doc comment) — a
      // popup and a calm inline note, not the error banner, since
      // nothing actually failed from the person's point of view.
      resultEl.textContent =
        `Still indexing "${folder.name}" in the background. ` +
        (status.rateLimited
          ? "Google's rate limit slowed down this tab's progress updates, but the import itself keeps going; "
          : "Lost touch with the progress updates, but the import itself keeps going; ") +
        `check back here in a bit, or run "Index a Drive folder…" again later to confirm it finished.`;
      resultEl.classList.add('visible');
      log(`drive: indexing "${folder.name}" — progress polling stopped (${status.error})`, 'inf');
      showToast(`Still indexing "${folder.name}" in the background`, { type: 'info' });
      refreshCurrentGridIfAffected({ imagesAdded: status.imported_images, docsAdded: status.imported_docs });
      return;
    }
    resultEl.textContent =
      `Indexed "${folder.name}" — ${status.total} file(s) across ${status.folders_total} album(s), ` +
      `${status.imported} indexed.`;
    resultEl.classList.add('visible');
    log(`drive: indexed folder "${folder.name}" (${status.imported} indexed)`, 'ok');
    showToast(`Indexed ${status.imported} file(s) from "${folder.name}"`, { type: 'success' });
    refreshCurrentGridIfAffected({ imagesAdded: status.imported_images, docsAdded: status.imported_docs });
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.add('visible');
    logError(err, 'drive folder index failed');
    if (err.status === 429) showRateLimitToast('Drive folder index');
  } finally {
    setAddPhotosBusy(false);
    statusEl.classList.remove('visible');
  }
}

async function onSignOutClick() {
  // Awaited (not fire-and-forget) so the httpOnly cookie clear
  // genuinely completes before the navigation below — otherwise
  // restoreSession() on home.html's next load could sign this tenant
  // right back in, which would make "Sign out" look broken. signOut()
  // itself clears the in-memory fields first thing, so the UI already
  // reflects signed-out even during this brief await.
  await tenancyManager.signOut();
  driveManager.reset(); // a Drive connection is only meaningful scoped to the session token that authorized it
  tagStore.clear(); // labels are only meaningful scoped to the tenant that owns them — same reasoning
  // Also a hard navigation, not just the in-memory clears above: the grid,
  // header count, and dataset chip may already be showing this tenant's
  // data (albums/documents/search results all get fetched with
  // tenancyManager.token — see features/albums/albums.js etc.), and
  // there's no single place that resets every one of those at once.
  window.location.href = 'home.html';
}

/* ── top-level render ─────────────────────────────────────────────────── */
/** Only ever call this from (a) the one-time boot sequence below, once
 * initFromRedirect() resolves, (b) onSignOutClick, after an explicit
 * sign-out, or (c) right after a fresh sign-in. Do NOT call this from an
 * error handler, a polling callback (e.g. drive-provider.js's
 * importRootFolder progress updates), or anywhere else "just to be
 * safe" — tenancyManager.isSignedIn only reflects a *transient* failure
 * correctly because tenancy-provider.js's #adopt() was fixed to stop
 * treating 429/network/5xx as "signed out" (see AGENTS.md); calling
 * this from a retry/error path would still repaint the signed-out
 * header on any *other* kind of hiccup, reintroducing the exact bug
 * that fix was for. */
export function renderProfile() {
  const area = el('profile-area');
  if (!area) return; // header partial not loaded yet
  const signedIn = tenancyManager.isSignedIn;
  area.classList.toggle('signed-in', signedIn);
  if (!signedIn) { closePanel(); return; }

  const isGuest = tenancyManager.isGuest;
  const email = tenancyManager.user?.email || '';
  if (isGuest) {
    paintGuestAvatar(el('pf-avatar'));
    paintGuestAvatar(el('pf-avatar-lg'));
  } else {
    paintAvatar(el('pf-avatar'), email);
    paintAvatar(el('pf-avatar-lg'), email);
  }
  el('pf-avatar-btn').title = isGuest ? 'Browsing the demo' : `Signed in as ${email}`;
  el('pf-panel-email').textContent = isGuest ? 'Guest session' : email;
  // "Sign out" (GUEST_DEMO_MODE_PLAN.md §4.4) — navigation, not a locked
  // write, so it stays fully functional either way; onSignOutClick
  // already handles a guest session correctly on its own
  // (tenancyManager.signOut()'s wasGuest branch skips the real sign-in's
  // cookie-clearing network call, which a guest never had a cookie for
  // in the first place) — this only ever changes the label.
  const signOutBtn = el('pf-signout-btn');
  if (signOutBtn) signOutBtn.textContent = isGuest ? 'Exit demo' : 'Sign out';
  // storage.html is a real page navigation, not an in-app route — a plain
  // href would leave tenancyManager's in-memory token behind on this page
  // (same reasoning as home.js's goToApp()), landing signed-in tenants on
  // a "please sign in" wall for no reason. Handing the token through the
  // URL fragment the same way lets storage.js's own initFromRedirect()
  // (mirroring this file's) pick it back up on arrival. Skipped for a
  // guest — guest-lock-provider.js strips this link's href entirely
  // right after boot anyway (§4.4), so there's no reason to mint a
  // working storage.html#session_token=... URL for one even for the
  // brief moment before that runs.
  const storageLink = el('pf-storage-link');
  if (storageLink && !isGuest) storageLink.href = `storage.html#session_token=${encodeURIComponent(tenancyManager.token)}`;
  renderDriveSection();
}

export async function initProfile() {
  await initFromRedirect();
  // DRIVE_LABELS_SELECTION_PLAN.md Issue 3: labels are sign-in only, no
  // Drive-connected requirement (unlike bounceToDriveGateIfNeeded above),
  // so this runs regardless of whether that redirect just happened —
  // populates tagStore.entries()/findTagFor() from the backend before
  // renderProfile()/the first grid render can ask either one anything,
  // the same "hydrate before first read" ordering restoreSession()
  // itself already guarantees for tenancyManager. A no-op cache clear
  // when signed out (see TagStore.hydrate's own comment).
  await tagStore.hydrate(tenancyManager.token);
  renderProfile();

  el('pf-avatar-btn')?.addEventListener('click', (e) => { e.stopPropagation(); togglePanel(); });
  el('pf-panel-close')?.addEventListener('click', closePanel);
  el('pf-scrim')?.addEventListener('click', closePanel);
  el('pf-drive-btn')?.addEventListener('click', onDriveClick);
  el('pf-local-files')?.addEventListener('change', (e) => onLocalFileChange(e.target));
  el('pf-upload-btn')?.addEventListener('click', onUploadClick);
  el('pf-drivefiles-choose-btn')?.addEventListener('click', onChooseDriveFilesClick);
  el('pf-drivefiles-start-btn')?.addEventListener('click', onStartDriveFilesClick);
  el('pf-index-folder-btn')?.addEventListener('click', onImportRootClick);
  el('pf-signout-btn')?.addEventListener('click', onSignOutClick);
  initAutoDescription();

  // The three "dropdown" sections (Watch Drive Folder / Insert Files From
  // Drive / upload) — each [data-accordion] head toggles its own
  // .pf-accordion's `open` class (see css-profile.css's .pf-accordion-body
  // display rule and .pf-chevron rotation), but only one is ever open at
  // once: opening one explicitly closes both others first, rather than
  // each accordion just toggling independently of the rest — a real
  // single-open accordion, not three unrelated collapsibles that happen
  // to sit next to each other. Delegated off the panel itself rather
  // than bound per-header, since all three headers share this behavior.
  el('pf-panel')?.addEventListener('click', (e) => {
    const head = e.target.closest('[data-accordion]');
    if (!head) return;
    const target = el(head.dataset.accordion);
    if (!target) return;
    const opening = !target.classList.contains('open');
    // Close every accordion first (including target, harmlessly) —
    // simpler than special-casing "every other one" — then reopen only
    // the one that was clicked, and only if it wasn't already open
    // (clicking an open section's own head still just collapses it).
    el('pf-panel').querySelectorAll('.pf-accordion.open').forEach((acc) => acc.classList.remove('open'));
    if (opening) target.classList.add('open');
  });

  // Click-away and Escape both close the drawer — the scrim above
  // already handles a click on the dimmed backdrop; this additionally
  // covers a click that lands on the header itself (search box, mode
  // pills — none of which the scrim covers, since it sits behind the
  // header, not over it) while the drawer's open.
  document.addEventListener('click', (e) => {
    const panel = el('pf-panel');
    if (panel && panel.classList.contains('open') && !panel.contains(e.target) && e.target !== el('pf-avatar-btn')) closePanel();
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closePanel(); });
}