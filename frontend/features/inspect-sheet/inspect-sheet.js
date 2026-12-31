'use strict';

/* ============================================================================
 * inspect-sheet.js — the 420px "Inspection Sheet" slide-over
 * (UI_UX_MOTION_REDESIGN_PLAN.md §1d's lighter workaround for a full
 * desktop split-view, adopted after a follow-up round on that plan).
 *
 * Deliberately NOT a second image/PDF renderer: it reuses whatever
 * thumbnail is already sitting in the grid card that was quick-looked
 * (no extra network fetch — see openInspectSheet's previewFromCard
 * below) plus the same hit metadata lbShow/renderDoc already read via
 * getCard(uid). "Open full view" hands off to the real lightbox/doc-
 * viewer overlays (features/lightbox, features/doc-viewer) for the
 * exact same card, which is where all the actual rendering, prev/next,
 * tagging, and move-to-* logic already lives — this file owns none of
 * that, only the peek.
 *
 * Trigger: a dedicated hover-revealed "quick look" button on the card
 * (see components/grid-view.js's .card-quicklook), not the card's own
 * click/dblclick — a plain click already means "toggle selection for
 * the tag tray" everywhere else in this app (see selection-provider.js),
 * and dblclick already means "open the full viewer" (lbOpen/dvOpen).
 * Repurposing either would either break bulk-tagging (selecting several
 * cards to tag would also pop this sheet open, repeatedly) or remove the
 * one-motion path straight to the full viewer that already exists and
 * plenty of people are presumably used to.
 * ========================================================================== */
import { el, getCard, escapeHtml } from '../../lib/ui-helpers.js';
import { datasetManager } from '../../providers/dataset-provider.js';
import { lbOpen } from '../lightbox/lightbox.js';
import { dvOpen } from '../doc-viewer/doc-viewer.js';
import { renderDescriptionBox } from '../description/description.js';

let inspectUid = null;
let inspectIsDoc = false;

// Deliberately no scrim/backdrop element — "depth compression on the
// grid" (the #grid.inspect-dim class below) reads as "something's
// opened over there," not "the rest of the page is now blocked," so the
// grid stays fully clickable while the sheet is open (picking a
// different card's quick-look button just re-populates the same sheet).
// Closed via the \u00d7 button or Escape (app.js's keydown handler), not a
// click-outside-to-dismiss scrim.

/** Builds the sheet's preview from the *already-rendered* thumbnail in
 * the card that was quick-looked, rather than re-fetching anything:
 * - a loaded <img class="thumb"> (photo, or a PDF/doc's rendered
 *   thumbnail — see components/grid-view.js's loadDocThumb) just gets
 *   its src copied over.
 * - a <canvas class="thumb"> (a PDF's own page-1 render, drawn directly
 *   by pdf.js in the grid — see grid-view.js) gets read via toDataURL().
 * - a bare icon placeholder (.thumb-ph, no thumbnail available for this
 *   file type) is cloned as-is rather than treated as a photo.
 * Falls back to nothing rendered (rather than throwing) if the source
 * thumbnail hasn't finished loading yet or toDataURL() fails for any
 * reason (e.g. a canvas the browser considers tainted) — the metadata
 * below this still renders either way. */
function renderPreviewFromCard(cardEl) {
  const previewEl = el('inspect-preview');
  previewEl.innerHTML = '';
  const source = cardEl.querySelector('.thumb, .thumb-ph');
  if (!source) return;

  if (source.tagName === 'IMG') {
    const img = document.createElement('img');
    img.className = 'inspect-preview-img';
    img.src = source.src;
    img.alt = '';
    previewEl.appendChild(img);
    return;
  }
  if (source.tagName === 'CANVAS') {
    try {
      const img = document.createElement('img');
      img.className = 'inspect-preview-img';
      img.src = source.toDataURL();
      img.alt = '';
      previewEl.appendChild(img);
    } catch { /* tainted canvas or not yet rendered — leave preview blank */ }
    return;
  }
  // .thumb-ph icon placeholder (doc-file-icon, or a photo thumb that
  // hasn't loaded yet) — clone as-is rather than guessing at a src.
  const clone = source.cloneNode(true);
  clone.classList.add('inspect-preview-icon');
  previewEl.appendChild(clone);
}

export function openInspectSheet(cardEl, uid) {
  const hit = getCard(uid);
  if (!hit || !cardEl) return;
  inspectUid = uid;
  inspectIsDoc = cardEl.classList.contains('doc-card');

  renderPreviewFromCard(cardEl);

  el('inspect-name').textContent = hit.filename || '\u2014';
  el('inspect-meta').textContent = [hit.folder_name || hit.event, hit.year].filter(Boolean).join(' \u00b7 ');

  const simEl = el('inspect-sim');
  if (hit.similarity != null) {
    simEl.textContent = `${hit.similarity}% match`;
    simEl.style.display = '';
    simEl.classList.toggle('match', !!hit.match);
  } else {
    simEl.style.display = 'none';
  }

  const datasetEl = el('inspect-dataset');
  const showDataset = datasetManager.activeIds.length > 1 && hit.dataset_id;
  datasetEl.textContent = showDataset ? escapeHtml(hit.dataset_id) : '';
  datasetEl.style.display = showDataset ? '' : 'none';

  renderDescriptionBox(el('inspect-desc'), hit, inspectIsDoc ? 'doc' : 'image');

  el('inspect-sheet').classList.add('open');
  // Depth compression on the grid behind the sheet (UI_UX_MOTION_
  // REDESIGN_PLAN.md's Inspection Sheet workaround spec) — a plain
  // ambient transform on #grid, independent of withGridTransition's
  // content-swap transitions (that only fires on innerHTML replacement,
  // this only on this class toggling), so the two never conflict.
  el('grid')?.classList.add('inspect-dim');
}

export function closeInspectSheet() {
  el('inspect-sheet')?.classList.remove('open');
  el('grid')?.classList.remove('inspect-dim');
  inspectUid = null;
}

/** "Open full view" — hands off to the real overlay for this exact
 * card and closes the sheet; the overlay's own morph-in transition
 * (lbOpen/dvOpen's withCardMorphTransition) still runs normally since
 * the card itself (and its .thumb) is untouched by any of this. */
export function openInspectFullView() {
  if (!inspectUid) return;
  const uid = inspectUid;
  const isDoc = inspectIsDoc;
  closeInspectSheet();
  if (isDoc) dvOpen(uid); else lbOpen(uid);
}
