'use strict';

/* ============================================================================
 * selection.js — the "selection + tagging" *flow*: applying a tag to the
 * current selection, deleting a tag, exporting a single label to JSON.
 *
 * The store itself (selectionStore/tagStore) lives in
 * providers/selection-provider.js; the panel's rendering lives in
 * components/tag-panel.js.
 * ========================================================================== */
import { el, log, logError, getCard } from '../../lib/ui-helpers.js';
import { api, requireNonEmptyText } from '../../lib/api-client.js';
import { showToast } from '../../lib/toast.js';
import { selectionStore, tagStore, clearSelection } from '../../providers/selection-provider.js';
import { renderTagPanel, resetTagPanelDismissal } from '../../components/tag-panel.js';
import { showTagFilter, clearTagFilter, getActiveTagFilter } from '../../providers/results-provider.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';
import { refreshThumbRotation } from '../../components/grid-view.js';
import { driveManager } from '../../providers/drive-provider.js';

// Labels (DRIVE_LABELS_SELECTION_PLAN.md Issue 3) require sign-in only,
// not Drive-connected — unlike requireBulkActionReady() below, a label
// is an app-level organizing concept, not a Drive one (see
// backend/services/labels_store.py's own scoping comment on why). Same
// defensive-second-layer reasoning as that function: the backend's own
// get_tenant_context enforces this regardless, on every /tenant-storage/
// labels* route.
function requireLabelActionReady() {
  // GUEST_DEMO_MODE_PLAN.md §4.4 — apply-tag-btn and tag-panel.js's
  // per-label delete glyph are both locked/disabled in the UI for a
  // guest (see providers/guest-lock-provider.js and that file's own
  // comment), so this branch shouldn't be reachable in the ordinary
  // click-around case. It's here anyway as the same defensive second
  // layer the rest of this check already is: unlike
  // requireBulkActionReady() below — where isSignedIn && isConnected
  // already excludes a guest incidentally, since Drive can never be
  // connected — isSignedIn alone reads true for a guest too (see
  // tenancy-provider.js's isGuest doc comment), so without this
  // explicit check a stale render or a devtools-triggered click here
  // would reach the network and come back as a raw 403 instead of this
  // toast. The backend's own require_non_guest (plan §3.3) is what
  // actually enforces this regardless.
  if (tenancyManager.isGuest) {
    showToast('Not available in the demo', { type: 'error' });
    return false;
  }
  if (tenancyManager.isSignedIn) return true;
  showToast('Sign in to save labels', { type: 'error' });
  return false;
}

export async function applyTag() {
  if (selectionStore.size === 0) return;
  if (!requireLabelActionReady()) return;

  let name, items;
  try {
    items = selectionStore.ids
      .map(uid => ({ uid, hit: getCard(uid) }))
      .filter(({ hit }) => Boolean(hit))
      // `id` here is deliberately the scoped uid (dataset_id::hit-id), not the
      // hit's own raw id — that raw id is only unique *within* its dataset
      // (see backend/models.py), so once results from more than one dataset
      // are mixed on screen, matching/dedup on the bare id would conflate
      // two different photos that happen to share it.
      .map(({ uid, hit: { dataset_id, filename, drive_url, filepath, modality, doc_type, year, folder_name, event, similarity, match } }) => ({
        id: uid,
        dataset_id: dataset_id || '',
        filename,
        drive_url: drive_url || '',
        filepath: filepath || '',
        modality: modality || '',
        // Issue 2 (DRIVE_LABELS_SELECTION_PLAN.md): documents are
        // selectable/taggable now too, and a DocHit's `modality` is
        // always blank (only image/video hits set that field) — doc_type
        // ('pdf', 'docx', ...) is the doc equivalent, so a tag-panel
        // entry for a document shows something more useful than blank.
        doc_type: doc_type || '',
        year: year || '',
        folder_name: folder_name || '',
        event: event || '',
        similarity,
        match: match ?? true,
      }));
    // Validated here, same rule services/labels_store.py's caller
    // (controllers/label_controller.py) re-checks server-side — see
    // that file's _MAX_NAME_LENGTH comment for why it mirrors this one.
    name = requireNonEmptyText(el('tag-input').value, 'tag name', tagStore.maxNameLength);
  } catch (err) {
    logError(err);
    return;
  }

  const applyBtn = el('apply-tag-btn');
  if (applyBtn) { applyBtn.disabled = true; applyBtn.textContent = 'Tagging…'; }
  try {
    await api.tenantLabelsApply(name, items, tenancyManager.token);
  } catch (err) {
    showToast(err?.message || 'Could not save this label', { type: 'error' });
    return;
  } finally {
    if (applyBtn) { applyBtn.disabled = false; applyBtn.textContent = 'Apply tag'; }
  }

  // Local cache mirrors what the backend just persisted — same
  // "optimistic-after-confirmed" ordering bulkMove/bulkDelete use below,
  // just for one write instead of a loop/batch.
  tagStore.add(name, items);

  selectionStore.ids.forEach(uid => {
    const card = document.querySelector(`.card[data-uid="${uid}"]`);
    if (!card) return;
    card.classList.add('tagged');
    const badge = card.querySelector('.card-tag-badge');
    if (badge) { badge.textContent = name; badge.style.display = 'block'; }
  });

  log(`tagged ${selectionStore.size} items as "${name}"`, 'ok');
  el('tag-input').value = '';
  clearSelection();
  resetTagPanelDismissal(); // a genuinely new label — worth reopening the panel even if it was closed
  renderTagPanel(deleteTag, toggleTagFilter, exportLabel);
}

export async function deleteTag(e, name) {
  e.stopPropagation();
  const items = tagStore.get(name);
  if (!confirm(`Remove tag "${name}" and untag ${items.length} items?`)) return;
  if (!requireLabelActionReady()) return;

  try {
    await api.tenantLabelsDelete(name, tenancyManager.token);
  } catch (err) {
    showToast(err?.message || 'Could not remove this label', { type: 'error' });
    return;
  }

  items.forEach(item => {
    const card = document.querySelector(`.card[data-uid="${item.id}"]`);
    if (!card) return;
    card.classList.remove('tagged');
    const badge = card.querySelector('.card-tag-badge');
    if (badge) badge.style.display = 'none';
  });
  tagStore.remove(name);
  if (getActiveTagFilter() === name) clearTagFilter();
  renderTagPanel(deleteTag, toggleTagFilter, exportLabel);
}

// Clicking a tag chip filters the results grid down to just that tag's
// items (the chip's tooltip has always promised this); clicking the active
// chip again restores whatever search results were showing before.
export function toggleTagFilter(name) {
  if (getActiveTagFilter() === name) {
    clearTagFilter();
    renderTagPanel(deleteTag, toggleTagFilter, exportLabel);
    log('tag filter cleared', 'ok');
    return;
  }

  const items = tagStore.get(name).map(item => ({
    ...item,
    // Stored items key off the scoped uid (dataset_id::raw-id) so tagging
    // can tell cards apart across datasets — but renderGrid derives its own
    // uid as `${dataset_id}::${id}`, so it needs the *raw* id back here or
    // it'll double-prefix it and every lookup keyed on uid will miss.
    id: item.dataset_id && item.id.startsWith(`${item.dataset_id}::`)
      ? item.id.slice(item.dataset_id.length + 2)
      : item.id,
  }));
  showTagFilter(name, items);
  renderTagPanel(deleteTag, toggleTagFilter, exportLabel);
  el('results-count').textContent = `${items.length} tagged`;
  log(`filtered to tag "${name}" (${items.length})`, 'ok');
}

/** Downloads just this one label's items as their own JSON file — the
 * counterpart to the old global "Export JSON" button (which dumped every
 * label into one file at once; removed — see tag-panel.js/labels.js,
 * which now each have their own per-label export affordance instead).
 * Takes `(e, name)` the same shape deleteTag above does — both live
 * next to a chip/card whose own click already means something else
 * (filter/open), so this stops that click from also firing. Exports
 * exactly what tagStore.get(name) has right now, regardless of whether
 * any of those same items also carry other labels — this label's own
 * membership is the only thing that matters for its own export. */
export function exportLabel(e, name) {
  e.stopPropagation();
  const items = tagStore.get(name);
  const blob = new Blob([JSON.stringify({ name, items }, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `usv_label_${slugifyLabelName(name)}_${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
  log(`label "${name}" exported to JSON (${items.length} item${items.length === 1 ? '' : 's'})`, 'ok');
}

// Label names are free-text (see requireNonEmptyText's own limit above) —
// this only needs to produce a readable, filesystem-safe filename, not a
// reversible encoding, so anything outside [a-z0-9-] just collapses to a
// single "-" rather than being percent-escaped or dropped.
function slugifyLabelName(name) {
  return name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'label';
}
/* ── bulk Move / Delete (DRIVE_LABELS_SELECTION_PLAN.md Issue 4) ─────────
 * Both require a signed-in tenant with Drive connected — same gate the
 * per-item lightbox ("Move to Documents") / doc-viewer ("Move to
 * Photos") buttons already use, and the one selection-provider.js's
 * updateTray() already hides these two buttons behind. The check here
 * is a defensive second layer (a stale render, a devtools-triggered
 * click) — the backend enforces it regardless via
 * dependencies.get_user_drive_storage on every route these call. */
function requireBulkActionReady() {
  if (tenancyManager.isSignedIn && driveManager.isConnected) return true;
  showToast('Sign in and connect Google Drive first', { type: 'error' });
  return false;
}

function selectedItems() {
  return selectionStore.ids
    .map(uid => ({ uid, hit: getCard(uid) }))
    .filter(({ hit }) => Boolean(hit));
}

// A DocHit always carries a truthy doc_type ('pdf', 'docx', ...); a
// photo/video Hit never does (renderGrid never sets it) — same
// discriminator applyTag's own doc_type comment above already relies on.
function isDocItem({ hit }) { return Boolean(hit.doc_type); }

/** Bulk "Move". Loops the exact same per-item calls the lightbox/
 * doc-viewer Move buttons already make (lbMoveToDocument/dvMoveToPhoto)
 * — no new bulk-move backend endpoint, per DRIVE_LABELS_SELECTION_PLAN.md
 * Issue 4 step 1's own note that one isn't strictly required yet, since
 * this isn't the hundreds-of-items-at-once case that would justify one.
 *
 * Each item moves in whichever direction it belongs: a photo always
 * goes to Documents; a document only goes back to Photos if
 * `source_type === "photo"` (it actually came from a photo — see
 * DocumentPhotoRouter.convert/revert_to_photo) — a real uploaded
 * PDF/DOCX/etc. has nowhere to move to and is counted as a failure
 * alongside any genuine per-item error, rather than silently skipped,
 * so a mixed selection's summary stays honest about what didn't move
 * and why. This resolves Issue 4 step 4's "single button vs. two"
 * question in favor of one button that just does the right thing per
 * item — simpler than re-deriving the button's own label/state from
 * whatever's currently selected. */
export async function bulkMove() {
  if (selectionStore.size === 0) return;
  if (!requireBulkActionReady()) return;

  const items = selectedItems();
  if (!items.length) return;

  const moveBtn = el('bulk-move-btn');
  if (moveBtn) { moveBtn.disabled = true; moveBtn.textContent = 'Moving…'; }

  let moved = 0;
  const failed = [];
  for (const { uid, hit } of items) {
    try {
      if (!isDocItem({ hit })) {
        await api.tenantReclassifyPhotoToDocument(hit.id, tenancyManager.token);
      } else if (hit.source_type === 'photo') {
        await api.tenantReclassifyDocumentToPhoto(hit.file_id, tenancyManager.token);
      } else {
        failed.push({ uid, filename: hit.filename, error: 'not a converted photo — nothing to move it back to' });
        continue;
      }
      document.querySelector(`.card[data-uid="${CSS.escape(uid)}"]`)?.remove();
      moved++;
    } catch (err) {
      failed.push({ uid, filename: hit.filename, error: err?.message || 'failed' });
    }
  }

  clearSelection();
  if (moveBtn) { moveBtn.disabled = false; moveBtn.textContent = 'Move'; }

  if (!failed.length) {
    showToast(`Moved ${moved} item${moved === 1 ? '' : 's'}`, { type: 'success' });
  } else if (moved === 0) {
    showToast(`Could not move ${failed.length} item${failed.length === 1 ? '' : 's'}`, { type: 'error' });
  } else {
    showToast(`Moved ${moved}, ${failed.length} could not be moved`, { type: 'error' });
  }
}

/** Bulk "Delete" — index-only (see admin_controller.bulk_delete_photos/
 * bulk_delete_documents): removes each item from this app's index, never
 * touches the underlying file in the tenant's own Drive. Splits the
 * current selection into photo ids and document ids and sends each
 * batch as one request — unlike Move above, POST /tenant-storage/
 * images|documents/delete are real bulk endpoints, so this doesn't loop
 * per item. Never all-or-nothing: a bad id in either batch comes back
 * in that response's own `failed` list, everything else in the same
 * batch still gets removed. */
export async function bulkDelete() {
  if (selectionStore.size === 0) return;
  if (!requireBulkActionReady()) return;

  const items = selectedItems();
  if (!items.length) return;
  if (!confirm(
    `Delete ${items.length} item${items.length === 1 ? '' : 's'}? `
    + `This only removes ${items.length === 1 ? 'it' : 'them'} from your library here — `
    + `the original file${items.length === 1 ? '' : 's'} stay in your Drive.`
  )) return;

  const photoItems = items.filter(item => !isDocItem(item));
  const docItems = items.filter(isDocItem);

  const deleteBtn = el('bulk-delete-btn');
  if (deleteBtn) { deleteBtn.disabled = true; deleteBtn.textContent = 'Deleting…'; }

  let deleted = 0;
  const failedFileIds = new Set();
  try {
    if (photoItems.length) {
      const { deleted: d = [], failed: f = [] } = await api.tenantBulkDeleteImages(
        photoItems.map(({ hit }) => hit.id), tenancyManager.token,
      );
      deleted += d.length;
      f.forEach(({ file_id }) => failedFileIds.add(file_id));
    }
    if (docItems.length) {
      const { deleted: d = [], failed: f = [] } = await api.tenantBulkDeleteDocuments(
        docItems.map(({ hit }) => hit.file_id), tenancyManager.token,
      );
      deleted += d.length;
      f.forEach(({ file_id }) => failedFileIds.add(file_id));
    }
  } catch (err) {
    showToast(err?.message || 'Could not delete the selected items', { type: 'error' });
    if (deleteBtn) { deleteBtn.disabled = false; deleteBtn.textContent = 'Delete'; }
    return;
  }

  items.forEach(({ uid, hit }) => {
    const fileId = isDocItem({ hit }) ? hit.file_id : hit.id;
    if (!failedFileIds.has(fileId)) document.querySelector(`.card[data-uid="${CSS.escape(uid)}"]`)?.remove();
  });

  clearSelection();
  if (deleteBtn) { deleteBtn.disabled = false; deleteBtn.textContent = 'Delete'; }

  if (failedFileIds.size === 0) {
    log(`deleted ${deleted} item${deleted === 1 ? '' : 's'}`, 'ok');
    showToast(`Deleted ${deleted} item${deleted === 1 ? '' : 's'}`, { type: 'success' });
  } else if (deleted === 0) {
    showToast(`Could not delete ${failedFileIds.size} item${failedFileIds.size === 1 ? '' : 's'}`, { type: 'error' });
  } else {
    showToast(`Deleted ${deleted}, ${failedFileIds.size} could not be deleted`, { type: 'error' });
  }
}

/* ── edit panel (the pencil in the selection tray) ───────────────────────
 * Label, rotate, move and delete live in a panel that slides in from the
 * right; the tray itself only shows the count, Clear and the pencil. */
let panelHideTimer = null;

export function openEditPanel() {
  if (selectionStore.size === 0) return;
  const panel = el('edit-panel');
  if (!panel) return;
  clearTimeout(panelHideTimer);
  panel.hidden = false;                 // `hidden` keeps it out of the page even before any stylesheet loads
  void panel.offsetWidth;               // let the browser place it off-screen first, so it slides in
  panel.classList.add('open');
  panel.setAttribute('aria-hidden', 'false');
}

export function closeEditPanel() {
  const panel = el('edit-panel');
  if (!panel) return;
  panel.classList.remove('open');
  panel.setAttribute('aria-hidden', 'true');
  clearTimeout(panelHideTimer);
  panelHideTimer = setTimeout(() => { if (!panel.classList.contains('open')) panel.hidden = true; }, 300);
}

// Esc handling lives in app.js's global key handler (first Esc closes this
// panel, the next clears the selection).

/** Turn the selected photos: degrees is 90 (right), -90 (left) or 180.
 * Saved with each photo in this app — the original files are untouched.
 * Documents in the selection are ignored. */
export async function bulkRotate(degrees) {
  if (selectionStore.size === 0) return;
  if (tenancyManager.isGuest) { showToast('Not available in the demo', { type: 'error' }); return; }
  if (!tenancyManager.isSignedIn) { showToast('Sign in to rotate photos', { type: 'error' }); return; }
  const photos = selectedItems().filter((item) => !isDocItem(item));
  if (!photos.length) { showToast('Select a photo to rotate', { type: 'error' }); return; }

  const buttons = ['bulk-rotate-left-btn', 'bulk-rotate-right-btn'].map(el);
  buttons.forEach((b) => { if (b) b.disabled = true; });
  try {
    const { rotations = {} } = await api.tenantRotateImages(photos.map(({ hit }) => hit.id), degrees, tenancyManager.token);
    for (const { uid, hit } of photos) {
      if (hit.id in rotations) {
        hit.rotation = rotations[hit.id];
        refreshThumbRotation(uid);
      }
    }
    log(`rotated ${photos.length} photo${photos.length === 1 ? '' : 's'}`, 'ok');
  } catch (err) {
    showToast(err?.message || 'Could not rotate the selected photos', { type: 'error' });
  } finally {
    buttons.forEach((b) => { if (b) b.disabled = false; });
  }
}
