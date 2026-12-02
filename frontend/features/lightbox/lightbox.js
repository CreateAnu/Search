'use strict';

/* ============================================================================
 * lightbox.js — the full-size image viewer overlay: which card is open,
 * stepping prev/next through the currently-visible grid, and a small
 * in-memory cache so re-opening an image already viewed this session
 * doesn't re-fetch it.
 * ========================================================================== */
import { api } from '../../lib/api-client.js';
import { el, getCard, isSafeHttpUrl, scopedId, withCardMorphTransition } from '../../lib/ui-helpers.js';
import { showToast } from '../../lib/toast.js';
import { datasetManager } from '../../providers/dataset-provider.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';
import { driveManager } from '../../providers/drive-provider.js';

let lbHits = [];
let lbIndex = 0;
const lbCache = new Map(); // filepath -> data URL

export function lbOpen(uid) {
  const cards = Array.from(document.querySelectorAll('.card[data-uid]'));
  lbHits = cards.map(c => getCard(c.dataset.uid)).filter(Boolean);
  lbIndex = Math.max(0, cards.findIndex(c => c.dataset.uid === uid));

  // Morphs from the clicked card's own thumbnail into #lb-img
  // (UI_UX_MOTION_REDESIGN_PLAN.md §2c) — falls back to a plain
  // instant open (see withCardMorphTransition) if the card that was
  // actually clicked isn't in `cards` for some reason, the browser
  // doesn't support View Transitions, or reduced motion is on.
  const sourceCard = cards[lbIndex]?.dataset.uid === uid ? cards[lbIndex] : null;
  withCardMorphTransition(sourceCard, el('lb-img'), async () => {
    el('lb-overlay').classList.add('open');
    document.body.style.overflow = 'hidden';
    await lbShow(lbIndex);
  });
}

export function lbClose() {
  el('lb-overlay').classList.remove('open');
  document.body.style.overflow = '';
}

export function lbBgClick(e) { if (e.target === el('lb-overlay')) lbClose(); }

export function lbStep(dir) {
  lbIndex = (lbIndex + dir + lbHits.length) % lbHits.length;
  lbShow(lbIndex);
}

async function lbShow(idx) {
  const hit = lbHits[idx];
  if (!hit) return;
  const { filename, folder_name, event, year, similarity, match, drive_url, filepath, dataset_id } = hit;

  el('lb-counter').textContent = `${idx + 1} / ${lbHits.length}`;
  el('lb-prev').style.display = lbHits.length > 1 ? '' : 'none';
  el('lb-next').style.display = lbHits.length > 1 ? '' : 'none';

  el('lb-meta-name').textContent = filename || '—';
  el('lb-meta-event').textContent = folder_name || event || '';
  el('lb-meta-year').textContent = year ? `📅 ${year}` : '';
  el('lb-meta-dataset').textContent = (datasetManager.activeIds.length > 1 && dataset_id) ? `🗂 ${dataset_id}` : '';

  const simEl = el('lb-meta-sim');
  if (similarity != null) {
    simEl.textContent = `${similarity}%`;
    simEl.className = `lb-meta-sim ${match ? 'match' : 'nomatch'}`;
  } else {
    simEl.textContent = '';
  }

  // drive_url is the Google Drive API's own webViewLink (see
  // backend/services/drive_storage.py) — trusted in practice, but it's
  // still data assigned straight to an href, so it goes through the same
  // scheme check any other data-driven URL would (see isSafeHttpUrl).
  const driveBtn = el('lb-drive-btn');
  if (drive_url && isSafeHttpUrl(drive_url)) { driveBtn.href = drive_url; driveBtn.style.display = ''; }
  else                                        { driveBtn.style.display = 'none'; }

  // "Move to Documents" — the manual override from
  // DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 3/6, only meaningful for a
  // signed-in tenant with Drive connected (backend/routes/
  // tenant_storage_routes.py's POST /tenant-storage/images/reclassify
  // 404s otherwise) — same gating driveManager.isConnected already does
  // elsewhere for Drive-dependent actions (see features/profile/profile.js).
  const moveBtn = el('lb-move-doc-btn');
  moveBtn.style.display = (tenancyManager.isSignedIn && driveManager.isConnected) ? '' : 'none';
  moveBtn.disabled = false;
  moveBtn.textContent = 'Move to Documents';

  const imgEl = el('lb-img');
  const spinnerEl = el('lb-spinner');
  imgEl.classList.add('loading');
  spinnerEl.style.display = 'flex';

  if (lbCache.has(filepath)) {
    imgEl.src = lbCache.get(filepath);
    imgEl.classList.remove('loading');
    spinnerEl.style.display = 'none';
    return;
  }

  imgEl.src = '';
  try {
    // /full now requires a signed-in tenant too — same
    // require_tenant_context reasoning as the grid thumbnails.
    const { data, error } = await api.getFull(filepath, tenancyManager.token);
    if (data) { lbCache.set(filepath, data); imgEl.src = data; }
    else      { imgEl.alt = error || 'could not load'; }
  } catch {
    imgEl.alt = 'load failed';
  } finally {
    imgEl.classList.remove('loading');
    spinnerEl.style.display = 'none';
  }
}

/** "Move to Documents" — moves the currently-open photo into the
 * Documents library (backend/services/document_photo_router.py's
 * convert(): OCR -> chunk -> embed -> upsert, pointing straight at this
 * same photo's own bytes rather than a file of its own — original
 * photo record removed). See lbShow above for the sign-in/Drive gating
 * that shows this button at all. `hit.id` is the same file_id the grid
 * card's uid is scoped from (see grid-view.js) — `folder_name/filename`. */
export async function lbMoveToDocument() {
  const hit = lbHits[lbIndex];
  if (!hit) return;
  if (!confirm(`Move "${hit.filename}" to Documents? It will no longer appear in Photos.`)) return;

  const moveBtn = el('lb-move-doc-btn');
  moveBtn.disabled = true;
  moveBtn.textContent = 'Moving…';
  try {
    await api.tenantReclassifyPhotoToDocument(hit.id, tenancyManager.token);
    showToast(`Moved "${hit.filename}" to Documents`, { type: 'success' });
    lbCache.delete(hit.filepath);
    // Drop it from the currently-open grid and this viewer's own
    // prev/next list — a full re-fetch would also work, but which fetch
    // to re-run depends on whatever mode/search produced this grid
    // (album, search results, ...), which this module has no business
    // knowing; removing the one card that just left Photos is simpler
    // and correct regardless of how it got here.
    document.querySelector(`.card[data-uid="${CSS.escape(scopedId(hit.dataset_id, hit.id))}"]`)?.remove();
    lbHits.splice(lbIndex, 1);
    if (!lbHits.length) { lbClose(); return; }
    lbIndex = lbIndex % lbHits.length;
    lbShow(lbIndex);
  } catch (err) {
    showToast(err?.message || 'Could not move this photo to Documents', { type: 'error' });
    moveBtn.disabled = false;
    moveBtn.textContent = 'Move to Documents';
  }
}
