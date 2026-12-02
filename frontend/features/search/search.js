'use strict';

/* ============================================================================
 * search.js — the search-bar-driven modes (text / image / docs).
 *
 * Uses the Strategy pattern (Reusability/Extensibility): one class per
 * search mode, registered in a Map. Adding a new mode later means adding
 * one class + one Map entry — runSearch() itself never needs to change.
 * ========================================================================== */
import { AppConfig } from '../../config/app-config.js';
import { ValidationError, api, requireNonEmptyText } from '../../lib/api-client.js';
import { el, log, logError, escapeHtml, setGridLoading } from '../../lib/ui-helpers.js';
import { selectionStore } from '../../providers/selection-provider.js';
import { showResults } from '../../providers/results-provider.js';
import { getMode } from '../../providers/mode-provider.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';
import { setLastDocQuery } from '../../lib/query-state.js';

class SearchStrategy {
  // eslint-disable-next-line no-unused-vars
  async execute(_context) {
    throw new Error('SearchStrategy.execute() must be implemented by a subclass');
  }
}

class TextSearchStrategy extends SearchStrategy {
  async execute({ api: client, getQuery }) {
    const query = requireNonEmptyText(getQuery(), 'search text');
    const {
      matched_folders = [],
      matched_folder,
      year_range = null,
      hits,
    } = await client.searchText(query, AppConfig.searchNImages, AppConfig.searchThreshold, tenancyManager.token);
    const multiFolder = matched_folders.length > 1 ? matched_folders : null;
    return {
      resultsType: 'image',
      hits,
      folderMatch: matched_folder || (multiFolder ? multiFolder.join(', ') : null),
      yearRange: year_range,
      logMessage: `text → "${query}"`,
    };
  }
}

class ImageSearchStrategy extends SearchStrategy {
  async execute({ api: client, getFile }) {
    const file = getFile();
    if (!file) throw new ValidationError('Choose an image to search with first');
    const { hits } = await client.searchImage(file, AppConfig.searchNImages, AppConfig.searchThreshold, tenancyManager.token);
    return { resultsType: 'image', hits, folderMatch: null, logMessage: `image → ${file.name}` };
  }
}

class DocSearchStrategy extends SearchStrategy {
  async execute({ api: client, getQuery }) {
    const query = requireNonEmptyText(getQuery(), 'search text');
    const { hits } = await client.searchDoc(query, AppConfig.searchNDocs, undefined, tenancyManager.token);
    // Peek Match (components/peek-match.js) highlights this query's terms
    // in a hit's chunk_text on hover — stashed here rather than threaded
    // through applySearchResult/showResults/renderDocGrid's whole call
    // chain just to reach grid-view.js, since it's the same query for
    // every hit in this one response anyway.
    setLastDocQuery(query);
    return { resultsType: 'doc', hits, folderMatch: null, logMessage: `docs → "${query}"` };
  }
}

const searchStrategies = new Map([
  ['text',  new TextSearchStrategy()],
  ['image', new ImageSearchStrategy()],
  ['docs',  new DocSearchStrategy()],
]);

// A "pdf: <query>" / "doc: <query>" / "document: <query>" / "file: <query>"
// prefix forces document search no matter which mode/pill is currently
// active — a guaranteed, mode-independent way to search documents (and hit
// the literal-filename-match boost in DocSearchService) even if the active
// mode is stuck on something else. Case-insensitive; optional space after
// the colon ("pdf:report" and "pdf: report" both work).
const DOC_QUERY_PREFIX_PATTERN = /^(pdf|docx?|documents?|file)\s*:\s*/i;

// No prefix needed if the query already looks like an actual filename —
// "print.pdf", "Q3_Budget_Report_2020.pdf" — since typing a name with its
// extension is unambiguously a document lookup, never a photo search.
const DOC_FILENAME_PATTERN = /\.(pdf|docx?|txt|md|rtf|pptx?|xlsx?|csv)$/i;

function resolveSearchRequest(rawQuery) {
  const trimmed = rawQuery.trim();

  const prefixMatch = DOC_QUERY_PREFIX_PATTERN.exec(trimmed);
  if (prefixMatch) {
    return { mode: 'docs', query: trimmed.slice(prefixMatch[0].length) };
  }
  if (DOC_FILENAME_PATTERN.test(trimmed)) {
    return { mode: 'docs', query: trimmed };
  }
  return { mode: getMode(), query: rawQuery };
}

export async function runSearch() {
  const { mode, query } = resolveSearchRequest(el('text-q').value);
  const strategy = searchStrategies.get(mode);
  if (!strategy) return;

  await execute(mode, strategy, { api, getQuery: () => query });
}

// Runs the image-search strategy directly against an already-picked File —
// used by the camera-icon popover (partial-header.html's
// #img-search-popover, wired up in app.js's onImageSearchFileChange),
// which searches the instant a file is chosen or dropped rather than
// going through the query box + Search button the way text/doc search do.
// Independent of the current Text/Docs pill, same as mode-provider.js's
// header comment describes.
export async function runImageSearchWithFile(file) {
  if (!file) return;
  await execute('image', searchStrategies.get('image'), { api, getFile: () => file });
}

// Suggested-query chips on the initial empty state (ui-helpers.js's
// emptyStateHeroMarkup / partial-main.html's static markup) — fills the
// box and runs the same runSearch() path a person typing + hitting
// Search would, rather than a separate one-off search call, so it picks
// up whatever mode is active exactly like a real query would.
export function runSuggestedSearch(query) {
  el('text-q').value = query;
  runSearch();
}

async function execute(mode, strategy, context) {
  setGridLoading('Searching…', { type: mode === 'docs' ? 'doc' : 'image' });
  selectionStore.clear();

  try {
    const result = await strategy.execute(context);
    applySearchResult(result);
  } catch (err) {
    if (err instanceof ValidationError) { logError(err); return; }
    logError(err, 'search failed');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}

function applySearchResult({ folderMatch, yearRange, resultsType, hits, logMessage }) {
  if (folderMatch) log(`event match: "${folderMatch}"`, 'ok');
  if (yearRange) log(`year range: ${yearRange[0]}–${yearRange[1]}`, 'ok');

  const count = hits.length;
  el('results-count').textContent = resultsType === 'doc'
    ? `${count} document${count !== 1 ? 's' : ''}`
    : `${count} results`;

  log(`${logMessage} → ${count} result(s)`, 'ok');
  showResults(hits, resultsType);
}
