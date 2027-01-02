'use strict';

/* ============================================================================
 * doc-viewer.js — the document preview overlay: which doc card is open,
 * stepping prev/next through the currently-visible doc grid, and a small
 * in-memory cache so re-opening a document already viewed this session
 * doesn't re-fetch its metadata. Mirrors features/lightbox/lightbox.js's
 * shape, for the doc grid instead of the image grid.
 *
 * PDF renders page-by-page onto a <canvas> via PDF.js rather than through
 * an <iframe> — browsers are unreliable at embedding PDFs directly (Chrome
 * silently blanks long data: URIs, and PDF-handling settings/extensions can`````````````````````````````````````````````````````````````````````````````````````````````````````````````1`````````````````````````````````````````````````````````````````````````````````````````````````````````````
 * force a download instead of rendering), so we do the rendering ourselves,
 * the same way Drive/Notion/etc. do. TXT/MD still render fine natively via
 * <iframe>, and DOCX has no browser-native renderer at all, so it shows the
 * extracted `text_preview` instead. A Download button covers every type.
 * ========================================================================== */
import { api } from '../../lib/api-client.js';
import { el, getCard, scopedId, withCardMorphTransition } from '../../lib/ui-helpers.js';
import { showToast } from '../../lib/toast.js';
import { datasetManager } from '../../providers/dataset-provider.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';
import { driveManager } from '../../providers/drive-provider.js';
import { createZoomPan } from './zoom-pan.js';
import { edgeZone } from '../lightbox/viewer-math.js';
import * as pdfjsLib from 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/6.1.200/pdf.min.mjs';
import { renderDescriptionBox } from '../description/description.js';
import { wireInfoAccordion } from '../../lib/info-accordion.js';

pdfjsLib.GlobalWorkerOptions.workerSrc = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/6.1.200/pdf.worker.min.mjs';

let dvHits = [];
let dvIndex = 0;
const dvCache = new Map(); // filepath -> /doc/view response
const dvImageCache = new Map(); // filepath -> data URL, mirrors lightbox.js's own lbCache

// A document whose doc_type is one of these came from a photo
// (DRIVE_LABELS_SELECTION_PLAN.md Issue 6 — services/document_photo_
// router.py's convert() points its filepath straight at the original
// image rather than wrapping it in a synthetic PDF), so its full
// preview is rendered via the same image pipeline Photos' own
// lightbox.js uses (renderImageDoc below, GET /full) instead of the
// PDF/text-preview pipeline the rest of Documents uses. Kept in sync
// with grid-view.js's own copy of this set (and, ultimately, the
// backend's VALID_IMAGE_EXTENSIONS) — duplicated rather than imported
// cross-module for one small constant, same trade-off already made
// elsewhere in this codebase.
const IMAGE_DOC_TYPES = new Set(['jpg', 'jpeg', 'png', 'webp', 'bmp', 'tif', 'tiff']);

// PDF.js state — module-level because only one document is ever open at a
// time, and everything here (current page, zoom, the loaded PDFDocumentProxy
// itself) needs to be torn down and reset whenever the viewer closes or
// steps to a different document, not just left to grow stale.
let pdfDoc = null;
let pdfPageNum = 1;
const MAX_CANVAS_PIXELS = 16_000_000; // browsers fail silently on very large canvases
let pdfZoomer = null;   // created on first open, once the partial is in the DOM
let imgZoomer = null;
let sharpenTimer = 0;
let renderedZoom = 1;   // zoom level the canvas bitmap was last drawn for
let pdfRenderTask = null;
let pdfRenderId = 0; // guards against a slow render finishing after a newer one started (fast paging/zooming)
let pdfLoadId = 0; // guards against a slow getDocument() resolving after the viewer moved on to a different file
// Chains every destroyPdf() call so a new getDocument() never starts while the
// previous document's worker is still tearing down. pdf.js's own teardown is
// asynchronous — calling getDocument() again before a prior destroy() settles
// throws "PDFWorker.fromPort - the worker is being destroyed" deep inside
// pdf.js, which is exactly why opening a second PDF after closing the first
// silently did nothing (see mozilla/pdf.js and wojtekmaj/react-pdf#1838).
let pdfTeardown = Promise.resolve();

function ensureZoomWired() {
  if (pdfZoomer) return;
  pdfZoomer = createZoomPan({
    stage: el('dv-pdf-wrap'),
    content: el('dv-pdf-canvas'),
    onChange: ({ zoom }) => {
      el('dv-pdf-zoom-label').textContent = zoom > 1 ? `${Math.round(zoom * 100)}%` : 'Fit';
      // CSS scaling is instant but soft; redraw sharp once the zoom settles.
      clearTimeout(sharpenTimer);
      if (pdfDoc && zoom !== renderedZoom) sharpenTimer = setTimeout(renderPdfPage, 180);
    },
  });
  // Same as the photo viewer: an arrow shows only while the mouse is at that edge.
  const body = el('dv-body-wrap');
  const showArrows = (zone) => {
    el('dv-prev').classList.toggle('show', zone === 'left');
    el('dv-next').classList.toggle('show', zone === 'right');
  };
  body.addEventListener('pointermove', (e) => {
    if (e.pointerType !== 'mouse') return;
    const r = body.getBoundingClientRect();
    showArrows(e.buttons ? null : edgeZone(e.clientX - r.left, r.width));
  });
  body.addEventListener('pointerdown', (e) => { // touch has no hover: tap the edge
    if (e.pointerType !== 'touch') return;
    const r = body.getBoundingClientRect();
    showArrows(edgeZone(e.clientX - r.left, r.width));
  });
  body.addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse') showArrows(null); });
  for (const id of ['dv-prev', 'dv-next']) el(id).addEventListener('click', (e) => { if (e.detail) e.currentTarget.blur(); });
  imgZoomer = createZoomPan({ stage: el('dv-img-stage'), content: el('dv-img') });
  el('dv-img').addEventListener('load', () => imgZoomer.reclamp());
  // Covers window resizes, and the footer growing once Download appears.
  const resized = new ResizeObserver(() => {
    if (!el('dv-overlay').classList.contains('open')) return;
    imgZoomer.reclamp();
    if (pdfDoc) renderPdfPage().then(() => pdfZoomer.reclamp());
  });
  resized.observe(el('dv-pdf-wrap'));
  resized.observe(el('dv-img-stage'));
}

function resetZoom() {
  pdfZoomer?.reset();
  imgZoomer?.reset();
  clearTimeout(sharpenTimer);
}

/** + / - / 0 for whichever zoomable preview is showing. Returns true if used. */
export function dvHandleKey(e) {
  if (e.ctrlKey || e.metaKey || e.altKey) return false; // leave browser zoom alone
  const zoomer = pdfDoc ? pdfZoomer
    : el('dv-img-stage').style.display === 'flex' ? imgZoomer : null;
  if (!zoomer) return false;
  if (e.key === '+' || e.key === '=') zoomer.zoomIn();
  else if (e.key === '-' || e.key === '_') zoomer.zoomOut();
  else if (e.key === '0') zoomer.reset();
  else return false;
  return true;
}

export function dvOpen(uid) {
  ensureZoomWired();
  wireInfoAccordion('dv');
  openedAt = performance.now();
  const cards = Array.from(document.querySelectorAll('.doc-card[data-uid]'));
  dvHits = cards.map(c => getCard(c.dataset.uid)).filter(Boolean);
  dvIndex = Math.max(0, cards.findIndex(c => c.dataset.uid === uid));

  // Morphs from the clicked card into #dv-box as a whole, not a specific
  // content element inside it (contrast lightbox.js's lbOpen, which
  // targets #lb-img directly) — which of #dv-frame/#dv-pdf-wrap/#dv-img/
  // #dv-text ends up visible depends on this doc's mime type, and that
  // isn't known until dvShow/renderDoc below actually fetch it, so the
  // box itself is the one stable target (UI_UX_MOTION_REDESIGN_PLAN.md
  // §2c). Falls back to a plain instant open under the same conditions
  // as lbOpen's — see withCardMorphTransition.
  const sourceCard = cards[dvIndex]?.dataset.uid === uid ? cards[dvIndex] : null;
  withCardMorphTransition(sourceCard, el('dv-box'), async () => {
    el('dv-overlay').classList.add('open');
    document.body.style.overflow = 'hidden';
    await dvShow(dvIndex);
  });
}

export function dvClose() {
  resetZoom();
  el('dv-overlay').classList.remove('open');
  document.body.style.overflow = '';
  el('dv-frame').src = 'about:blank'; // don't leave a pdf viewer running offscreen
  destroyPdf();
}

// A click that lands right after opening is the end of the opening click,
// not a request to close.
const OPEN_CLICK_GUARD_MS = 400;
let openedAt = 0;
export function dvBgClick(e) {
  if (performance.now() - openedAt < OPEN_CLICK_GUARD_MS) return;
  if (e.target === el('dv-overlay')) dvClose();
}

export function dvStep(dir) {
  dvIndex = (dvIndex + dir + dvHits.length) % dvHits.length;
  dvShow(dvIndex);
}

/* ── PDF.js page rendering ──────────────────────────────────────────────
 * Deliberately separate from dvStep/dvOpen's document-to-document
 * stepping — these buttons page through *pages of the currently open PDF*,
 * a different axis of navigation, so they're not wired to the ←/→ keys
 * that already mean "next document". */
export function dvPdfPrevPage() {
  if (!pdfDoc || pdfPageNum <= 1) return;
  pdfPageNum--;
  renderPdfPage().then(() => pdfZoomer.toTop());
}

export function dvPdfNextPage() {
  if (!pdfDoc || pdfPageNum >= pdfDoc.numPages) return;
  pdfPageNum++;
  renderPdfPage().then(() => pdfZoomer.toTop());
}

export function dvPdfZoomIn()  { pdfZoomer?.zoomIn(); }
export function dvPdfZoomOut() { pdfZoomer?.zoomOut(); }

function destroyPdf() {
  pdfRenderTask?.cancel();
  pdfRenderTask = null;
  pdfRenderId++; // invalidates any render still in flight
  pdfLoadId++; // invalidates any getDocument() still in flight

  const doc = pdfDoc;
  pdfDoc = null;
  if (doc) {
    // Frees the PDF.js worker's memory for this document. Chained onto
    // pdfTeardown (rather than fired-and-forgotten) so loadPdf() can await
    // the whole chain and know the worker is actually gone before it opens
    // the next one. Errors are swallowed here — a rejected promise sitting
    // in pdfTeardown would permanently block every future PDF from opening.
    pdfTeardown = pdfTeardown.then(() => doc.destroy()).catch(() => {});
  }
}

async function renderPdfPage() {
  if (!pdfDoc) return;
  const myRenderId = ++pdfRenderId;

  const page = await pdfDoc.getPage(pdfPageNum);
  const dpr = window.devicePixelRatio || 1;
  if (myRenderId !== pdfRenderId) return; // superseded by a newer page/zoom change while awaiting getPage

  // The CSS size is always "whole page fits the stage"; zoom is a CSS
  // transform on top, and only the bitmap's resolution follows it.
  const stage = el('dv-pdf-wrap');
  const base = page.getViewport({ scale: 1 });
  const fit = Math.max(0.1, Math.min((stage.clientWidth - 32) / base.width, (stage.clientHeight - 32) / base.height));
  const zoom = pdfZoomer.zoom;
  const scale = Math.min(fit * zoom * dpr, Math.sqrt(MAX_CANVAS_PIXELS / (base.width * base.height)));
  const viewport = page.getViewport({ scale });

  // Draw off-screen, then swap in, so the page never blanks while sharpening.
  const buffer = document.createElement('canvas');
  buffer.width = Math.floor(viewport.width);
  buffer.height = Math.floor(viewport.height);

  pdfRenderTask?.cancel();
  pdfRenderTask = page.render({ canvasContext: buffer.getContext('2d'), viewport });
  try {
    await pdfRenderTask.promise;
  } catch (err) {
    if (err?.name !== 'RenderingCancelledException') throw err;
    return;
  }
  if (myRenderId !== pdfRenderId) return;

  const canvas = el('dv-pdf-canvas');
  canvas.width = buffer.width;
  canvas.height = buffer.height;
  canvas.style.width = `${Math.floor(base.width * fit)}px`;
  canvas.style.height = `${Math.floor(base.height * fit)}px`;
  canvas.getContext('2d').drawImage(buffer, 0, 0);
  renderedZoom = zoom;

  el('dv-pdf-page-label').textContent = `${pdfPageNum} / ${pdfDoc.numPages}`;
  el('dv-pdf-prev-page').disabled = pdfPageNum <= 1;
  el('dv-pdf-next-page').disabled = pdfPageNum >= pdfDoc.numPages;
}

// UI_UX_MOTION_REDESIGN_PLAN.md §4c — toggling the toolbar's visibility
// also toggles a class on the box so css-modals.css knows to push the
// close/counter down out of the toolbar's way; the two were always
// supposed to change together, this just makes that impossible to forget
// at any one of the toolbar's three show/hide call sites below.
function setPdfToolbarVisible(visible) {
  el('dv-pdf-toolbar').style.display = visible ? 'flex' : 'none';
  el('dv-box')?.classList.toggle('dv-has-toolbar', visible);
}

async function loadPdf(filepath, filenameHint, rawTicket) {
  destroyPdf();
  const myLoadId = pdfLoadId;
  await pdfTeardown; // let the previous document's worker fully shut down first — see pdfTeardown's comment above
  pdfZoomer.reset();
  pdfPageNum = 1;

  el('dv-pdf-wrap').style.display = 'flex';
  setPdfToolbarVisible(true);

  // Points straight at /doc/raw, which streams with Range-request support
  // (206 Partial Content) so only the bytes for the visible page come down
  // the wire. Passed as an explicit {url} object rather than a bare string:
  // pdf.js only normalizes a bare string into {url} behind a build-time
  // PDFJSDev conditional that isn't guaranteed to survive minification on
  // every CDN build — the object form skips that conditional entirely.
  // `rawTicket` — pdf.js does its own internal fetching here, with no way
  // to attach our Authorization header, so a signed-in caller's ticket
  // (see dvShow below) has to ride in the URL instead — see
  // api-client.js's getDocRawUrl/getDocRawTicket.
  // `filenameHint` — a Drive-backed filepath (drive://<file_id>) has no
  // extension of its own for the backend to resolve a MIME type from, so
  // it needs this the same way the download link below always has —
  // omitting it here is exactly why a Drive-backed PDF's own preview used
  // to 400 (services.media_service.resolve_raw_document raises
  // ValidationError for an empty suffix) even once auth was fixed.
  const doc = await pdfjsLib.getDocument({ url: api.getDocRawUrl(filepath, filenameHint || '', false, rawTicket) }).promise;
  if (myLoadId !== pdfLoadId) { doc.destroy(); return; } // superseded while the fetch was in flight — discard it
  pdfDoc = doc;
  await renderPdfPage();
}

async function renderDoc(doc, filepath, fallbackFilename, rawTicket) {
  const frameEl = el('dv-frame');
  const textEl = el('dv-text');
  const pdfWrapEl = el('dv-pdf-wrap');
  const downloadBtn = el('dv-download-btn');
  const imgEl = el('dv-img');

  el('dv-img-stage').style.display = 'none';
  frameEl.style.display = 'none';
  frameEl.src = 'about:blank';
  textEl.style.display = 'none';
  pdfWrapEl.style.display = 'none';
  setPdfToolbarVisible(false);
  imgEl.style.display = 'none';
  imgEl.src = '';
  destroyPdf();

  if (!doc) {
    textEl.textContent = 'Could not load this document.';
    textEl.style.display = '';
    downloadBtn.style.display = 'none';
    return;
  }

  if (doc.mime_type === 'application/pdf') {
    try {
      await loadPdf(filepath, doc.filename || fallbackFilename, rawTicket);
    } catch (err) {
      // Logged, not just swallowed: a ticket-mint failure, a stale/expired
      // ticket, or a genuine /doc/raw error all land here identically
      // (pdf.js wraps whatever the fetch did in its own error), so this is
      // the one place that can actually tell you which — check this before
      // assuming it's the same "no ticket" cause every time.
      console.error('doc-viewer: PDF load failed for', filepath, err);
      pdfWrapEl.style.display = 'none';
      setPdfToolbarVisible(false);
      textEl.textContent = 'Could not render this PDF — try downloading it instead.';
      textEl.style.display = '';
    }
  } else if (doc.viewable_inline) {
    // TXT/MD: browsers render these natively via <iframe> without the
    // blank-page/forced-download problems PDFs specifically have. Same
    // rawTicket/filenameHint reasoning as loadPdf above — the browser's
    // own <iframe> navigation can't carry our Authorization header
    // either, and a Drive-backed filepath needs the filename the same
    // way to resolve a MIME type.
    frameEl.src = api.getDocRawUrl(filepath, doc.filename || fallbackFilename || '', false, rawTicket);
    frameEl.style.display = '';
  } else {
    textEl.textContent = doc.text_preview
      ? doc.text_preview + (doc.text_truncated ? '\n\n…(truncated — download for the full document)' : '')
      : '(no preview available for this file type — download to view)';
    textEl.style.display = '';
  }

  // filename goes in its own param — `true` used to land there instead of
  // in `download`, so the backend never actually got download=1 (and,
  // once signed-in tenants existed, the cross-origin download link had no
  // ticket either, so it 401'd instead of downloading). Both fixed here.
  downloadBtn.href = api.getDocRawUrl(filepath, doc.filename || fallbackFilename || '', true, rawTicket);
  downloadBtn.download = doc.filename || fallbackFilename || 'document';
  downloadBtn.style.display = '';
}

// The image-backed-document counterpart to renderDoc above — reuses
// GET /full the exact way lightbox.js's lbShow does for an ordinary
// photo, rather than routing through /doc/view or /doc/raw at all
// (DRIVE_LABELS_SELECTION_PLAN.md Issue 6: "don't extend the document
// pipeline to understand images — reuse the image pipeline that
// already works"). Called instead of renderDoc, not alongside it — see
// dvShow's IMAGE_DOC_TYPES branch.
async function renderImageDoc(filepath) {
  const imgEl = el('dv-img');
  const textEl = el('dv-text');
  const downloadBtn = el('dv-download-btn');

  // 'block', not '' — .dv-img's base rule is display:none (so it can be
  // hidden alongside dv-frame/dv-pdf-wrap/dv-text, its siblings in the
  // same box), so revealing it needs an explicit value; same reasoning
  // dv-pdf-wrap/dv-pdf-toolbar already follow with 'flex' rather than ''.
  el('dv-img-stage').style.display = 'flex';
  imgEl.style.display = 'block';
  imgEl.classList.add('loading');
  imgEl.src = '';
  // No download button for an image-backed document: GET /full always
  // hands back a resized, re-encoded JPEG preview, never the original
  // bytes (see MediaService.get_full_image) — a "Download" action here
  // would silently not be what it says. Photos' own lightbox
  // (features/lightbox/lightbox.js) has the exact same limitation and
  // offers no download button either; this matches that instead of
  // inventing a new download path the image pipeline doesn't have.
  downloadBtn.style.display = 'none';

  if (dvImageCache.has(filepath)) {
    imgEl.src = dvImageCache.get(filepath);
    imgEl.classList.remove('loading');
    return;
  }

  try {
    // /full requires a signed-in tenant too — same require_tenant_context
    // reasoning as the grid thumbnails, and the same media_controller.py
    // _authorize_filepath(kind="image") fix that lets it serve an
    // image-backed document's filepath at all (it only lives in the doc
    // catalog now, not the image catalog — see that function's own
    // comment).
    const { data, error } = await api.getFull(filepath, tenancyManager.token);
    if (data) {
      dvImageCache.set(filepath, data);
      imgEl.src = data;
    } else {
      el('dv-img-stage').style.display = 'none';
      textEl.textContent = error || 'Could not load this image.';
      textEl.style.display = 'block';
    }
  } catch (err) {
    console.error('doc-viewer: /full failed for', filepath, err);
    el('dv-img-stage').style.display = 'none';
    textEl.textContent = 'Could not load this image.';
    textEl.style.display = 'block';
  } finally {
    imgEl.classList.remove('loading');
  }
}

async function dvShow(idx) {
  const hit = dvHits[idx];
  if (!hit) return;
  const { filename, folder_name, year, similarity, match, filepath, dataset_id, source_type, doc_type } = hit;

  el('dv-counter').textContent = `${idx + 1} / ${dvHits.length}`;
  el('dv-prev').style.display = dvHits.length > 1 ? '' : 'none';
  el('dv-next').style.display = dvHits.length > 1 ? '' : 'none';

  el('dv-meta-name').textContent = filename || '—';
  el('dv-meta-event').textContent = folder_name || '';
  el('dv-meta-year').textContent = year ? `📅 ${year}` : '';
  el('dv-meta-dataset').textContent = (datasetManager.activeIds.length > 1 && dataset_id) ? `🗂 ${dataset_id}` : '';

  renderDescriptionBox(el('dv-desc'), hit, 'doc');

  const simEl = el('dv-meta-sim');
  if (similarity != null) {
    simEl.textContent = `${similarity}%`;
    simEl.className = `lb-meta-sim ${match ? 'match' : 'nomatch'}`;
  } else {
    simEl.textContent = '';
  }

  // "Move to Photos" — the reverse of lightbox.js's lbMoveToDocument,
  // only shown for a document that actually came from a photo
  // (source_type === "photo", see DocumentPhotoRouter.convert/models.DocHit)
  // and only for a signed-in tenant with Drive connected, same gating as
  // the photo-side button.
  const moveBtn = el('dv-move-photo-btn');
  moveBtn.style.display = (source_type === 'photo' && tenancyManager.isSignedIn && driveManager.isConnected) ? '' : 'none';
  moveBtn.disabled = false;
  moveBtn.textContent = 'Move to Photos';

  const frameEl = el('dv-frame');
  const textEl = el('dv-text');
  const spinnerEl = el('dv-spinner');
  const downloadBtn = el('dv-download-btn');
  const imgEl = el('dv-img');
  frameEl.style.display = 'none';
  frameEl.src = 'about:blank';
  textEl.style.display = 'none';
  el('dv-pdf-wrap').style.display = 'none';
  setPdfToolbarVisible(false);
  resetZoom();
  destroyPdf(); // so keys and pending redraws never act on the previous document
  el('dv-img-stage').style.display = 'none';
  imgEl.style.display = 'none';
  imgEl.src = '';
  downloadBtn.style.display = 'none';
  spinnerEl.style.display = 'flex';

  if (IMAGE_DOC_TYPES.has(doc_type)) {
    // Skips /doc/view (and the rawTicket dance below, which /doc/view
    // and /doc/raw need but /full never does — see api.getFull, an
    // ordinary authenticated fetch()) entirely: reuses the image
    // pipeline as-is rather than teaching the document pipeline about
    // images (DRIVE_LABELS_SELECTION_PLAN.md Issue 6).
    await renderImageDoc(filepath);
    spinnerEl.style.display = 'none';
    return;
  }

  // GET /doc/raw (the PDF/iframe preview and the download link below)
  // can't carry our Authorization header — see api-client.js's
  // getDocRawTicket/getDocRawUrl — so a signed-in caller needs a fresh
  // short-lived ticket every time a document is opened, cache hit or
  // not. Skipped entirely when not signed in (or sign-in isn't
  // configured on this deployment): /doc/raw never asked for one there,
  // and a failed mint here shouldn't block the preview from at least
  // trying — falls back to an unticketed URL, same as before this fix.
  const rawTicketPromise = tenancyManager.token
    ? api.getDocRawTicket(tenancyManager.token).then(r => r.ticket).catch(err => {
        // Logged, not just swallowed: if this is the thing failing (bad
        // credentials, sign-in misconfigured, a network/CORS problem
        // reaching /doc/raw-ticket), the preview will otherwise just
        // silently show its generic "could not render" text with no clue
        // why. Still resolves to '' so a mint failure alone doesn't block
        // the rest of the preview attempt from at least trying.
        console.error('doc-viewer: could not mint a /doc/raw ticket', err);
        return '';
      })
    : Promise.resolve('');

  if (dvCache.has(filepath)) {
    const rawTicket = await rawTicketPromise;
    await renderDoc(dvCache.get(filepath), filepath, filename, rawTicket);
    spinnerEl.style.display = 'none';
    return;
  }

  try {
    // /doc/view now requires a signed-in tenant too — same
    // require_tenant_context reasoning as the grid thumbnails.
    const [doc, rawTicket] = await Promise.all([
      api.viewDoc(filepath, filename, tenancyManager.token),
      rawTicketPromise,
    ]);
    dvCache.set(filepath, doc);
    await renderDoc(doc, filepath, filename, rawTicket);
  } catch (err) {
    console.error('doc-viewer: /doc/view failed for', filepath, err);
    await renderDoc(null, filepath, filename);
  } finally {
    spinnerEl.style.display = 'none';
  }
}

/** "Move to Photos" — moves the currently-open document back into the
 * Photos library (backend/services/document_photo_router.py's
 * revert_to_photo()). Only reachable when dvShow above showed the
 * button at all, i.e. source_type === "photo" for this document. */
export async function dvMoveToPhoto() {
  const hit = dvHits[dvIndex];
  if (!hit) return;
  if (!confirm(`Move "${hit.filename}" back to Photos? It will no longer appear in Documents.`)) return;

  const moveBtn = el('dv-move-photo-btn');
  moveBtn.disabled = true;
  moveBtn.textContent = 'Moving…';
  try {
    await api.tenantReclassifyDocumentToPhoto(hit.file_id, tenancyManager.token);
    showToast(`Moved "${hit.filename}" to Photos`, { type: 'success' });
    dvCache.delete(hit.filepath);
    document.querySelector(`.doc-card[data-uid="${CSS.escape(scopedId(hit.dataset_id, hit.id))}"]`)?.remove();
    dvHits.splice(dvIndex, 1);
    if (!dvHits.length) { dvClose(); return; }
    dvIndex = dvIndex % dvHits.length;
    dvShow(dvIndex);
  } catch (err) {
    showToast(err?.message || 'Could not move this document to Photos', { type: 'error' });
    moveBtn.disabled = false;
    moveBtn.textContent = 'Move to Photos';
  }
}
