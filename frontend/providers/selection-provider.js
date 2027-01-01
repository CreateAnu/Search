'use strict';

/* ============================================================================
 * selection-provider.js — the "which cards are checked, and what ad-hoc tags
 * exist" state. Owns the SelectionStore/TagStore class definitions (moved
 * here from the old state.js) and the app's single selectionStore/tagStore
 * instances, so nothing else in the app can reach in and mutate them
 * directly.
 *
 * This is state only: applying/deleting/exporting a tag is a *flow*
 * (features/selection/selection.js) and drawing the tag panel is a
 * *component* (components/tag-panel.js). Both read this provider.
 * ========================================================================== */
import { requireNonEmptyText, api } from '../lib/api-client.js';
import { el, getCard } from '../lib/ui-helpers.js';
import { tenancyManager } from './tenancy-provider.js';
import { driveManager } from './drive-provider.js';

/* ── SelectionStore ──────────────────────────────────────────────────────
 * Wraps the set of selected card ids. Nothing outside this class can mutate
 * the underlying Set directly — `.ids` hands back a copy, not a reference. */
export class SelectionStore {
  #ids = new Set();
  #onChange;
  constructor(onChange) { this.#onChange = typeof onChange === 'function' ? onChange : () => {}; }

  has(id)   { return this.#ids.has(id); }
  get size() { return this.#ids.size; }
  get ids() { return [...this.#ids]; }

  toggle(id) {
    this.#ids.has(id) ? this.#ids.delete(id) : this.#ids.add(id);
    this.#onChange(this);
  }
  clear() {
    if (this.#ids.size === 0) return;
    this.#ids.clear();
    this.#onChange(this);
  }
}

/* ── TagStore ────────────────────────────────────────────────────────────
 * Tag names are user-typed text, so they're validated the same way any
 * other input would be. Stored items are frozen so a later render pass
 * can't accidentally corrupt the tag's own record of what it contains.
 *
 * This is a local cache in front of the labels API
 * (DRIVE_LABELS_SELECTION_PLAN.md Issue 3, backend/services/labels_store.py)
 * — add()/remove() below only ever touch that cache; they're called by
 * features/selection/selection.js's applyTag/deleteTag *after* the
 * corresponding backend call has already succeeded, never before, so the
 * cache never claims a label exists (or is gone) that the server doesn't
 * actually agree with. hydrate() below is the other direction: pulling
 * the server's own state of the world into this cache, wholesale. */
export class TagStore {
  #tags = new Map(); // name -> item[]
  #maxNameLength;

  constructor(maxNameLength = 80) { this.#maxNameLength = maxNameLength; }

  get maxNameLength() { return this.#maxNameLength; }

  add(rawName, items) {
    const name = requireNonEmptyText(rawName, 'tag name', this.#maxNameLength);
    const existing = this.#tags.get(name) || [];
    const newItems = items
      .filter(item => !existing.some(x => x.id === item.id))
      .map(item => Object.freeze({ ...item }));
    this.#tags.set(name, [...existing, ...newItems]);
    return name;
  }
  remove(name)      { this.#tags.delete(name); }
  get(name)         { return this.#tags.get(name) || []; }
  entries()         { return [...this.#tags.entries()]; }
  isEmpty()         { return this.#tags.size === 0; }
  clear()           { this.#tags.clear(); }
  toJSON()          { return Object.fromEntries(this.#tags); }

  findTagFor(uid) {
    const entry = [...this.#tags].find(([, items]) => items.some(x => x.id === uid));
    return entry?.[0] ?? null;
  }

  /** Replaces the local cache with whatever this tenant's labels
   * actually are on the server — called once at boot right after
   * sign-in resolves (features/profile/profile.js's initProfile) and
   * again whenever the Labels browse view opens
   * (features/labels/labels.js's loadLabels), so a label saved in
   * another tab/session shows up here without a full page reload. A
   * signed-out caller (no token) just clears the cache — labels aren't
   * visible at all without a session, the same "sign-in only, no
   * Drive-connected requirement" gate backend/services/labels_store.py
   * documents on the backend side. Best-effort: a failed fetch (offline,
   * a transient 5xx) leaves the cache as whatever it already was rather
   * than wiping it, same reasoning as tenancy-provider.js's
   * restoreSession(). */
  async hydrate(token) {
    if (!token) { this.#tags.clear(); return; }
    let labels;
    try {
      // A bare array ([{name, count}, ...]) — see
      // ApiClient.tenantLabelsList's own comment on why this isn't
      // destructured as { labels }.
      labels = await api.tenantLabelsList(token);
    } catch {
      return; // leave the existing cache alone on a transient failure
    }
    const next = new Map();
    for (const { name } of labels || []) {
      try {
        const { items } = await api.tenantLabelsGet(name, token);
        next.set(name, (items || []).map(item => Object.freeze({ ...item })));
      } catch {
        /* one bad label shouldn't block the rest */
      }
    }
    this.#tags = next;
  }
}

function updateTray() {
  const { size: n } = selectionStore;
  el('tray').classList.toggle('visible', n > 0);
  el('tray-n').textContent = n;
  el('sel-summary').style.display = n > 0 ? '' : 'none';
  el('sel-summary').textContent = `${n} selected`;
  el('clear-sel-btn').style.display = n > 0 ? '' : 'none';
  // Move/Delete (DRIVE_LABELS_SELECTION_PLAN.md Issue 4) — same
  // signed-in-tenant-with-Drive-connected gate the per-item lightbox/
  // doc-viewer Move buttons already use (see those files' own dvShow/
  // lbShow), re-evaluated here on every selection change rather than
  // once at boot, since a tenant can sign in or connect Drive mid-session
  // without reloading the page. Both actions require both, even Delete
  // (which doesn't touch Drive directly) — this is the tray's one
  // signed-in-only, Drive-connected-only, or neither? decision, and it
  // follows Move's existing precedent rather than introducing a second,
  // looser gate just for Delete.
  const canBulkAct = tenancyManager.isSignedIn && driveManager.isConnected;
  const moveBtn = el('bulk-move-btn');
  const deleteBtn = el('bulk-delete-btn');
  if (moveBtn) moveBtn.style.display = (n > 0 && canBulkAct) ? '' : 'none';
  if (deleteBtn) deleteBtn.style.display = (n > 0 && canBulkAct) ? '' : 'none';
  const manage = el('edit-manage-section');
  if (manage) manage.style.display = (n > 0 && canBulkAct) ? '' : 'none';

  // The edit panel (partials/partial-tray.html) mirrors the selection.
  document.body.classList.toggle('selecting', n > 0);
  const panelN = el('edit-panel-n');
  if (panelN) panelN.textContent = n;
  // Rotating only makes sense for photos: documents have no picture to turn.
  const photoCount = selectionStore.ids.filter((uid) => {
    const hit = getCard(uid);
    return hit && !hit.doc_type;
  }).length;
  const canRotate = photoCount > 0 && tenancyManager.isSignedIn && !tenancyManager.isGuest;
  for (const id of ['bulk-rotate-left-btn', 'bulk-rotate-right-btn']) {
    const b = el(id);
    if (b) b.disabled = !canRotate;
  }
  const hint = el('edit-rotate-hint');
  if (hint) hint.textContent = photoCount === 0 && n > 0
    ? 'Documents can\u2019t be rotated \u2014 select a photo.'
    : 'Turns the photo in this app. The original file stays as it is.';
  if (n === 0) el('edit-panel')?.classList.remove('open');
}

export const selectionStore = new SelectionStore(updateTray);
export const tagStore = new TagStore(80);

export function toggleSelect(uid) {
  selectionStore.toggle(uid);
  document.querySelector(`.card[data-uid="${uid}"]`)?.classList.toggle('selected', selectionStore.has(uid));
}

export function clearSelection() {
  selectionStore.ids.forEach(uid => document.querySelector(`.card[data-uid="${uid}"]`)?.classList.remove('selected'));
  selectionStore.clear();
}