'use strict';

/* ============================================================================
 * doc-folder-grid.js — renderDocFolderGrid: DOM builder for the top-level
 * "Documents" browse view (one cover card per folder_name in the document
 * library). Renders into the same #grid container search results use — the
 * same pattern components/album-grid.js follows for photo albums.
 *
 * Documents have no natural cover photo, so the card shows a type icon
 * instead of a thumbnail — everything else (name/meta/dataset badge/click
 * handling) mirrors album-grid.js exactly.
 *
 * Opening a folder is handled by the caller (features/documents/documents.js);
 * this file only builds DOM and reports which (dataset_id, folder_name) was
 * clicked.
 * ========================================================================== */
import { el, escapeHtml, scopedId, makeFocusable, withGridTransition } from '../lib/ui-helpers.js';
import { datasetManager } from '../providers/dataset-provider.js';

const DOC_ICONS = { pdf: '📄', docx: '📝', doc: '📝', pptx: '📊', ppt: '📊', xlsx: '📗', xls: '📗', txt: '📃', md: '📋', csv: '📊', jpg: '🖼️', jpeg: '🖼️', png: '🖼️', webp: '🖼️', bmp: '🖼️', tif: '🖼️', tiff: '🖼️' };

export function renderDocFolderGrid(folders, onOpen) {
  withGridTransition(() => {
    const grid = el('grid');
    grid.classList.remove('doc-mode');
    grid.innerHTML = '';

    if (!folders.length) {
      grid.innerHTML = '<div class="state-empty">No document folders found — index some folders first</div>';
      return;
    }

    // folder_name is only unique *within* a dataset (mirrors AlbumSummary — see
    // backend/models.py), so DOM keys are scoped by dataset_id and the badge
    // only shows once it'd actually be ambiguous which dataset a folder belongs to.
    const showDatasetBadge = datasetManager.activeIds.length > 1;

    folders.forEach(({ dataset_id, folder_name, year, count, doc_types = [] }, i) => {
      const uid = scopedId(dataset_id, folder_name);
      const icon = DOC_ICONS[doc_types[0]] || '📄';

      const card = document.createElement('div');
      card.className = 'card album-cover-card';
      card.dataset.uid = uid;
      // Matches components/grid-view.js's staggerDelay/album-grid.js — see
      // grid-view.js's comment for why.
      card.style.animationDelay = `${(i % 6) * .12}s`;
      card.title = `Open "${folder_name}"`;
      card.onclick = () => onOpen(folder_name, dataset_id);
      makeFocusable(card);

      const datasetBadge = showDatasetBadge
        ? `<div class="card-dataset" title="From dataset \u201c${escapeHtml(dataset_id)}\u201d">${escapeHtml(dataset_id)}</div>` : '';

      card.innerHTML = `
        <div class="thumb-ph doc-folder-icon">${icon}</div>
        <div class="card-body">
          <div class="card-name" title="${escapeHtml(folder_name)}">${escapeHtml(folder_name)}</div>
          <div class="card-meta">${escapeHtml(year || '')} · ${Number(count) || 0} document${count === 1 ? '' : 's'}</div>
          ${datasetBadge}
        </div>`;

      grid.appendChild(card);
    });
  });
}
