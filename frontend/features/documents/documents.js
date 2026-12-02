'use strict';

/* ============================================================================
 * documents.js — the "Documents" browse feature. Clicking "Documents" in the
 * sidebar shows one cover card per folder_name in the document library
 * (loadDocFolders) — mirrors features/albums/albums.js exactly, rather than
 * a flat list of every indexed file across every folder.
 *
 * Cover-grid rendering for that case is delegated to
 * components/doc-folder-grid.js. Opening a folder (openDocFolder) re-uses
 * the existing results-provider/grid-view pipeline (showResults) so
 * pagination, the doc-viewer lightbox, and downloads all keep working —
 * identical to how a "docs" search result is displayed.
 *
 * loadAllDocuments (every indexed file, flattened across every folder,
 * with no intermediate cover layer) still exists as a lower-level building
 * block, but nothing in the UI links to it directly anymore now that
 * Documents mode opens on folder covers, same as Albums.
 * ========================================================================== */
import { api } from '../../lib/api-client.js';
import { el, log, logError, setGridLoading, escapeHtml } from '../../lib/ui-helpers.js';
import { showResults, clearResults } from '../../providers/results-provider.js';
import { hidePagination } from '../../components/pagination-bar.js';
import { renderDocFolderGrid } from '../../components/doc-folder-grid.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';

export async function loadAllDocuments() {
  clearResults();
  hidePagination();
  el('results-count').textContent = '';
  setGridLoading('Loading documents…', { type: 'doc' });

  try {
    // See features/albums/albums.js's loadAlbumCovers() — same reasoning
    // for why the tenant's token has to be threaded through here.
    const { hits = [], count } = await api.getAllDocuments(tenancyManager.token);
    el('results-count').textContent = `${count} document${count === 1 ? '' : 's'}`;
    showResults(hits, 'doc');
    log(`${count} documents loaded`, 'ok');
  } catch (err) {
    logError(err, 'could not load documents');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}

export async function loadDocFolders() {
  clearResults();
  hidePagination();
  el('results-count').textContent = '';
  setGridLoading('Loading document folders…', { type: 'cover' });

  try {
    const { folders = [], count } = await api.getDocFolders(tenancyManager.token);
    renderDocFolderGrid(folders, openDocFolder);
    log(`${count} document folders loaded`, 'inf');
    setDocCountBadge(folders);
  } catch (err) {
    logError(err, 'could not load document folders');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}

/* ── sidebar count badge ("Documents (101)") ──────────────────────────────
 * UI_UX_MOTION_REDESIGN_PLAN.md §1a — the total is the sum of each
 * folder's own `count` (already returned by GET /documents, no extra
 * endpoint needed), not the number of folders itself. Written directly
 * from whatever folders array is already in hand (loadDocFolders above,
 * or refreshNavDocCount below) rather than re-fetching. */
function setDocCountBadge(folders) {
  const badge = el('nav-documents-count');
  if (!badge) return;
  const total = folders.reduce((sum, f) => sum + (Number(f.count) || 0), 0);
  badge.textContent = total ? String(total) : '';
}

/** Boot-time badge population (app.js) — Documents mode is very likely
 * not the first thing a visitor opens, so the badge shouldn't sit empty
 * until they happen to click it. Uses the same GET /documents endpoint
 * loadDocFolders already does; a failure here (not signed in, offline)
 * just leaves the badge blank rather than surfacing an error the person
 * never asked to see. */
export async function refreshNavDocCount() {
  try {
    const { folders = [] } = await api.getDocFolders(tenancyManager.token);
    setDocCountBadge(folders);
  } catch { /* leave the badge blank — see comment above */ }
}

export async function openDocFolder(folderName, datasetId) {
  setGridLoading(`Loading "${folderName}"…`, { type: 'doc' });
  try {
    const { count, hits } = await api.getDocFolderFiles(folderName, datasetId, tenancyManager.token);
    el('results-count').textContent = `${count} document${count === 1 ? '' : 's'} in "${folderName}"`;
    showResults(hits, 'doc');
    log(`${count} documents in folder "${folderName}"`, 'ok');
  } catch (err) {
    logError(err, 'could not load folder documents');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}
