'use strict';

/* ============================================================================
 * dataset-list.js — renderDatasetList: DOM builder for the dataset-manager
 * modal's list of datasets and the merge-selection summary.
 *
 * Reads the dataset-provider's datasetManager singleton directly — safe,
 * since dataset-provider.js never imports this file. But it takes the
 * "toggle active" action as an onToggleActive callback instead of importing
 * toggleActiveDataset from features/datasets/datasets.js, because that's the
 * file that calls renderDatasetList in the first place; importing it back
 * here would create a cycle.
 * ========================================================================== */
import { datasetManager } from '../providers/dataset-provider.js';
import { el, escapeHtml } from '../lib/ui-helpers.js';

export function renderDatasetList(onToggleActive) {
  const list = el('ds-list');
  if (!list) return;
  const { datasets, mergeSelection } = datasetManager;
  if (!datasets.length) {
    list.innerHTML = '<div class="ds-empty">No datasets found yet — index a folder to create one.</div>';
    updateMergeControls();
    return;
  }

  list.innerHTML = '';
  datasets.forEach(({ dataset_id, merged_from, image_count, doc_count }) => {
    const isActive = datasetManager.isActive(dataset_id);
    const isChecked = mergeSelection.includes(dataset_id);

    // Clicking the row toggles the dataset in/out of the active *browsing*
    // set (several can be active at once); the checkbox is a separate,
    // smaller target for building a merge selection, so it stops
    // propagation rather than also toggling active membership.
    const card = document.createElement('div');
    card.className = `ds-card${isActive ? ' active' : ''}`;
    card.onclick = () => onToggleActive(dataset_id);

    const mergedNote = merged_from?.length
      ? `<span class="ds-merged"> · merged from ${merged_from.map(escapeHtml).join(', ')}</span>` : '';

    card.innerHTML = `
      <div class="ds-card-check${isChecked ? ' checked' : ''}" title="Select to merge">
        <svg width="10" height="10" fill="none" stroke="#fff" stroke-width="2.5" viewBox="0 0 12 12"><polyline points="2,6 5,9 10,3"/></svg>
      </div>
      <div class="ds-card-main">
        <div class="ds-card-id">${escapeHtml(dataset_id)} ${isActive ? '<span class="ds-active-tag">active</span>' : ''}</div>
        <div class="ds-card-meta">${Number(image_count) || 0} images · ${Number(doc_count) || 0} docs${mergedNote}</div>
      </div>`;
    card.querySelector('.ds-card-check').addEventListener('click', (e) => {
      e.stopPropagation();
      datasetManager.toggleMergeSelection(dataset_id);
      renderDatasetList(onToggleActive);
    });
    list.appendChild(card);
  });

  updateMergeControls();
}

function updateMergeControls() {
  const { mergeSelection: selection } = datasetManager;
  const bar = el('ds-merge-bar');
  if (selection.length < 2) {
    bar.classList.remove('visible');
    return;
  }
  el('ds-merge-selected').innerHTML = `<strong>${selection.length}</strong> selected: ${selection.map(escapeHtml).join(', ')}`;
  bar.classList.add('visible');
}

