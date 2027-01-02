'use strict';

/* ============================================================================
 * app.js — composition root. Wires the feature modules together, exposes
 * the small set of entry points the static HTML's inline `onclick`/
 * `onchange` handlers need (Encapsulation: only behaviour is exposed,
 * never internals), sets up keyboard shortcuts, and boots the app.
 * ========================================================================== */
import { api } from './lib/api-client.js';
import { el, log, logError, wireDragHighlight } from './lib/ui-helpers.js';

import { setMode, toggleSearchMode, onSearchBoxFocus, onLabelsNavClick } from './providers/mode-provider.js';
import { datasetManager } from './providers/dataset-provider.js';
import { clearSelection } from './providers/selection-provider.js';
import { toggleSidebar } from './providers/sidebar-provider.js';
import { tenancyManager } from './providers/tenancy-provider.js';
import { lockWriteControlsForGuest } from './providers/guest-lock-provider.js';

import { initProfile, setPfTab } from './features/profile/profile.js';
import { initTourFab } from './components/tour-overlay.js';
import { runSearch, runImageSearchWithFile, runSuggestedSearch } from './features/search/search.js';
import { refreshNavDocCount } from './features/documents/documents.js';
import { refreshNavAlbumCount } from './features/albums/albums.js';
import { refreshNavLabelCount } from './features/labels/labels.js';
import { applyTag, deleteTag, bulkMove, bulkDelete, bulkRotate, openEditPanel, closeEditPanel } from './features/selection/selection.js';
import { dismissTagPanel } from './components/tag-panel.js';
import { lbBgClick, lbClose, lbStep, lbMoveToDocument, lbHandleKey, lbZoomIn, lbZoomOut, lbZoomFit } from './features/lightbox/lightbox.js';
import { dvBgClick, dvClose, dvStep, dvPdfPrevPage, dvPdfNextPage, dvPdfZoomIn, dvPdfZoomOut, dvMoveToPhoto, dvHandleKey } from './features/doc-viewer/doc-viewer.js';
import { closeInspectSheet, openInspectFullView } from './features/inspect-sheet/inspect-sheet.js';
import {
  openDatasetModal, closeDatasetModal, dsBgClick,
  toggleActiveDataset, mergeSelectedDatasets,
  refreshDatasetPanel,
} from './features/datasets/datasets.js';

/* ── image-search popover (camera icon inside the search bar) ────────────
 * Same anchored-dropdown + outside-click-to-close pattern as profile.js's
 * #pf-panel used to be (see that file's own header comment on why the
 * drawer moved away from this pattern for *its* case) — closing on
 * outside click, Escape, or picking a file, which also immediately runs
 * the search (see onImageSearchFileChange), the same way Pinterest's
 * reverse-image search jumps straight to results the moment you drop a
 * photo in rather than requiring a separate "Search" click. */
function isImageSearchPopoverOpen() { return el('img-search-popover').classList.contains('open'); }

function openImageSearchPopover() {
  el('img-search-popover').classList.add('open');
  el('img-search-btn').setAttribute('aria-expanded', 'true');
  document.addEventListener('click', onImageSearchPopoverOutsideClick);
}

function closeImageSearchPopover() {
  el('img-search-popover').classList.remove('open');
  el('img-search-btn').setAttribute('aria-expanded', 'false');
  document.removeEventListener('click', onImageSearchPopoverOutsideClick);
}

function toggleImageSearchPopover() {
  if (isImageSearchPopoverOpen()) closeImageSearchPopover();
  else openImageSearchPopover();
}

function onImageSearchPopoverOutsideClick(e) {
  if (el('img-search-popover').contains(e.target) || el('img-search-btn').contains(e.target)) return;
  closeImageSearchPopover();
}

function onImageSearchFileChange(input) {
  const file = input.files?.[0];
  input.value = ''; // reset so picking the same file again still fires 'change'
  if (!file) return;
  closeImageSearchPopover();
  runImageSearchWithFile(file);
}

/* ── telemetry drawer (UI_UX_MOTION_REDESIGN_PLAN.md §1b) ─────────────────
 * #log itself never moves at runtime — only its container
 * (partial-main.html's #log-drawer) slides on/off screen via this class,
 * same open/scrim convention profile.js's #pf-panel already uses. */
function toggleLogDrawer() {
  el('log-drawer')?.classList.toggle('open');
}

/* ── server status / boot ───────────────────────────────────────────────── */
async function ping() {
  try {
    const { count, doc_count = 0, active_dataset_ids = [], device } = await api.getStatus(tenancyManager.token);
    el('dot').className = 'dot ok';
    el('dot-label').textContent = `${count} images · ${doc_count} docs`;
    const label = active_dataset_ids.length ? active_dataset_ids.join(', ') : datasetManager.activeId;
    log(`server ok · ${device} · dataset(s) "${label}" · ${count} images · ${doc_count} docs`, 'ok');
    await refreshDatasetPanel();
  } catch (err) {
    el('dot').className = 'dot err';
    el('dot-label').textContent = 'offline';
    logError(err, 'server not reachable — run server.py first');
  }
}

/* ── keyboard shortcuts ─────────────────────────────────────────────────── */
el('text-q').addEventListener('keydown', e => { if (e.key === 'Enter') runSearch(); });

// There's no "Text" mode pill any more — clicking or tabbing into the box
// itself is what switches back to Text from Docs/Albums; see
// mode-provider.js's header comment and onSearchBoxFocus.
el('text-q').addEventListener('focus', onSearchBoxFocus);

document.addEventListener('keydown', e => {
  // Cmd/Ctrl+~ toggles the telemetry drawer from anywhere — checked first
  // (before the popover/lightbox/doc-viewer branches below) since it's a
  // global shortcut, not scoped to whichever overlay happens to be open.
  if ((e.metaKey || e.ctrlKey) && e.key === '`') { e.preventDefault(); toggleLogDrawer(); return; }
  if (isImageSearchPopoverOpen()) {
    if (e.key === 'Escape') { closeImageSearchPopover(); return; }
  }
  if (el('lb-overlay').classList.contains('open')) {
    // Esc / ← / → plus the zoom keys (+ - 0) — see features/lightbox/lightbox.js
    if (lbHandleKey(e)) return;
  }
  if (el('dv-overlay').classList.contains('open')) {
    if (e.key === 'Escape')     { dvClose(); return; }
    if (e.key === 'ArrowRight') { dvStep(1); return; }
    if (e.key === 'ArrowLeft')  { dvStep(-1); return; }
    if (dvHandleKey(e)) return;
  }
  if (el('inspect-sheet')?.classList.contains('open')) {
    if (e.key === 'Escape') { closeInspectSheet(); return; }
  }
  if (e.key === 'Escape') {
    // First Esc closes the edit panel (the selection stays); the next one clears it.
    if (el('edit-panel')?.classList.contains('open')) { closeEditPanel(); return; }
    clearSelection();
  }
});

/* ── public exports ─────────────────────────────────────────────────────
 * Inline HTML `onclick="..."` attributes resolve against the global scope,
 * so only the handful of entry points the markup actually calls are
 * exposed here — everything else in every module stays module-private. */
Object.assign(window, {
  setMode, toggleSearchMode, toggleSidebar, onLabelsNavClick,
  runSearch, runSuggestedSearch, toggleLogDrawer, setPfTab,
  toggleImageSearchPopover, closeImageSearchPopover, onImageSearchFileChange,
  clearSelection, applyTag, deleteTag, bulkMove, bulkDelete, bulkRotate, openEditPanel, closeEditPanel, dismissTagPanel,
  lbBgClick, lbClose, lbStep, lbMoveToDocument, lbZoomIn, lbZoomOut, lbZoomFit,
  dvBgClick, dvClose, dvStep, dvPdfPrevPage, dvPdfNextPage, dvPdfZoomIn, dvPdfZoomOut, dvMoveToPhoto,
  closeInspectSheet, openInspectFullView,
  openDatasetModal, closeDatasetModal, dsBgClick,
  toggleActiveDataset, mergeSelectedDatasets,
});

// initProfile() must resolve first: it's what hydrates tenancyManager from
// the #session_token a just-completed sign-in hands off (see
// features/profile/profile.js's initFromRedirect). ping() reads
// tenancyManager.token to scope the header's image/doc counts to the
// signed-in tenant — calling it before that hydration finishes would send
// the request with no token at all, showing the whole server's pooled
// count for one beat (or longer, since nothing re-triggers it) instead of
// this tenant's own.
//
// Same race applies to the sidebar's Albums/Documents/Labels buttons:
// they're already live in the DOM (app-loader.js splices every partial
// in before app.js is even imported), and clicking one before this
// hydration round-trip finishes sends tenancyManager.token as null — no
// Authorization header at all, not an expired one — which the backend
// correctly 401s ("sign-in required") for Albums/Documents, or which
// loadLabels() itself reads as "not signed in" and shows its own empty
// state for (see features/labels/labels.js) rather than a 401 — either
// way, wrong for what's likely just a one-beat timing gap, not a real
// signed-out state. Disabling them for this one beat closes that
// window, same pattern as home.js disabling its own sign-in button
// while connect() is in flight.

// Drag-highlight (UI_UX_MOTION_REDESIGN_PLAN.md §4b) — every .upload-zone
// already exists in the DOM at this point (app-loader.js splices every
// partial in before this module is imported), so no need to wait on
// initProfile() the way the nav-button race below does; this is a pure
// visual add-on, not gated on any auth/session state.
document.querySelectorAll('.upload-zone, .pf-upload-zone').forEach(wireDragHighlight);

const navAlbums = el('nav-albums');
const navDocuments = el('nav-documents');
const navLabels = el('nav-labels'); // same boot race — see onLabelsNavClick()'s own setMode('labels') fallback when Labels isn't already active, which is always true this early (initial mode is 'text'); this one button now also carries the old separate chevron toggle's disabled-during-hydration guard, since that's merged into it
if (navAlbums) navAlbums.disabled = true;
if (navDocuments) navDocuments.disabled = true;
if (navLabels) navLabels.disabled = true;

// Never leave the sidebar dead: if the server is asleep or slow (a free Render
// service can take a minute to wake), the buttons come back after a few
// seconds anyway, and they always come back if sign-in setup fails.
const enableNav = () => {
  if (navAlbums) navAlbums.disabled = false;
  if (navDocuments) navDocuments.disabled = false;
  if (navLabels) navLabels.disabled = false;
};
const navSafetyTimer = setTimeout(enableNav, 6000);

initProfile().catch((err) => {
  console.error('initProfile failed', err);
}).then(() => {
  clearTimeout(navSafetyTimer);
  enableNav();
  // GUEST_DEMO_MODE_PLAN.md Phase 3 (§4.4) — grey out every real write
  // control, once, now that initProfile() has resolved tenancyManager
  // one way or the other. Every control this touches is already live in
  // the DOM (see guest-lock-provider.js's own comment), so this is safe
  // to run synchronously right here.
  if (tenancyManager.isGuest) lockWriteControlsForGuest();
  ping();
  // Sidebar count badges (UI_UX_MOTION_REDESIGN_PLAN.md §1a) — fired once
  // at boot, independent of whichever mode a person actually opens first,
  // so "Documents (101)"-style counts aren't blank until they click in.
  // Each function swallows its own errors (not signed in, offline) and
  // just leaves its badge empty — see their own comments.
  refreshNavDocCount();
  refreshNavAlbumCount();
  refreshNavLabelCount();

  // Guest-mode tour (GUEST_DEMO_MODE_PLAN.md §5) — the FAB only ever
  // mounts for a guest session, and only after tenancyManager is actually
  // hydrated (isGuest reads false until initProfile() resolves). Kept as
  // its own guarded one-liner, separate from the lock call above, so the
  // two phases never had to land as one edit to this callback.
  if (tenancyManager.isGuest) initTourFab();
});