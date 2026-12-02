'use strict';

/* ============================================================================
 * query-state.js — the last successful *document* search query, so
 * features/inspect-sheet and the Peek Match hover popover (components/
 * peek-match.js) can highlight matching terms in a chunk snippet without
 * each doc card having to carry its own copy of the query that produced
 * it. Deliberately its own tiny module rather than folded into search.js
 * or ui-helpers.js — the former already has plenty going on, and the
 * latter is meant to stay generic/dependency-free (see that file's own
 * header comment); a single `let` + two functions doesn't need either.
 * ========================================================================== */
let lastDocQuery = '';

export function setLastDocQuery(query) {
  lastDocQuery = query || '';
}

export function getLastDocQuery() {
  return lastDocQuery;
}
