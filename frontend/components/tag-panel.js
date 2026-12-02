'use strict';

/* ============================================================================
 * tag-panel.js — renderTagPanel: DOM builder for the "tagged groups" panel.
 *
 * Reads the tagStore singleton directly — safe, since selection-provider.js
 * never imports this file back. But it takes the delete-tag/filter-tag/
 * export-tag actions as onDeleteTag/onFilterTag/onExportTag callbacks
 * instead of importing them from features/selection/selection.js, because
 * that's the file that calls renderTagPanel in the first place; importing
 * it back here would create a cycle.
 * ========================================================================== */
import { tagStore } from '../providers/selection-provider.js';
import { getActiveTagFilter } from '../providers/results-provider.js';
import { tenancyManager } from '../providers/tenancy-provider.js';
import { el, escapeHtml } from '../lib/ui-helpers.js';

// This panel used to have no way to close it at all — once tagStore held
// even one label it just sat there permanently, above the results, for
// the rest of the session (there was nothing here to un-set it once
// !tagStore.isEmpty() went true). `dismissed` is purely a display
// preference layered on top of that real data: closing the panel never
// touches tagStore, and this flag resets itself back to false whenever
// applyTag() (features/selection/selection.js) actually adds a *new*
// label, so dismissing it to get it out of the way doesn't also hide the
// confirmation the next time something genuinely new gets tagged. Session-
// only (a plain module variable, not persisted) — same lifetime as
// everything else in tagStore itself.
let dismissed = false;

/** Wired to the panel's own close (×) button — partial-main.html. */
export function dismissTagPanel() {
  dismissed = true;
  const panel = el('tag-panel');
  if (panel) panel.style.display = 'none';
}

/** Called from applyTag() (features/selection/selection.js) right before it
 * re-renders — a freshly-applied label is new information worth surfacing
 * even if the panel was previously closed, unlike every other
 * renderTagPanel() call-site (delete/filter-toggle), which are just
 * reflecting a change to something already visible and shouldn't force a
 * closed panel back open. */
export function resetTagPanelDismissal() { dismissed = false; }

export function renderTagPanel(onDeleteTag, onFilterTag, onExportTag) {
  const panel = el('tag-panel');
  const chips = el('tag-chips');
  if (tagStore.isEmpty()) { panel.style.display = 'none'; return; }
  if (dismissed) return; // stays closed until a new label reopens it (see resetTagPanelDismissal below) or the tag list empties out entirely (handled above)
  panel.style.display = '';
  chips.innerHTML = '';
  const activeTag = getActiveTagFilter();
  tagStore.entries().forEach(([name, items]) => {
    const chip = document.createElement('div');
    chip.className = `tag-chip${name === activeTag ? ' active' : ''}`;
    chip.title = `Filter results to "${escapeHtml(name)}"`;
    chip.innerHTML = `
      ${escapeHtml(name)}
      <span class="tc-count">${items.length}</span>
      <span class="tc-export" data-tag="${escapeHtml(name)}" title="Export this label as JSON">⭳</span>
      <span class="tc-del" data-tag="${escapeHtml(name)}">×</span>`;
    // GUEST_DEMO_MODE_PLAN.md §3.3's audit flagged tenantLabelsDelete as
    // "exists in the API client but I haven't traced its UI trigger yet"
    // — this is it. A guest can read labels (list_labels/get_label are on
    // get_tenant_or_guest_context, same section) but never delete one
    // (apply_label/delete_label depend on require_non_guest) — so this
    // glyph, unlike .tc-export just above it, needs the same lock every
    // other write control gets. It's rebuilt from scratch on every
    // renderTagPanel() call, so a one-time boot sweep (see
    // providers/guest-lock-provider.js) can never catch a copy of it
    // rendered later — checked right here instead, at the point it's
    // actually created. The click listener is simply never attached for
    // a guest, rather than attached-and-guarded inside onDeleteTag
    // itself, so this is inert on its own terms.
    const delBtn = chip.querySelector('.tc-del');
    if (tenancyManager.isGuest) {
      delBtn.classList.add('locked-in-demo', 'locked-in-demo--no-badge');
      delBtn.title = 'Not available in the demo';
    } else {
      delBtn.addEventListener('click', (e) => onDeleteTag(e, name));
    }
    if (typeof onExportTag === 'function') {
      chip.querySelector('.tc-export').addEventListener('click', (e) => onExportTag(e, name));
    }
    if (typeof onFilterTag === 'function') {
      chip.addEventListener('click', () => onFilterTag(name));
    }
    chips.appendChild(chip);
  });
}
