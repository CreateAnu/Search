'use strict';

/* ============================================================================
 * ui-helpers.js — small generic DOM utilities shared across every feature
 * module. Nothing feature-specific lives here on purpose (KISS/DRY): if a
 * helper is only useful to one feature, it belongs in that feature's file.
 * ========================================================================== */
import { AppConfig } from '../config/app-config.js';
import { showToast } from './toast.js';

export function el(id) { return document.getElementById(id); }

/* ── keyboard support for grid cards ─────────────────────────────────────
 * Cards are plain <div>s with an onclick handler (see grid-view.js,
 * album-grid.js, doc-folder-grid.js) — fine for mouse/touch, invisible to
 * keyboard users. This makes a card tab-stoppable and lets Enter/Space
 * trigger the same click handler, without each render function having to
 * repeat the wiring. Call after setting node.onclick. */
export function makeFocusable(node) {
  node.tabIndex = 0;
  node.setAttribute('role', 'button');
  node.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); node.click(); }
  });
}

/* ── text/DOM safety ─────────────────────────────────────────────────────
 * Lives here rather than in the API layer — it has nothing to do with HTTP,
 * it's about safely dropping arbitrary text into innerHTML. */
export function escapeHtml(value) {
  const str = String(value ?? '');
  const map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  return str.replace(/[&<>"']/g, ch => map[ch]);
}

/* ── URL safety ───────────────────────────────────────────────────────────
 * A data-driven value assigned straight to .href/.src is a DOM sink the
 * same way innerHTML is — a "url" field of "javascript:alert(document.cookie)"
 * runs on click just as surely as an unescaped <script> tag would. Gate
 * anything that didn't come from this app's own api-client (e.g.
 * features/lightbox/lightbox.js's drive_url, sourced from the Google Drive
 * API's webViewLink) through this before assigning it to href/src. */
export function isSafeHttpUrl(value) {
  if (!value) return false;
  try {
    const { protocol } = new URL(value, window.location.href);
    return protocol === 'http:' || protocol === 'https:';
  } catch {
    return false; // not a parseable URL at all
  }
}

/* ── on-screen debug log (still textContent-only, so it's XSS-safe) ────── */
export function log(msg, cls = '') {
  const logEl = el('log');
  const line = document.createElement('div');
  if (cls) line.className = cls;
  line.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
  logEl.appendChild(line);
  logEl.scrollTop = logEl.scrollHeight;
}

/** Logs each named step of a multi-stage flow (e.g. "upload: sending 12
 * files (8.4 MB)" → "upload: bytes sent, server embedding…" →
 * "upload: done in 14s") to both the on-screen log and the dev console.
 * Exists so a stalled or failed flow has a readable trail of *where* it
 * got to — not just a final success/fail line — without changing what
 * ends up on screen for log()'s existing callers. */
export function logStep(msg) {
  log(msg, 'step');
  console.debug(`[step] ${msg}`);
}

export function logError(err, fallbackMessage) {
  // The on-screen log stays message-only (never a raw Error/stack — this
  // panel is visible in the UI, not a dev tool) — but the full error,
  // including status/endpoint on an ApiError and the stack, still goes to
  // the console. Silently losing that detail is exactly what makes a
  // failure hard to diagnose after the fact; keeping it one F12 away costs
  // nothing and doesn't touch what a non-technical user sees.
  console.error(fallbackMessage || 'error', err);
  const message = err instanceof Error ? err.message : (fallbackMessage || String(err));
  log(message, 'err');
  // UI_UX_MOTION_REDESIGN_PLAN.md §1b — every logError() call is exactly
  // the "user-facing half" of the log that's worth surfacing even if the
  // new bottom drawer (see partial-main.html) is closed. Routing it here,
  // once, covers every existing call site (search, selection, tagging,
  // uploads…) without touching any of them individually.
  showToast(message, { type: 'error' });
}

/* ── shared loading-state markup for the results grid ─────────────────────
 * Renders a skeleton grid rather than one centered spinner: a shimmering
 * tile per expected result, with an animated "trace" sweeping each tile's
 * border (see css/css-skeleton.css) and a shine sweep on the status text.
 * `type` picks which real card shape (grid-view.js / album-grid.js /
 * doc-folder-grid.js) the skeleton previews:
 *   'image' — bare thumb, no caption (matches renderGrid's photo card)
 *   'doc'   — thumb + name/meta lines (matches renderDocGrid's card)
 *   'cover' — album/doc-folder covers (albums.js's loadAlbumCovers,
 *             documents.js's loadDocFolders) — renders NO tiles at all,
 *             just the shimmering heading text. Every other type is a
 *             client-side-paginated page whose exact size is knowable
 *             up front (see providers/results-provider.js — pageSize is
 *             fixed before the request even goes out), so the skeleton
 *             can accurately preview it. A folder/album list has no such
 *             ceiling — it's every folder there is, whatever that number
 *             turns out to be — so a fixed tile count here was always a
 *             guess, and a wrong one: a real response with a different
 *             count than the guess replaces N fake tiles with M real
 *             cards in one jump, which reads as a glitch rather than a
 *             load. Showing nothing but the (already-animated) heading
 *             until the real cards exist avoids promising a shape this
 *             call can't actually know yet — genuinely responsive to
 *             what's real, not a fixed block standing in for it.
 * `count`, if omitted, defaults to the real client-side page size for
 * that type (AppConfig.pageSizeImages / pageSizeDocs) rather than an
 * arbitrary flat number — so the skeleton's tile count actually matches
 * how many real cards are about to replace it, not a guess that happens
 * to match one type (doc) and not another (image) by coincidence. */
export function setGridLoading(message, { type = 'image', count } = {}) {
  const grid = el('grid');

  if (type === 'cover') {
    withGridTransition(() => {
      grid.classList.toggle('doc-mode', false);
      el('results-count').textContent = '';
      grid.innerHTML = `<div class="skel-heading">${escapeHtml(message)}</div>`;
    });
    return;
  }

  const SHAPES = {
    image: { cardClass: 'card',                 lineCount: 0 },
    doc:   { cardClass: 'card doc-card',         lineCount: 2 },
  };
  const { cardClass, lineCount } = SHAPES[type] || SHAPES.image;
  const tileCount = count ?? (type === 'doc' ? AppConfig.pageSizeDocs : AppConfig.pageSizeImages);

  const lines = lineCount === 2
    ? '<div class="skel-line skel-line-name"></div><div class="skel-line skel-line-meta"></div>'
    : '';

  const tiles = Array.from({ length: tileCount }, (_, i) => `
    <div class="${cardClass} skel-card" style="animation-delay:${(i % 6) * .12}s">
      <div class="thumb-ph"></div>
      ${lines ? `<div class="card-body">${lines}</div>` : ''}
    </div>`).join('');

  withGridTransition(() => {
    grid.classList.toggle('doc-mode', type === 'doc');
    el('results-count').textContent = '';
    grid.innerHTML = `<div class="skel-heading">${escapeHtml(message)}</div>${tiles}`;
  });
}

// Swaps a loading placeholder for its finished thumbnail with a short
// per-image crossfade instead of an instant pop — used by every per-card
// thumbnail fetch (grid-view.js's loadThumb/loadDocThumb/loadDocImageThumb,
// album-grid.js's loadCoverThumb). `node` is the fully-built replacement
// (an <img> with .src already set, or a rendered <canvas>) — not yet in the
// DOM. Each card's thumbnail resolves on its own network timing, so this
// fade genuinely happens "one per image", never synchronized across the
// grid the way the initial skeleton-tile entrance necessarily is.
export function revealThumb(placeholder, node) {
  node.classList.add('thumb-reveal');
  placeholder.replaceWith(node);
  // A separate frame, not the same tick as adding the element: the
  // browser needs to actually paint opacity:0 once before the transition
  // to opacity:1 has a starting value to animate from — added in the same
  // tick, the two changes collapse into one paint and it's exactly the
  // instant pop this exists to avoid.
  requestAnimationFrame(() => node.classList.add('thumb-reveal-in'));
}

// Wraps a synchronous #grid-mutating callback (setGridLoading, and every
// render*Grid function in grid-view.js/album-grid.js/doc-folder-grid.js) in
// the View Transitions API when the browser supports it — Chrome/Edge 111+
// and Safari 18+ as of this writing; not yet Firefox (a fast-moving part
// of the platform, so worth re-checking MDN's compat table rather than
// trusting this comment indefinitely). The browser snapshots #grid's
// current pixels, runs `mutate` (the actual innerHTML swap), then
// automatically crossfades from that snapshot to the new state — no
// manual before/after capture needed on this end. css/css-results.css's
// `view-transition-name: results-grid` on .grid scopes this to just the
// results area, so switching views crossfades the grid itself without the
// header/sidebar flickering along with it. Wherever unsupported, this just
// calls `mutate()` directly — the exact instant swap this app already
// did, so nothing regresses there; that browser simply doesn't have the
// crossfade yet. prefers-reduced-motion is handled in that same CSS block
// (view-transition-name: none), not here, so this function stays ignorant
// of that concern entirely — one thing owns it, not two.
export function withGridTransition(mutate) {
  if (!document.startViewTransition) { mutate(); return; }
  document.startViewTransition(mutate);
}

/* ── card → viewer shared-element morph (UI_UX_MOTION_REDESIGN_PLAN.md
 * §2c's "Shared Element Morphing") ─────────────────────────────────────
 * Same View Transitions API withGridTransition already uses above, but
 * pairing a *specific* source element (the clicked card's thumbnail) with
 * a *specific* destination element (the viewer's own image/box) via a
 * shared view-transition-name — the browser interpolates position/size
 * between the two automatically, which is what makes the card appear to
 * glide/grow into the viewer instead of the viewer just fading in at a
 * fixed spot.
 *
 * The name is only ever assigned for the instant this one transition
 * needs it (set right before starting, cleared in .finally() once it's
 * done) rather than living in a stylesheet permanently — unlike .grid's
 * static `results-grid` name, a shared-element name has to belong to
 * exactly one element on either side of a given transition, and the
 * next card opened needs to hand the same name to a *different* thumb.
 *
 * `mutate` may be async (lbOpen/dvOpen's callers await their own
 * lbShow/renderDoc-driven fetch) — startViewTransition waits for
 * whatever promise `mutate` returns before snapshotting the "new" state,
 * so the morph target is (when it resolves quickly enough) the actual
 * loaded photo/box, not a loading placeholder mid-fetch.
 *
 * Explicitly skipped under prefers-reduced-motion — unlike relying on
 * the browser's own default view-transition reduced-motion handling
 * (inconsistent across engines), every other motion feature in this app
 * checks this explicitly (see css-results.css/css-modals.css's own
 * `@media (prefers-reduced-motion: reduce)` blocks), so this does too. */
function prefersReducedMotion() {
  return !!window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

let morphInFlight = false;

export function withCardMorphTransition(sourceCardEl, targetEl, mutate) {
  const thumbEl = sourceCardEl?.querySelector('.thumb, .thumb-ph');
  // One morph at a time: a second click while one is still running just opens
  // (no animation) — two elements can't share a view-transition-name, and the
  // browser aborts the whole transition when they do.
  if (!document.startViewTransition || !thumbEl || !targetEl || prefersReducedMotion() || morphInFlight) {
    mutate();
    return;
  }
  const NAME = 'card-morph';
  // Clear any name left behind by an earlier transition that was cut short.
  document.querySelectorAll('[style*="view-transition-name"]').forEach((node) => { node.style.viewTransitionName = ''; });
  morphInFlight = true;
  thumbEl.style.viewTransitionName = NAME;
  const transition = document.startViewTransition(async () => {
    // Wait for the picture, but never long enough for the browser to give up on
    // the transition (it aborts the DOM update after about 4 s — easy to hit
    // when the server is waking up).
    await Promise.race([Promise.resolve(mutate()), new Promise((resolve) => setTimeout(resolve, 1500))]);
    // The name moves from the card's thumbnail (old picture) to the viewer image (new
    // picture): only one element may hold it at a time or the browser aborts the morph.
    thumbEl.style.viewTransitionName = '';
    targetEl.style.viewTransitionName = NAME;
  });
  transition.finished.finally(() => {
    morphInFlight = false;
    thumbEl.style.viewTransitionName = '';
    targetEl.style.viewTransitionName = '';
  }).catch(() => {});
  // Aborted transitions reject these too; the open itself has already happened.
  transition.ready.catch(() => {});
  transition.updateCallbackDone.catch(() => {});
}

export function emptyStateMarkup(message) {
  return `<div class="state-empty"><svg width="40" height="40" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg><div>${escapeHtml(message)}</div></div>`;
}

/* ── initial "search to begin" hero, with suggested-query chips ──────────
 * UI_UX_MOTION_REDESIGN_PLAN.md §1c. Deliberately a *separate* function
 * from emptyStateMarkup() above, not a mode of it — this is only ever
 * right for the very first, no-query state (mode-provider.js's
 * setMode() and the initial markup baked into partial-main.html); a
 * "no results for your search" or an error state should stay the
 * compact, non-centered emptyStateMarkup() so a bad query doesn't shove
 * the person's next attempt below the fold. Chips call the global
 * runSuggestedSearch() (app.js) rather than importing search.js directly
 * — this module (ui-helpers.js) is meant to stay generic/dependency-free
 * (see this file's own header comment), and every other inline
 * `onclick="..."` in this app already resolves the same way.
 *
 * Takes either a variant key — 'photos' or 'docs', the two search-switch
 * targets mode-provider.js's setMode() flips between — or a literal
 * heading string, which falls back to the old plain-icon hero (no
 * illustration) with the generic chip set below. datasets.js's
 * onDatasetSwitched still passes a literal string: a dataset switch can
 * land while in *any* mode (Albums, Labels…), not just the two modes
 * that have a dedicated illustration, so it has no single variant to
 * reach for. */
const DEFAULT_SUGGESTED_QUERIES = ['family photos', 'q3 report', 'birthday party', 'meeting minutes'];

// Swap the `src` below for real artwork whenever it's ready — everything
// else here (sizing, alt text, layout) already assumes a roughly square
// illustration and doesn't need to change. alt is deliberately empty: the
// heading right below each image already says what the empty state means,
// so the image itself is decorative, not information a screen reader
// needs to announce separately.
const HERO_VARIANTS = {
  photos: {
    image: { src: './assets/img/photos.png', alt: '' },
    heading: 'Search your photos to begin',
    subtext: 'Try a description, an event name, or a year',
    chips: ['family photos', 'birthday party', 'summer vacation 2022', 'staff holiday party'],
  },
  docs: {
    image: { src: './assets/img/document.png', alt: '' },
    heading: 'Search your documents to begin',
    subtext: 'Try a filename, a topic, or a document type',
    chips: ['q3 report', 'meeting minutes', 'employee handbook', 'invoice'],
  },
};

function suggestedChipsMarkup(queries) {
  return queries.map(q => `
    <button type="button" class="suggested-chip" onclick="runSuggestedSearch('${escapeHtml(q)}')">${escapeHtml(q)}</button>
  `).join('');
}

export function emptyStateHeroMarkup(kind) {
  const variant = HERO_VARIANTS[kind];

  if (!variant) {
    // Legacy path (a literal heading, e.g. datasets.js's
    // "Search your archive to begin") — same plain-icon shape this
    // function always used before the photos/docs variants above existed.
    return `
      <div class="state-empty state-empty-hero">
        <svg width="40" height="40" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg>
        <div>${escapeHtml(kind)}</div>
        <div class="suggested-chips">${suggestedChipsMarkup(DEFAULT_SUGGESTED_QUERIES)}</div>
      </div>`;
  }

  return `
    <div class="state-empty state-empty-hero">
      <img class="state-empty-hero-img" src="${escapeHtml(variant.image.src)}" alt="${escapeHtml(variant.image.alt)}" width="280" height="280" />
      <div class="state-empty-hero-heading">${escapeHtml(variant.heading)}</div>
      <div class="state-empty-hero-subtext">${escapeHtml(variant.subtext)}</div>
      <div class="suggested-chips">${suggestedChipsMarkup(variant.chips)}</div>
    </div>`;
}

/* ── generic drag-highlight for any drop-or-click upload zone ─────────────
 * UI_UX_MOTION_REDESIGN_PLAN.md §4b. The zone's real drop behavior is
 * already handled for free — a plain <input type="file"> covers the
 * whole zone (see css-panels.css's .upload-zone comment) and a drop on it
 * fires 'change' natively, no custom drop-handling JS needed. This only
 * adds the *visual* mid-drag feedback that was missing: toggle a
 * `.dragover` class so css-panels.css can style it, nothing more.
 * dragenter/dragover both need preventDefault() — without it the browser
 * never fires 'drop' on some platforms, treating the drag as
 * "not a valid drop target" instead. */
export function wireDragHighlight(zoneEl) {
  if (!zoneEl || zoneEl.dataset.dragWired) return;
  zoneEl.dataset.dragWired = '1';
  let depth = 0; // dragenter/dragleave fire per-child-element too; only clear on the last matching leave
  const on = () => { depth++; zoneEl.classList.add('dragover'); };
  const off = () => { depth = Math.max(0, depth - 1); if (depth === 0) zoneEl.classList.remove('dragover'); };
  zoneEl.addEventListener('dragenter', e => { e.preventDefault(); on(); });
  zoneEl.addEventListener('dragover', e => e.preventDefault());
  zoneEl.addEventListener('dragleave', off);
  zoneEl.addEventListener('drop', () => { depth = 0; zoneEl.classList.remove('dragover'); });
}

/* ── card lookup store (uid -> hit) ─────────────────────────────────────
 * Populated by grid-view.js as it renders cards, read by selection-provider
 * (tagging) and lightbox.js (building the ordered lightbox list). Living
 * here — rather than in either of those — avoids a circular import between
 * them. */
const cardData = new Map();
export function setCard(uid, hit)  { cardData.set(uid, hit); }
export function getCard(uid)       { return cardData.get(uid); }

/* ── cross-dataset unique ids ─────────────────────────────────────────────
 * Now that more than one dataset can be active at once (see dataset-provider.js),
 * anything used as a DOM key or a Set/Map key needs care: an ImageHit's `id`
 * and an AlbumSummary's `folder_name` are each only unique *within* the
 * dataset they came from (see backend/services/models.py) — two different
 * datasets can easily produce the same raw id (e.g. two archives both
 * having a "Diwali 2015" folder). Scoping by dataset_id keeps every such
 * key unambiguous once results from multiple datasets are mixed together
 * on screen. */
export function scopedId(datasetId, rawId) {
  return datasetId ? `${datasetId}::${rawId}` : String(rawId);
}
