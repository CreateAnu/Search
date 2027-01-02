'use strict';

/* ============================================================================
 * grid-view.js — renderGrid (image/video results) and renderDocGrid
 * (document results): DOM builders for the results grid, given a page of
 * hits to show.
 *
 * Both renderGrid and renderDocGrid kick off a per-card thumbnail fetch
 * (loadThumb / loadDocThumb respectively). That's a deliberate exception to
 * "components don't fetch" — a thumbnail placeholder is meaningless without
 * the card it belongs to, so splitting it into a separate provider call
 * just to keep this file fetch-free would add an indirection with no real
 * benefit.
 * ========================================================================== */
import { api } from '../lib/api-client.js';
import { el, escapeHtml, setCard, getCard, scopedId, makeFocusable, revealThumb, withGridTransition } from '../lib/ui-helpers.js';
import { tagStore } from '../providers/selection-provider.js';
import { wireCardGestures } from './card-gestures.js';
import { rotateDataUrl, normalizeRotation } from '../lib/rotate-image.js';
import { lbOpen } from '../features/lightbox/lightbox.js';
import { dvOpen } from '../features/doc-viewer/doc-viewer.js';
import { openInspectSheet } from '../features/inspect-sheet/inspect-sheet.js';
import { wireDocCardPeek } from './peek-match.js';
import { datasetManager } from '../providers/dataset-provider.js';
import { tenancyManager } from '../providers/tenancy-provider.js';
import * as pdfjsLib from 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/6.1.200/pdf.min.mjs';

// Same CDN build doc-viewer.js uses for the full preview — set redundantly
// here too since ES modules only evaluate a given URL's top-level code once,
// so whichever of the two files imports first is the one that actually runs
// this line, but either order needs it set before a card thumbnail renders.
pdfjsLib.GlobalWorkerOptions.workerSrc = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/6.1.200/pdf.worker.min.mjs';

// A card's entrance (.card's cardIn animation, css-results.css) had no
// delay at all, so a page of results used to pop in as one flat, all-at-
// once block — while lib/ui-helpers.js's setGridLoading, right before it,
// already staggers its skeleton tiles this exact way. Matching that
// pattern here (rather than inventing a different one) makes the loading
// state and the real content that replaces it read as one continuous
// cascade, not two unrelated motions bolted together. Capped at 6 rather
// than growing with the card's real index so a full 24-tile page still
// finishes settling in well under a second instead of visibly rippling
// all the way down the grid.
function staggerDelay(index) { return `${(index % 6) * .12}s`; }

/* ── image grid ──────────────────────────────────────────────────────────
 * The one bit of "fetching" (loadThumb) is kept alongside it rather than
 * split into its own file, since a thumbnail is meaningless without the
 * card it belongs to. */
export function renderGrid(hits) {
  withGridTransition(() => {
    const grid = el('grid');
    grid.classList.remove('doc-mode');
    grid.innerHTML = '';
    if (!hits.length) { grid.innerHTML = '<div class="state-empty">No results found</div>'; return; }

    // Only worth labelling results by origin dataset once there's more than
    // one active to tell apart — with a single active dataset it's just noise.
    const showDatasetBadge = datasetManager.activeIds.length > 1;

    hits.forEach((h, i) => appendImageCard(grid, h, showDatasetBadge, i));
  });
}

// Extracted out of renderGrid above so renderMixedGrid (labels, Issue 3)
// can build a single photo card without also clearing/typing the whole
// grid the way renderGrid itself does — same card markup and behavior
// either way.
function appendImageCard(grid, h, showDatasetBadge, index = 0) {
  const { id, dataset_id, match, filename, folder_name, event, year, filepath } = h;
  // ids are only unique *within* a dataset (see backend/models.py), so once
  // multiple datasets are active at once, the DOM key / selection key /
  // tag key all need to be scoped by dataset_id to avoid two different
  // photos from different datasets colliding under the same raw id.
  const uid = scopedId(dataset_id, id);
  setCard(uid, h);
  const tagName = tagStore.findTagFor(uid);
  const isTagged = !!tagName;

  const card = document.createElement('div');
  card.className = `card${match ? ' match' : ''}${isTagged ? ' tagged' : ''}`;
  card.dataset.uid = uid;
  card.style.animationDelay = staggerDelay(index);
  card.title = 'Click to open · Press and hold to select';
  wireCardGestures(card, { uid, open: () => lbOpen(uid) });
  makeFocusable(card);

  const datasetBadge = showDatasetBadge
    ? `<div class="card-dataset" title="From dataset \u201c${escapeHtml(dataset_id)}\u201d">${escapeHtml(dataset_id)}</div>` : '';

  card.innerHTML = `
    <div class="card-check">
      <svg width="11" height="11" fill="none" stroke="#fff" stroke-width="2.5" viewBox="0 0 12 12">
        <polyline points="2,6 5,9 10,3"/>
      </svg>
    </div>
    <button class="card-quicklook" type="button" title="Quick look" aria-label="Quick look">
      <svg width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg>
    </button>
    <div class="thumb-ph" id="ph-${escapeHtml(uid)}">loading</div>
    <div class="card-tag-badge">${escapeHtml(tagName || '')}</div>
    <div class="card-body">
      <div class="card-name" title="${escapeHtml(filename)}">${escapeHtml(filename)}</div>
      <div class="card-meta">${escapeHtml(folder_name || event || '')} · ${escapeHtml(year || '')}</div>
      ${datasetBadge}
    </div>`;

  card.querySelector('.card-quicklook')?.addEventListener('click', (e) => { e.stopPropagation(); openInspectSheet(card, uid); });

  grid.appendChild(card);
  loadThumb(filepath, uid);
}

function markThumbEmpty(uid) {
  const ph = el(`ph-${uid}`);
  if (ph) { ph.textContent = '?'; ph.classList.add('thumb-empty'); }
}

async function loadThumb(filepath, uid) {
  if (!filepath) { markThumbEmpty(uid); return; }
  try {
    // Same require_tenant_context requirement as album-grid.js's
    // loadCoverThumb — see that file's comment.
    const { data } = await api.getThumb(filepath, tenancyManager.token);
    if (!data) { markThumbEmpty(uid); return; }
    const ph = el(`ph-${uid}`);
    if (!ph) return;
    const img = document.createElement('img');
    img.className = 'thumb';
    img.dataset.orig = data;                  // kept so a later turn starts from the untouched picture
    const turn = normalizeRotation(getCard(uid)?.rotation);
    img.src = turn ? await rotateDataUrl(data, turn) : data;
    img.alt = '';
    revealThumb(ph, img);
  } catch {
    /* a missing thumbnail isn't fatal to browsing — fall back to the empty state */
    markThumbEmpty(uid);
  }
}

/** Repaints one card's thumbnail after its saved rotation changed. */
export async function refreshThumbRotation(uid) {
  const img = document.querySelector(`.card[data-uid="${CSS.escape(uid)}"] img.thumb`);
  const orig = img?.dataset.orig;
  if (!img || !orig) return;
  img.src = await rotateDataUrl(orig, getCard(uid)?.rotation);
}

/* ── document grid ──────────────────────────────────────────────────────── *
 * One card per document (the backend already collapses multiple matching
 * chunks down to a document's single best-matching chunk — see
 * DocSearchService.search) styled like the photo/album cards elsewhere in
 * the app: a thumbnail on top, name/meta/score below. No chunk text or
 * chunk-position badge is shown — which chunk matched is retrieval
 * machinery, not something the person needs to see to recognize the file.
 *
 * PDFs get a real page-1 thumbnail rendered client-side via pdf.js (same
 * approach loadThumb takes for photos, just a canvas instead of an <img>).
 * Other types fall back to a type icon, same as the doc-folder cover cards
 * in doc-folder-grid.js — there's no lightweight way to rasterize a
 * DOCX/PPTX/XLSX page in the browser. */
const DOC_ICONS = { pdf: '📄', docx: '📝', doc: '📝', pptx: '📊', ppt: '📊', xlsx: '📗', xls: '📗', txt: '📃', md: '📋', csv: '📊', jpg: '🖼️', jpeg: '🖼️', png: '🖼️', webp: '🖼️', bmp: '🖼️', tif: '🖼️', tiff: '🖼️' };

// A document whose doc_type is one of these came from a photo
// (DRIVE_LABELS_SELECTION_PLAN.md Issue 6 — services/document_photo_
// router.py's convert() points its filepath straight at the original
// image rather than wrapping it in a synthetic PDF), so it gets a real
// <img> thumbnail via the same /thumb endpoint Photos already uses
// (loadDocImageThumb below) instead of pdf.js. Kept in sync with the
// backend's own VALID_IMAGE_EXTENSIONS (services/indexing_service.py) —
// that's the exhaustive set of extensions a converted document's
// doc_type can ever be, since only those extensions get indexed as
// photos in the first place. Duplicated rather than fetched from the
// backend for one small constant, same trade-off already made
// elsewhere in this codebase (see api-client.js's own comments on
// cross-module duplication).
const IMAGE_DOC_TYPES = new Set(['jpg', 'jpeg', 'png', 'webp', 'bmp', 'tif', 'tiff']);

export function renderDocGrid(hits) {
  withGridTransition(() => {
    const grid = el('grid');
    grid.classList.add('doc-mode');
    grid.innerHTML = '';
    if (!hits.length) { grid.innerHTML = '<div class="state-empty">No matching documents found</div>'; return; }

    const showDatasetBadge = datasetManager.activeIds.length > 1;

    // Minted once per grid render and shared across every PDF card's thumbnail
    // below (awaiting the same promise multiple times just reuses the one
    // resolved value — no extra round trips) rather than once per card. See
    // loadDocThumb's comment and features/doc-viewer/doc-viewer.js's dvShow
    // for the same pattern applied to the full preview.
    const rawTicketPromise = tenancyManager.token
      ? api.getDocRawTicket(tenancyManager.token).then(r => r.ticket).catch(() => '')
      : Promise.resolve('');

    hits.forEach((hit, i) => appendDocCard(grid, hit, showDatasetBadge, rawTicketPromise, i));
  });
}

// Extracted out of renderDocGrid above for the same reason
// appendImageCard was: renderMixedGrid (labels, Issue 3) needs to build
// one doc card at a time, interleaved with photo cards, without also
// clearing/typing the whole grid.
function appendDocCard(grid, hit, showDatasetBadge, rawTicketPromise, index = 0) {
  const { id, dataset_id, doc_type, match, filename, folder_name, year, similarity, filepath, chunk_text } = hit;
  const uid = scopedId(dataset_id, id);
  setCard(uid, hit);
  // Issue 2 (DRIVE_LABELS_SELECTION_PLAN.md): documents are now
  // selectable/taggable the same way photos are — see tagStore below.
  const tagName = tagStore.findTagFor(uid);
  const isTagged = !!tagName;

  const type = doc_type || 'txt';
  const icon = DOC_ICONS[type] || '📄';
  const datasetBadge = showDatasetBadge
    ? `<div class="card-dataset" title="From dataset \u201c${escapeHtml(dataset_id)}\u201d">${escapeHtml(dataset_id)}</div>` : '';

  const card = document.createElement('div');
  // 'card' for the shared thumb/body layout + hover/match/selected/tagged
  // styling (see css-results.css — all of that already keys off .card,
  // not .card:not(.doc-card), except the full-bleed photo-only rules);
  // 'doc-card' stays too since doc-viewer.js's dvOpen() selects
  // '.doc-card[data-uid]' to build its prev/next list.
  //
  // UI_UX_MOTION_REDESIGN_PLAN.md §4c: doc cards now share the exact
  // same full-bleed-thumb/hover-caption treatment as photo cards (css-
  // results.css's .card:not(.album-cover-card) rules no longer exempt
  // .doc-card) — only the type badge (.card-mod) and the match badge
  // (.card-sim, moved out of .card-body below so it stays visible even
  // though the caption itself is now hover-gated) show by default;
  // filename/folder/year/dataset move into the hover caption.
  card.className = `card doc-card${match ? ' match' : ''}${isTagged ? ' tagged' : ''}`;
  card.dataset.uid = uid;
  card.style.animationDelay = staggerDelay(index);
  // Click selects, double-click opens — same convention renderGrid above
  // uses for photos (see that function's card.title).
  card.title = 'Click to open · Press and hold to select';
  wireCardGestures(card, { uid, open: () => dvOpen(uid) });
  makeFocusable(card);

  // similarity is a search-relevance concept — a label's own items (see
  // renderMixedGrid) carry whatever similarity/match value they had at
  // the moment they were labeled, which is stale/meaningless once
  // they're being browsed via a label rather than a live search, so
  // both are hidden there rather than shown as if they were current.
  const simBadge = similarity !== undefined && similarity !== null
    ? `<div class="card-sim">${escapeHtml(similarity)}%</div>` : '';

  card.innerHTML = `
    <div class="card-check">
      <svg width="11" height="11" fill="none" stroke="#fff" stroke-width="2.5" viewBox="0 0 12 12">
        <polyline points="2,6 5,9 10,3"/>
      </svg>
    </div>
    <div class="card-mod">${escapeHtml(type.toUpperCase())}</div>
    <div class="card-tag-badge">${escapeHtml(tagName || '')}</div>
    ${simBadge}
    <button class="card-quicklook" type="button" title="Quick look" aria-label="Quick look">
      <svg width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg>
    </button>
    <div class="thumb-ph doc-file-icon ${escapeHtml(type)}" id="doc-ph-${escapeHtml(uid)}">${icon}</div>
    <div class="card-body">
      <div class="card-name" title="${escapeHtml(filename)}">${escapeHtml(filename)}</div>
      <div class="card-meta">${escapeHtml(folder_name || '')} · ${escapeHtml(year || '')}</div>
      ${datasetBadge}
    </div>`;

  // Double-click opens the doc viewer, same stopPropagation-on-the-
  // thumbnail pattern renderGrid uses for photos — a double click still
  // fires two bubbled clicks first (toggling selection on, then back
  // off — a net no-op), then this dblclick, which the card-level
  // onclick above never sees.
  card.querySelector('.card-quicklook')?.addEventListener('click', (e) => { e.stopPropagation(); openInspectSheet(card, uid); });
  wireDocCardPeek(card, chunk_text);

  grid.appendChild(card);
  if (type === 'pdf' && filepath) loadDocThumb(filepath, filename, uid, rawTicketPromise);
  else if (IMAGE_DOC_TYPES.has(type) && filepath) loadDocImageThumb(filepath, uid);
}

/* ── mixed grid (labels) ─────────────────────────────────────────────────
 * A label (DRIVE_LABELS_SELECTION_PLAN.md Issue 3) can carry both photos
 * and documents at once now that Issue 2 lets documents be tagged too —
 * unlike renderGrid/renderDocGrid above, this doesn't clear #grid into a
 * single type. Splits on the same doc_type discriminator
 * features/selection/selection.js's isDocItem already uses (a DocHit
 * always carries a truthy doc_type; a photo/video Hit never does),
 * building each card with the same per-type helper renderGrid/
 * renderDocGrid themselves use, so a mixed result looks and behaves
 * exactly like its single-type equivalent already does — just
 * interleaved, in whatever order `items` (a label's own stored order)
 * already comes in. */
export function renderMixedGrid(items) {
  withGridTransition(() => {
    const grid = el('grid');
    grid.classList.remove('doc-mode');
    grid.innerHTML = '';
    if (!items.length) { grid.innerHTML = '<div class="state-empty">No items on this label</div>'; return; }

    const showDatasetBadge = datasetManager.activeIds.length > 1;
    const hasDocs = items.some(item => item.doc_type);
    const rawTicketPromise = hasDocs && tenancyManager.token
      ? api.getDocRawTicket(tenancyManager.token).then(r => r.ticket).catch(() => '')
      : Promise.resolve('');

    items.forEach((item, i) => {
      if (item.doc_type) appendDocCard(grid, item, showDatasetBadge, rawTicketPromise, i);
      else appendImageCard(grid, item, showDatasetBadge, i);
    });
  });
}

async function loadDocThumb(filepath, filename, uid, rawTicketPromise) {
  let doc;
  try {
    // rawTicketPromise — see renderDocGrid above: pdf.js does its own
    // internal fetching here, with no way to attach our Authorization
    // header, so a signed-in caller's ticket has to ride in the URL
    // instead (see api-client.js's getDocRawUrl/getDocRawTicket).
    // `filename` — a Drive-backed filepath (drive://<file_id>) has no
    // extension of its own for the backend to resolve a MIME type from;
    // omitting this is why a Drive-backed PDF's grid thumbnail used to
    // 400 the same way the full preview did — see doc-viewer.js's
    // loadPdf for the same fix applied there.
    const rawTicket = await rawTicketPromise;
    doc = await pdfjsLib.getDocument({ url: api.getDocRawUrl(filepath, filename || '', false, rawTicket) }).promise;
    if (!el(`doc-ph-${uid}`)) return; // card is gone (page changed while this was in flight)

    const page = await doc.getPage(1);
    const dpr = window.devicePixelRatio || 1;
    const targetPx = 260 * dpr; // comfortably above the card's on-screen thumb size, for sharpness
    const natural = page.getViewport({ scale: 1 });
    // Scale off the *shorter* side so, once object-fit:cover crops the
    // longer side down to the square thumb box, the visible crop is still
    // full-resolution rather than upscaled/blurry.
    const scale = targetPx / Math.min(natural.width, natural.height);
    const viewport = page.getViewport({ scale });

    const canvas = document.createElement('canvas');
    canvas.className = 'thumb';
    canvas.width = Math.ceil(viewport.width);
    canvas.height = Math.ceil(viewport.height);
    await page.render({ canvasContext: canvas.getContext('2d'), viewport }).promise;
    // Same dblclick-opens-viewer wiring the placeholder icon carries (see
    // renderDocGrid) — re-attached here since this canvas replaces that
    // element outright rather than living inside it.

    const ph = el(`doc-ph-${uid}`);
    if (!ph) return; // re-check: render() is async too, same race as above
    revealThumb(ph, canvas);
  } catch {
    /* keep the icon placeholder — a failed thumbnail isn't fatal to browsing */
  } finally {
    doc?.destroy();
  }
}

// Simpler than loadDocThumb above: an image-backed document's filepath
// points straight at a real image (Issue 6), so this is loadThumb's own
// approach — a plain <img> via /thumb — not a client-side page render.
// Needs its own copy rather than calling loadThumb() directly since the
// placeholder element id (doc-ph-*) and the dblclick handler (dvOpen,
// not lbOpen) both differ from the photo grid's.
async function loadDocImageThumb(filepath, uid) {
  try {
    const { data } = await api.getThumb(filepath, tenancyManager.token);
    if (!data) return; // keep the icon placeholder
    const ph = el(`doc-ph-${uid}`);
    if (!ph) return; // card is gone (page changed while this was in flight)
    const img = document.createElement('img');
    img.className = 'thumb';
    img.src = data;
    img.alt = '';
    revealThumb(ph, img);
  } catch {
    /* keep the icon placeholder — a failed thumbnail isn't fatal to browsing */
  }
}