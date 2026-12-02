'use strict';

/* ============================================================================
 * results-provider.js — "how search results get shown and paged", regardless
 * of which feature produced them (text/image/doc search). Owns the
 * PaginationController class (moved here from the old
 * state.js) and the single resultsController instance every one of those
 * flows shares.
 *
 * Rendering itself is delegated to components/grid-view.js and
 * components/pagination-bar.js — this file is state + the glue that calls
 * them when the page changes.
 * ========================================================================== */
import { AppConfig } from '../config/app-config.js';
import { clampInt } from '../lib/api-client.js';
import { renderGrid, renderDocGrid, renderMixedGrid } from '../components/grid-view.js';
import { renderPagination } from '../components/pagination-bar.js';

/* ── PaginationController ───────────────────────────────────────────────
 * Owns exactly one thing: "given N items and a page size, which slice is
 * currently visible". Page number can never go negative or past the end —
 * that invariant is enforced in one place instead of at every call site. */
export class PaginationController {
  #items = [];
  #pageSize = 1;
  #page = 1;
  #onChange;

  constructor({ pageSize, onChange } = {}) {
    this.pageSize = pageSize;
    this.#onChange = typeof onChange === 'function' ? onChange : () => {};
  }

  set pageSize(value) {
    const n = Math.trunc(Number(value));
    this.#pageSize = n > 0 ? n : 1; // a page size of 0 or below would divide-by-zero downstream
  }
  get pageSize() { return this.#pageSize; }

  setItems(items) {
    this.#items = Array.isArray(items) ? Object.freeze(items.slice()) : Object.freeze([]);
    this.#page = 1;
    this.#onChange(this);
  }

  // State-only reset: same items/page reset as setItems([]), but skips
  // #onChange — no render, no pagination update. For callers that are about
  // to draw their own thing into #grid immediately afterward (every
  // clearResults() caller today — see results-provider.js's own comment on
  // clearResults() below) and never wanted setItems([])'s render in the
  // first place. Kept as its own method rather than a `setItems([], {silent})`
  // flag so call sites read as "reset" vs. "reset and render" at a glance.
  resetItems() {
    this.#items = Object.freeze([]);
    this.#page = 1;
  }

  get totalItems() { return this.#items.length; }
  get totalPages()  { return Math.max(1, Math.ceil(this.#items.length / this.#pageSize)); }
  get page()        { return this.#page; }

  goTo(page) {
    this.#page = clampInt(page, 1, this.totalPages);
    this.#onChange(this);
  }

  currentPageItems() {
    const start = (this.#page - 1) * this.#pageSize;
    return this.#items.slice(start, start + this.#pageSize);
  }
}

let currentResultsType = 'image'; // 'image' | 'doc' | 'mixed'

// The last real search's hits/type, kept so a tag filter (a client-side view
// on top of whatever's on screen) can be applied and then cleared back to
// the underlying search results, rather than losing them.
let lastSearchHits = [];
let lastSearchType = 'image';
let activeTagName = null;

const resultsController = new PaginationController({
  pageSize: AppConfig.pageSizeImages,
  onChange: renderCurrentResultsPage,
});

/* ── public entry points ────────────────────────────────────────────────── */
export function showResults(hits, type) {
  currentResultsType = type === 'doc' ? 'doc' : 'image';
  lastSearchHits = hits || [];
  lastSearchType = currentResultsType;
  activeTagName = null; // a fresh search always supersedes any tag filter
  resultsController.pageSize = currentResultsType === 'doc' ? AppConfig.pageSizeDocs : AppConfig.pageSizeImages;
  resultsController.setItems(lastSearchHits);
}

// Bug fix (GRID_EMPTY_STATE_RACE_FIX_PLAN.md): this used to call
// resultsController.setItems([]), which — via #onChange ->
// renderCurrentResultsPage() -> renderGrid([])/renderDocGrid([]) ->
// withGridTransition() -> document.startViewTransition() — queued a
// deferred "No results found"/"No matching documents found" write to
// #grid. Every one of this function's callers (mode-provider.js's
// setMode('text')/setMode('docs'), albums.js, documents.js, people.js)
// immediately overwrites #grid with its own content right after calling
// this, so that deferred write had nothing to do but land late and
// clobber whatever the caller had just drawn (the reported bug: the
// empty-state hero showing, then vanishing under "No results found").
// resetItems() does the same items/page reset without ever touching
// #grid, so there's no render left to race.
export function clearResults() {
  lastSearchHits = [];
  activeTagName = null;
  resultsController.resetItems();
}

/* ── tag filter: a client-side view over a tagged group ─────────────────
 * A tag/label can carry both photos and documents at once now that
 * Issue 2 (DRIVE_LABELS_SELECTION_PLAN.md) lets documents be tagged too
 * — 'mixed' renders through renderMixedGrid, which builds each card with
 * whichever of the two per-type card builders its doc_type calls for
 * (see grid-view.js). */
export function getActiveTagFilter() {
  return activeTagName;
}

export function showTagFilter(name, items) {
  activeTagName = name;
  currentResultsType = 'mixed';
  resultsController.pageSize = AppConfig.pageSizeImages;
  resultsController.setItems(items);
}

export function clearTagFilter() {
  if (activeTagName === null) return;
  activeTagName = null;
  currentResultsType = lastSearchType;
  resultsController.pageSize = currentResultsType === 'doc' ? AppConfig.pageSizeDocs : AppConfig.pageSizeImages;
  resultsController.setItems(lastSearchHits);
}

export function goToPage(n) {
  resultsController.goTo(n);
  document.querySelector('.results-bar')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

/* ── internal: page change -> render ────────────────────────────────────── */
function renderCurrentResultsPage() {
  const items = resultsController.currentPageItems();
  if (currentResultsType === 'doc') renderDocGrid(items);
  else if (currentResultsType === 'mixed') renderMixedGrid(items);
  else renderGrid(items);

  renderPagination({
    currentPage: resultsController.page,
    totalPages: resultsController.totalPages,
    totalItems: resultsController.totalItems,
  }, goToPage);
}
