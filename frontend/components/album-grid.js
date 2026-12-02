'use strict';

/* ============================================================================
 * album-grid.js — renderAlbumCoverGrid: DOM builder for the top-level
 * "Albums" view (one cover card per folder_name/event). Renders into the
 * same #grid container search results use, the same way renderDocGrid does
 * for documents — so there's exactly one results area in the page, not a
 * parallel one just for albums.
 *
 * Opening an album is handled by the caller (features/albums/albums.js);
 * this file only builds DOM and reports which (dataset_id, folder_name)
 * was clicked.
 * ========================================================================== */
import { api } from '../lib/api-client.js';
import { el, escapeHtml, scopedId, makeFocusable, revealThumb, withGridTransition } from '../lib/ui-helpers.js';
import { tenancyManager } from '../providers/tenancy-provider.js';

export function renderAlbumCoverGrid(albums, onOpen) {
  withGridTransition(() => {
    const grid = el('grid');
    grid.classList.remove('doc-mode');
    grid.innerHTML = '';

    if (!albums.length) {
      grid.innerHTML = '<div class="state-empty">No albums found — index some folders first</div>';
      return;
    }

    // folder_name is only unique *within* a dataset (see backend/models.py —
    // two datasets can each have a "Diwali 2015" album), so DOM keys are
    // scoped by dataset_id to keep two same-named albums from colliding.
    albums.forEach(({ dataset_id, folder_name, cover_filepath }, i) => {
      const uid = scopedId(dataset_id, folder_name);
      const card = document.createElement('div');
      card.className = 'card album-cover-card';
      // Matches components/grid-view.js's staggerDelay — see that file's
      // comment. Duplicated rather than imported for one line, same
      // trade-off this codebase already makes elsewhere for small shared
      // constants (see grid-view.js's own note on IMAGE_DOC_TYPES).
      card.style.animationDelay = `${(i % 6) * .12}s`;
      card.title = `Open "${folder_name}"`;
      card.onclick = () => onOpen(folder_name, dataset_id);
      makeFocusable(card);

      card.innerHTML = `
        <div class="thumb-ph" id="album-ph-${escapeHtml(uid)}">loading</div>
        <div class="card-body">
          <div class="card-name" title="${escapeHtml(folder_name)}">${escapeHtml(folder_name)}</div>
        </div>`;

      grid.appendChild(card);
      if (cover_filepath) loadCoverThumb(cover_filepath, uid);
    });
  });
}

async function loadCoverThumb(filepath, uid) {
  try {
    // /thumb now requires a signed-in tenant (see backend/routes/
    // media_routes.py's require_tenant_context) — same reasoning as
    // features/albums/albums.js's loadAlbumCovers() needing the token.
    const { data } = await api.getThumb(filepath, tenancyManager.token);
    if (!data) { markCoverEmpty(uid); return; }
    const ph = el(`album-ph-${uid}`);
    if (!ph) return;
    const img = document.createElement('img');
    img.className = 'thumb';
    img.src = data;
    img.alt = '';
    revealThumb(ph, img);
  } catch {
    /* a missing cover thumbnail isn't fatal — fall back to the empty state */
    markCoverEmpty(uid);
  }
}

function markCoverEmpty(uid) {
  const ph = el(`album-ph-${uid}`);
  if (ph) { ph.textContent = '?'; ph.classList.add('thumb-empty'); }
}

