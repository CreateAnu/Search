'use strict';

/* ============================================================================
 * datasets.js — the dataset-manager modal: listing datasets, toggling which
 * ones are active on the server (one or many at once), merging, and
 * cleaning up on-screen state whenever the active set changes (since
 * everything shown is scoped to it).
 *
 * The datasetManager singleton lives in providers/dataset-provider.js; the
 * list rendering lives in components/dataset-list.js.
 * ========================================================================== */
import { el, log, logError, emptyStateHeroMarkup, escapeHtml } from '../../lib/ui-helpers.js';
import { datasetManager } from '../../providers/dataset-provider.js';
import { renderDatasetList } from '../../components/dataset-list.js';
import { clearSelection } from '../../providers/selection-provider.js';
import { renderTagPanel } from '../../components/tag-panel.js';
import { deleteTag, toggleTagFilter } from '../selection/selection.js';
import { clearTagFilter } from '../../providers/results-provider.js';

export function openDatasetModal() {
  el('ds-overlay').classList.add('open');
  document.body.style.overflow = 'hidden';
  refreshDatasetPanel();
}
export function closeDatasetModal() {
  el('ds-overlay').classList.remove('open');
  document.body.style.overflow = '';
}
export function dsBgClick(e) { if (e.target === el('ds-overlay')) closeDatasetModal(); }

// The header chip shows a single id when one dataset is active (the common
// case) and a count when several are, since there's rarely room to spell
// out every id there — the modal is where the full active set is visible.
export function updateDatasetChip() {
  const ids = datasetManager.activeIds;
  const chip = el('dc-id');
  const wrap = el('dataset-chip');
  if (!chip) return;
  chip.textContent = ids.length > 1 ? `${ids.length} datasets` : (ids[0] || 'default');
  if (wrap) wrap.title = ids.length > 1 ? `Active: ${ids.join(', ')}` : 'Switch or manage datasets';
}

export async function refreshDatasetPanel() {
  try {
    await datasetManager.refresh();
    updateDatasetChip();
    renderDatasetList(toggleActiveDataset);
  } catch (err) {
    const list = el('ds-list');
    if (list) list.innerHTML = `<div class="ds-empty">Could not load datasets: ${escapeHtml(err.message)}</div>`;
  }
}

export async function toggleActiveDataset(datasetId) {
  try {
    const { datasets: bundles = [] } = await datasetManager.toggleActive(datasetId);
    const totalImages = bundles.reduce((sum, d) => sum + (Number(d.count) || 0), 0);
    const totalDocs   = bundles.reduce((sum, d) => sum + (Number(d.doc_count) || 0), 0);
    updateDatasetChip();
    log(`active datasets → ${datasetManager.activeIds.join(', ')} (${totalImages} images, ${totalDocs} docs)`, 'ok');
    onDatasetSwitched();
    await refreshDatasetPanel();
  } catch (err) {
    logError(err, 'could not update active datasets');
  }
}

export async function mergeSelectedDatasets() {
  const resultEl = el('ds-merge-result');
  resultEl.classList.remove('visible');
  try {
    const { value: target } = el('ds-merge-target');
    const { target_dataset_id, images_copied, docs_copied } = await datasetManager.merge(target);
    resultEl.textContent = `Merged into "${target_dataset_id}": ${images_copied} images, ${docs_copied} docs.`;
    resultEl.classList.add('visible');
    log(`merge complete → "${target_dataset_id}"`, 'ok');
    el('ds-merge-target').value = '';
    updateDatasetChip();
    onDatasetSwitched();
    await refreshDatasetPanel();
  } catch (err) {
    logError(err, 'merge failed');
  }
}

// Everything shown is scoped to whichever dataset(s) the server currently has
// active, so stale state from the previous active set needs to be cleared out.
//
// tagStore itself is NOT cleared here (DRIVE_LABELS_SELECTION_PLAN.md
// Issue 3): a label is a tenant-level concept, persisted server-side and
// spanning every dataset a tenant has, not something scoped to whichever
// dataset(s) happen to be active right now — a card's own dataset_id
// (carried inside each stored item, see TagStore.hydrate) is what keeps
// findTagFor()'s badge matching correct as the active set changes, no
// re-fetch required. Only the tag *filter view* (a client-side slice of
// whatever's on screen) needs clearing below, the same reason
// clearSelection() does.
function onDatasetSwitched() {
  clearSelection();
  clearTagFilter();
  renderTagPanel(deleteTag, toggleTagFilter);
  el('grid').innerHTML = emptyStateHeroMarkup('Search your archive to begin');
  el('results-count').textContent = '';
}

