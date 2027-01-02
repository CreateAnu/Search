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
import {
  initialView, clampPan, zoomAt, panBy, toggleZoomAt, wheelFactor, edgeZone, visibleArrows,
  MIN_ZOOM, MAX_ZOOM, DRAG_THRESHOLD_PX,
} from './viewer-math.js';
import { renderDescriptionBox } from '../description/description.js';
import { rotateDataUrl, normalizeRotation } from '../../lib/rotate-image.js';
import { wireInfoAccordion } from '../../lib/info-accordion.js';

let lbHits = [];
let lbIndex = 0;
const lbCache = new Map(); // filepath -> data URL
const OPEN_CLICK_GUARD_MS = 400;
let openedAt = 0;          // a click that lands right after opening is the end of the opening click, not a close

export function lbOpen(uid) {
  ensureViewerWired();
  wireEditButton();
  wireInfoAccordion('lb');
  openedAt = performance.now();
  shownFilepath = null;               // a fresh open always starts at "fit"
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
  closeEditPop();
  cancelGesture();
  resetView();
  zone = null;
  el('lb-overlay').classList.remove('open');
  document.body.style.overflow = '';
}

// The stage fills the screen, so the dark space around a fitted photo counts
// as background too.
export function lbBgClick(e) {
  if (performance.now() - openedAt < OPEN_CLICK_GUARD_MS) return;
  if (e.target === el('lb-overlay') || (e.target === stageEl() && view.zoom === MIN_ZOOM)) lbClose();
}

export function lbStep(dir) {
  lbIndex = (lbIndex + dir + lbHits.length) % lbHits.length;
  lbShow(lbIndex);
}

/** Puts a picture on screen with the photo's saved rotation applied. Skipped
 * if the person has already moved on to another photo while it was turning. */
async function showPicture(imgEl, data, hit) {
  const turn = normalizeRotation(hit.rotation);
  const src = turn ? await rotateDataUrl(data, turn) : data;
  if (lbHits[lbIndex] === hit) imgEl.src = src;
}

/* ── full quality on zoom ─────────────────────────────────────────────────
 * The picture shown at "fit" is a 1600 px copy (fast to load). The first time
 * a photo is zoomed in, its full-quality copy is fetched from /original and
 * swapped in — same zoom and pan, just sharper. One photo's original is kept
 * at a time, so browsing doesn't pile up memory. */
const ORIGINAL_ZOOM_TRIGGER = 1.05;
let originalFor = null;        // filepath whose original is on screen (or being fetched)
let originalData = null;       // that original, kept so rotating can re-show it

async function maybeLoadOriginal() {
  const hit = lbHits[lbIndex];
  if (!hit || !hit.filepath || view.zoom < ORIGINAL_ZOOM_TRIGGER) return;
  if (originalFor === hit.filepath) return;          // loaded, or already on its way
  originalFor = hit.filepath;
  originalData = null;
  try {
    const res = await api.getOriginal(hit.filepath, tenancyManager.token);
    if (lbHits[lbIndex] !== hit || originalFor !== hit.filepath) return;   // moved on meanwhile
    if (!res?.data) throw new Error('no data');
    originalData = res.data;
    await showPicture(el('lb-img'), originalData, hit);
  } catch (err) {
    if (originalFor === hit.filepath) originalFor = null;     // allow another try on the next zoom
    // Silent for the person: the preview stays, and zooming again tries once more.
    console.warn('full-quality photo unavailable:', err?.message || err);
  }
}

async function lbShow(idx) {
  const hit = lbHits[idx];
  if (!hit) return;
  const { filename, folder_name, event, year, similarity, match, drive_url, filepath, dataset_id } = hit;

  el('lb-counter').textContent = `${idx + 1} / ${lbHits.length}`;

  // Zoom/pan belong to one photo: a different photo starts at "fit" and
  // abandons any drag in flight. Re-showing the *same* photo (its preview
  // being swapped for the full-size file) keeps the view as it is.
  cancelGesture();
  if (filepath !== shownFilepath) { resetView(); shownFilepath = filepath; originalFor = null; originalData = null; }
  updateArrows();

  el('lb-meta-name').textContent = filename || '—';
  el('lb-meta-event').textContent = folder_name || event || '';
  el('lb-meta-year').textContent = year ? `📅 ${year}` : '';
  el('lb-meta-dataset').textContent = (datasetManager.activeIds.length > 1 && dataset_id) ? `🗂 ${dataset_id}` : '';

  renderDescriptionBox(el('lb-desc'), hit, 'image');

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

  // The edit pencil is for signed-in owners only (guests see the demo
  // read-only), and closes its panel when moving to another photo.
  closeEditPop();
  el('lb-edit-btn').hidden = !(tenancyManager.isSignedIn && !tenancyManager.isGuest);

  const imgEl = el('lb-img');
  const spinnerEl = el('lb-spinner');
  imgEl.classList.add('loading');
  spinnerEl.style.display = 'flex';

  if (lbCache.has(filepath)) {
    await showPicture(imgEl, originalFor === filepath && originalData ? originalData : lbCache.get(filepath), hit);
    imgEl.classList.remove('loading');
    spinnerEl.style.display = 'none';
    return;
  }

  imgEl.src = '';
  try {
    // /full now requires a signed-in tenant too — same
    // require_tenant_context reasoning as the grid thumbnails.
    const { data, error } = await api.getFull(filepath, tenancyManager.token);
    if (data) { lbCache.set(filepath, data); await showPicture(imgEl, data, hit); }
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

/* ── edit pencil: rotate the open photo ─────────────────────────────────── */
function closeEditPop() {
  const pop = el('lb-edit-pop');
  if (pop) pop.hidden = true;
  el('lb-edit-btn')?.setAttribute('aria-expanded', 'false');
}

function toggleEditPop() {
  const pop = el('lb-edit-pop');
  pop.hidden = !pop.hidden;
  el('lb-edit-btn').setAttribute('aria-expanded', String(!pop.hidden));
}

async function lbRotate(degrees) {
  const hit = lbHits[lbIndex];
  if (!hit || !tenancyManager.isSignedIn || tenancyManager.isGuest) return;
  const buttons = [el('lb-rotate-left'), el('lb-rotate-right')];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const { rotations = {} } = await api.tenantRotateImages([hit.id], degrees, tenancyManager.token);
    if (hit.id in rotations) hit.rotation = rotations[hit.id];
    resetView();
    const data = (originalFor === hit.filepath && originalData) || lbCache.get(hit.filepath);
    if (data) await showPicture(el('lb-img'), data, hit);
    // The grid thumbnail turns too (dynamic import: grid-view opens this viewer).
    const { refreshThumbRotation } = await import('../../components/grid-view.js');
    refreshThumbRotation(scopedId(hit.dataset_id, hit.id));
  } catch (err) {
    showToast(err?.message || 'Could not rotate this photo', { type: 'error' });
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
  }
}

let editWired = false;
function wireEditButton() {
  if (editWired) return;
  const btn = el('lb-edit-btn');
  const pop = el('lb-edit-pop');
  if (!btn || !pop) return;
  editWired = true;
  btn.addEventListener('click', (e) => { e.stopPropagation(); toggleEditPop(); });
  el('lb-rotate-left').addEventListener('click', () => lbRotate(-90));
  el('lb-rotate-right').addEventListener('click', () => lbRotate(90));
  // Taps inside the panel must not start a pan, zoom or close the viewer.
  for (const type of ['pointerdown', 'pointerup', 'click', 'dblclick', 'wheel']) {
    pop.addEventListener(type, (e) => e.stopPropagation());
  }
}

/* ============================================================================
 * Zoom, pan and the edge-revealed arrows.
 *
 * All arithmetic lives in viewer-math.js (DOM-free, unit-tested); this part
 * only measures, listens and applies. One state object — `view` — is the
 * single source of truth for the image's transform; applyView() is the only
 * place that writes it to the DOM.
 * ========================================================================== */
let view = initialView();
let shownFilepath = null;         // which photo `view` belongs to
let wired = false;
let zone = null;                  // 'left' | 'right' | null — mouse in an edge zone
let dragging = false;             // a pan drag that has passed the 3 px threshold
let justDragged = false;          // swallow the click that ends a drag
let wheelTimer = 0;
let lastTap = { t: 0, x: 0, y: 0 };
let lastPointerType = 'mouse';     // dblclick carries no pointerType, so remember the last pointer's
const pointers = new Map();       // pointerId -> {x, y} (client coords)
let gesture = null;               // {kind:'pan', sx, sy, start, moved} | {kind:'pinch', dist, mx, my}

const stageEl = () => el('lb-stage');
const imgEl = () => el('lb-img');
const stageSize = () => ({ w: stageEl().clientWidth, h: stageEl().clientHeight });
const imageSize = () => ({ w: imgEl().offsetWidth, h: imgEl().offsetHeight });

/** Client coordinates -> stage-local px. Divides out any CSS scale on
 * .lb-box (it springs in from .96) so pointer maths matches clientWidth. */
function stagePoint(clientX, clientY) {
  const r = stageEl().getBoundingClientRect();
  const k = r.width ? stageEl().clientWidth / r.width : 1;
  return { px: (clientX - r.left) * k, py: (clientY - r.top) * k };
}

function applyView() {
  const img = imgEl();
  const identity = view.zoom === 1 && view.x === 0 && view.y === 0 && view.rot === 0;
  img.style.transform = identity ? '' : `translate(${view.x}px, ${view.y}px) scale(${view.zoom}) rotate(${view.rot}deg)`;
  stageEl().classList.toggle('zoomed', view.zoom > MIN_ZOOM);
  const fit = el('lb-zoom-fit');
  if (fit) fit.textContent = view.zoom > MIN_ZOOM ? `${Math.round(view.zoom * 100)}%` : 'Fit';
  const out = el('lb-zoom-out'), inn = el('lb-zoom-in');
  if (out) out.disabled = view.zoom <= MIN_ZOOM;
  if (inn) inn.disabled = view.zoom >= MAX_ZOOM;
  maybeLoadOriginal();
}

function resetView() { view = initialView(); if (wired) applyView(); }

/** Run a view change with the 0.25 s glide switched off (wheel / drag /
 * pinch need the image to track the input exactly). */
function setViewLive(next) {
  stageEl().classList.add('moving');
  view = next;
  applyView();
  clearTimeout(wheelTimer);
  wheelTimer = setTimeout(() => stageEl().classList.remove('moving'), 140);
}

function reclamp() {
  if (!wired || view.zoom <= MIN_ZOOM) return;
  view = clampPan(view, stageSize(), imageSize());
  applyView();
}

function centre() { const s = stageSize(); return { px: s.w / 2, py: s.h / 2 }; }

/** Button / keyboard zoom: smooth glide, about the stage centre. */
function zoomStep(factor) {
  const { px, py } = centre();
  view = zoomAt(view, factor, px, py, stageSize(), imageSize());
  applyView();
}
export function lbZoomIn()  { zoomStep(1.25); }
export function lbZoomOut() { zoomStep(1 / 1.25); }
export function lbZoomFit() { view = initialView(); applyView(); }

/* ── arrows ─────────────────────────────────────────────────────────────── */
function updateArrows() {
  if (!el('lb-prev')) return;
  const shown = visibleArrows({ zone, index: lbIndex, count: lbHits.length, dragging });
  const canPrev = lbIndex > 0 && lbHits.length > 1;
  const canNext = lbIndex < lbHits.length - 1;
  for (const [id, on, can] of [['lb-prev', shown.prev, canPrev], ['lb-next', shown.next, canNext]]) {
    const b = el(id);
    b.classList.toggle('show', on);
    b.classList.toggle('off', !can);       // first/last photo: never offered (even on touch screens)
    b.setAttribute('aria-hidden', can ? 'false' : 'true');
    b.tabIndex = can ? 0 : -1;
  }
}

/* ── gestures ───────────────────────────────────────────────────────────── */
function cancelGesture() {
  if (!wired) { pointers.clear(); gesture = null; dragging = false; return; }
  const was = dragging;
  pointers.clear(); gesture = null; dragging = false;
  stageEl().classList.remove('dragging');
  if (was) updateArrows();
}

const isControl = (t) => t.closest && t.closest('button, a, input, select, textarea');
const pointerDist = () => { const [a, b] = [...pointers.values()]; return Math.hypot(a.x - b.x, a.y - b.y); };
const pointerMid = () => { const [a, b] = [...pointers.values()]; return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }; };

function beginPanIfZoomed(e) {
  gesture = view.zoom > MIN_ZOOM
    ? { kind: 'pan', sx: e.clientX, sy: e.clientY, start: { ...view }, moved: false }
    : null;
}

function onPointerDown(e) {
  lastPointerType = e.pointerType;
  if (e.pointerType === 'touch') { // no hover on touch: a tap at the edge reveals that arrow
    const r = stageEl().getBoundingClientRect();
    zone = edgeZone(e.clientX - r.left, r.width);
    updateArrows();
  }
  if (isControl(e.target)) return;
  if (e.pointerType === 'mouse' && e.button !== 0) return;
  pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (pointers.size === 2) {
    // second finger: stop any pan, start a pinch
    const m = pointerMid();
    dragging = false;
    gesture = { kind: 'pinch', dist: pointerDist() || 1, mx: m.x, my: m.y };
    stageEl().classList.add('dragging');
    updateArrows();
    return;
  }
  if (pointers.size === 1) beginPanIfZoomed(e);
}

function onPointerMove(e) {
  if (e.pointerType === 'mouse' && !pointers.size) {
    const r = stageEl().getBoundingClientRect();
    const z = edgeZone(e.clientX - r.left, r.width);
    if (z !== zone) { zone = z; updateArrows(); }
  }
  if (!pointers.has(e.pointerId)) return;
  pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (!gesture) return;

  if (gesture.kind === 'pinch' && pointers.size >= 2) {
    const d = pointerDist() || 1, m = pointerMid();
    const { px, py } = stagePoint(m.x, m.y);
    const stage = stageSize(), image = imageSize();
    let next = zoomAt(view, d / gesture.dist, px, py, stage, image);
    next = panBy(next, m.x - gesture.mx, m.y - gesture.my, stage, image);
    gesture.dist = d; gesture.mx = m.x; gesture.my = m.y;
    setViewLive(next);
    justDragged = true;
    return;
  }

  if (gesture.kind === 'pan') {
    const dx = e.clientX - gesture.sx, dy = e.clientY - gesture.sy;
    if (!gesture.moved) {
      if (Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return;   // still a click
      gesture.moved = true; dragging = true;
      try { stageEl().setPointerCapture(e.pointerId); } catch { /* pointer already gone */ }
      stageEl().classList.add('dragging');
      updateArrows();
    }
    const k = stageEl().getBoundingClientRect().width ? stageEl().clientWidth / stageEl().getBoundingClientRect().width : 1;
    setViewLive(panBy(gesture.start, dx * k, dy * k, stageSize(), imageSize()));
  }
}

function onPointerUp(e) {
  if (!pointers.has(e.pointerId)) return;
  const wasPan = gesture?.kind === 'pan' && gesture.moved;
  const wasPinch = gesture?.kind === 'pinch';
  pointers.delete(e.pointerId);
  if (wasPan || wasPinch) justDragged = true;

  // double-tap on a touch screen (a plain tap = no drag, no pinch)
  if (e.type === 'pointerup' && e.pointerType === 'touch' && !wasPan && !wasPinch && !isControl(e.target)) {
    const now = performance.now();
    if (now - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 30) {
      const { px, py } = stagePoint(e.clientX, e.clientY);
      setViewLive(toggleZoomAt(view, px, py, stageSize(), imageSize()));
      lastTap = { t: 0, x: 0, y: 0 };
    } else {
      lastTap = { t: now, x: e.clientX, y: e.clientY };
    }
  }

  if (pointers.size === 0) {
    gesture = null; dragging = false;
    stageEl().classList.remove('dragging');
    updateArrows();
    if (justDragged) setTimeout(() => { justDragged = false; }, 0);
  } else if (pointers.size === 1) {
    // pinch -> one finger left: carry on panning from where it is now
    const pt = [...pointers.values()][0];
    gesture = view.zoom > MIN_ZOOM ? { kind: 'pan', sx: pt.x, sy: pt.y, start: { ...view }, moved: true } : null;
    dragging = !!gesture;
  }
}

function onWheel(e) {
  e.preventDefault();
  const f = wheelFactor(e.deltaY, e.ctrlKey, e.deltaMode);
  if (f === 1) return;
  const { px, py } = stagePoint(e.clientX, e.clientY);
  setViewLive(zoomAt(view, f, px, py, stageSize(), imageSize()));
}

function onDblClick(e) {
  if (isControl(e.target)) return;
  // Touch double-taps are recognised in onPointerUp (the browser's own
  // dblclick can pair a tap with an unrelated earlier one, e.g. the tail of
  // a pan), so only mouse/pen double-clicks come through here.
  if (lastPointerType === 'touch') return;
  const { px, py } = stagePoint(e.clientX, e.clientY);
  view = toggleZoomAt(view, px, py, stageSize(), imageSize());
  applyView();
}

function ensureViewerWired() {
  if (wired) return;
  const stage = stageEl();
  if (!stage) return;
  wired = true;
  stage.addEventListener('pointerdown', onPointerDown);
  stage.addEventListener('pointermove', onPointerMove);
  stage.addEventListener('pointerup', onPointerUp);
  stage.addEventListener('pointercancel', onPointerUp);
  stage.addEventListener('pointerleave', (e) => {
    if (e.pointerType === 'mouse' && zone) { zone = null; updateArrows(); }
  });
  // A mouse click must not leave an arrow focused (and therefore visible).
  for (const id of ['lb-prev', 'lb-next']) el(id).addEventListener('click', (e) => { if (e.detail) e.currentTarget.blur(); });
  stage.addEventListener('wheel', onWheel, { passive: false });
  stage.addEventListener('dblclick', onDblClick);
  imgEl().addEventListener('load', reclamp);
  imgEl().addEventListener('dragstart', (e) => e.preventDefault());   // no native ghost-image drag
  window.addEventListener('resize', reclamp);
  // The click that ends a drag must not reach the backdrop handler (which
  // would close the viewer if the pointer was released outside the photo).
  el('lb-overlay').addEventListener('click', (e) => {
    if (justDragged) { justDragged = false; e.stopPropagation(); e.preventDefault(); }
  }, true);
  applyView();
}

/** Keyboard handling for the open lightbox — called from app.js's global
 * keydown listener. Returns true if the key was consumed. */
export function lbHandleKey(e) {
  if (e.key === 'Escape') {
    const pop = el('lb-edit-pop');
    if (pop && !pop.hidden) { closeEditPop(); return true; }      // first Esc closes the edit panel
    lbClose(); return true;
  }
  if (e.key === 'ArrowRight') { lbStep(1); return true; }
  if (e.key === 'ArrowLeft')  { lbStep(-1); return true; }
  if (e.ctrlKey || e.metaKey || e.altKey) return false;               // leave browser zoom alone
  const t = e.target;
  if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return false;
  if (e.key === '+' || e.key === '=') { lbZoomIn();  return true; }
  if (e.key === '-' || e.key === '_') { lbZoomOut(); return true; }
  if (e.key === '0')                  { lbZoomFit(); return true; }
  return false;
}
