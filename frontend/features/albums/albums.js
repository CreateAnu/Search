'use strict';

/* ============================================================================
 * albums.js — the "Albums" feature: load the cover grid for every
 * folder_name/event in the active dataset, and open one to browse its
 * photos.
 *
 * Cover-grid rendering is delegated to components/album-grid.js. Opening an
 * album re-uses the existing results-provider/grid-view pipeline (showResults)
 * so pagination, the lightbox, and selection/tagging all keep working on
 * album photos with zero extra code.
 * ========================================================================== */
import { api } from '../../lib/api-client.js';
import { el, log, logError, setGridLoading, escapeHtml } from '../../lib/ui-helpers.js';
import { showResults, clearResults } from '../../providers/results-provider.js';
import { hidePagination } from '../../components/pagination-bar.js';
import { renderAlbumCoverGrid } from '../../components/album-grid.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';

export async function loadAlbumCovers() {
  clearResults();
  hidePagination();
  el('results-count').textContent = '';
  setGridLoading('Loading albums…', { type: 'cover' });

  try {
    // tenancyManager.token scopes this to the signed-in tenant's own
    // dataset (see backend/controllers/album_controller.py) — omitting it
    // falls back to whatever's globally "active" on the server, which is
    // shared across every signed-in tenant.
    const { albums = [], count } = await api.getAlbums(tenancyManager.token);
    renderAlbumCoverGrid(albums, openAlbum);
    log(`${count} albums loaded`, 'inf');
    setAlbumCountBadge(albums);
  } catch (err) {
    logError(err, 'could not load albums');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}

/* ── sidebar count badge ──────────────────────────────────────────────────
 * UI_UX_MOTION_REDESIGN_PLAN.md §1a. Unlike Documents, an AlbumSummary
 * (see backend/models.py) carries no per-album photo count, only
 * dataset_id/folder_name/cover_filepath — getting a true "photos in every
 * album" total would mean a separate fetch per album, not worth it just
 * for a sidebar badge. Shows the number of albums instead, which is both
 * honest and immediately available from the response already in hand. */
function setAlbumCountBadge(albums) {
  const badge = el('nav-albums-count');
  if (!badge) return;
  badge.textContent = albums.length ? String(albums.length) : '';
}

/** Boot-time badge population (app.js) — see documents.js's
 * refreshNavDocCount for the same reasoning. */
export async function refreshNavAlbumCount() {
  try {
    const { albums = [] } = await api.getAlbums(tenancyManager.token);
    setAlbumCountBadge(albums);
  } catch { /* leave the badge blank */ }
}

export async function openAlbum(folderName, datasetId) {
  setGridLoading(`Loading "${folderName}"…`);
  try {
    const { count, hits } = await api.getAlbumPhotos(folderName, datasetId, tenancyManager.token);
    el('results-count').textContent = `${count} photos in "${folderName}"`;
    showResults(hits, 'image');
    log(`${count} photos in album "${folderName}"`, 'ok');
  } catch (err) {
    logError(err, 'could not load album photos');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}
