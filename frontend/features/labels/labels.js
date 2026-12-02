'use strict';

/* ============================================================================
 * labels.js — the "Labels" browse mode (DRIVE_LABELS_SELECTION_PLAN.md
 * Issue 3 step 3): one cover card per label the signed-in tenant has
 * saved (name + item count), same look as doc-folder-grid.js's document
 * folder covers. Opening a label reuses the exact same path a tag-panel
 * chip already opens through — showTagFilter/renderMixedGrid via
 * features/selection/selection.js's toggleTagFilter — this file only
 * owns the top-level list, not how a label's contents get rendered.
 * ========================================================================== */
import { el, escapeHtml, logError, makeFocusable } from '../../lib/ui-helpers.js';
import { tagStore } from '../../providers/selection-provider.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';
import { getActiveTagFilter } from '../../providers/results-provider.js';
import { toggleTagFilter, exportLabel } from '../selection/selection.js';

/** Re-hydrates tagStore from the backend (so a label saved in another tab
 * or session shows up here without a full page reload — see
 * TagStore.hydrate's own comment) and renders the cover-card list into
 * #grid, the same container renderGrid/renderDocGrid/renderMixedGrid and
 * doc-folder-grid.js's own renderDocFolderGrid all share, so Labels is
 * its own mode/nav button the same way Albums and Documents are (see
 * providers/mode-provider.js). */
export async function loadLabels() {
  const grid = el('grid');
  grid.classList.remove('doc-mode');

  // Sign-in only, no Drive-connected requirement — see
  // backend/services/labels_store.py's own scoping comment. Not signed
  // in means there's nothing to fetch (labels aren't visible without a
  // session at all), so this skips straight to the empty state rather
  // than showing a loading flash for a request that would just 503/401.
  if (!tenancyManager.isSignedIn) {
    grid.innerHTML = '<div class="state-empty">Sign in to see your saved labels</div>';
    return;
  }

  grid.innerHTML = '<div class="state-empty">Loading your labels…</div>';
  try {
    await tagStore.hydrate(tenancyManager.token);
  } catch (err) {
    logError(err, 'could not load labels');
  }
  renderLabelCovers();
  renderLabelSidebar();
  refreshNavLabelCount();
}

/* ── sidebar count badge ──────────────────────────────────────────────────
 * UI_UX_MOTION_REDESIGN_PLAN.md §1a. tagStore is already hydrated by the
 * time this is called (loadLabels above, or a fresh hydrate() below for
 * the boot-time case) — no extra network call needed either way. */
export async function refreshNavLabelCount() {
  const badge = el('nav-labels-count');
  if (!badge) return;
  // Boot-time call (app.js): tagStore may not be hydrated yet if the
  // person hasn't opened Labels mode this session, and labels are only
  // meaningful for a signed-in tenant (see this file's own header
  // comment) — skip silently rather than showing a stale/empty badge.
  if (!tenancyManager.isSignedIn) return;
  if (!tagStore.entries().length) {
    try { await tagStore.hydrate(tenancyManager.token); } catch { return; }
  }
  const count = tagStore.entries().length;
  badge.textContent = count ? String(count) : '';
}

/** Sidebar sub-list under the Labels nav row (partial-sidebar.html's
 * #sidebar-labels-sublist) — the checkbox-style counterpart to the
 * cover-card grid above, same tagStore.entries() data, same
 * toggleTagFilter() destination a card click already goes through.
 * Re-run after every tagStore.hydrate() (so it starts in sync the
 * moment Labels mode loads) and after every click in the list itself
 * (so its own checkbox mark reflects whichever tag is now the active
 * filter — see the click handler below). mode-provider.js's setMode()
 * is what shows/hides this list's [hidden] attribute on mode switches;
 * this function only ever fills its contents. */
export function renderLabelSidebar() {
  const list = el('sidebar-labels-sublist');
  if (!list) return;

  if (!tenancyManager.isSignedIn) {
    list.innerHTML = '<div class="sidebar-sublist-empty">Sign in to see labels</div>';
    return;
  }

  const entries = tagStore.entries();
  if (!entries.length) {
    list.innerHTML = '<div class="sidebar-sublist-empty">No labels yet</div>';
    return;
  }

  const active = getActiveTagFilter();
  list.innerHTML = '';
  entries.forEach(([name]) => {
    const btn = document.createElement('button');
    btn.className = 'sidebar-sub-btn' + (name === active ? ' active' : '');
    btn.title = `Filter to "${name}"`;
    btn.innerHTML = `
      <span class="sidebar-nav-check" aria-hidden="true"></span>
      <span class="sidebar-sub-label" title="${escapeHtml(name)}">${escapeHtml(name)}</span>`;
    btn.onclick = () => {
      toggleTagFilter(name);
      renderLabelSidebar(); // repaint so the checkbox mark follows the (single) active filter
    };
    list.appendChild(btn);
  });
}

function renderLabelCovers() {
  const grid = el('grid');
  grid.classList.remove('doc-mode');
  grid.innerHTML = '';

  const entries = tagStore.entries();
  if (!entries.length) {
    grid.innerHTML = '<div class="state-empty">No labels yet — select some items and use "Apply tag" to create one</div>';
    return;
  }

  entries.forEach(([name, items]) => {
    const card = document.createElement('div');
    card.className = 'card album-cover-card';
    card.title = `Open "${name}"`;
    card.onclick = () => { toggleTagFilter(name); renderLabelSidebar(); };
    makeFocusable(card);

    card.innerHTML = `
      <div class="thumb-ph doc-folder-icon">\uD83C\uDFF7\uFE0F</div>
      <button class="label-export-btn" title="Export this label as JSON">⭳</button>
      <div class="card-body">
        <div class="card-name" title="${escapeHtml(name)}">${escapeHtml(name)}</div>
        <div class="card-meta">${items.length} item${items.length === 1 ? '' : 's'}</div>
      </div>`;
    card.querySelector('.label-export-btn').addEventListener('click', (e) => exportLabel(e, name));

    grid.appendChild(card);
  });
}
