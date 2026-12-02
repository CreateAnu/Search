'use strict';

/* ============================================================================
 * peek-match.js — "Peek Match" (UI_UX_MOTION_REDESIGN_PLAN.md §3b's
 * hover-gated workaround, adopted after a follow-up round on that plan).
 *
 * grid-view.js's doc cards deliberately don't show which chunk matched
 * by default (see that file's own comment on this — it's retrieval
 * machinery, not something worth permanent card real estate). This adds
 * it back as an opt-in, hover/focus-revealed popover instead of
 * reversing that default: the matching chunk_text a doc search response
 * already returns (backend/services/models.py's DocHit.to_dict() — no
 * backend change needed, the field was already on the wire, just unused)
 * shown 2 lines at a time, with the query's own terms highlighted.
 *
 * One shared popover element (#peek-match-popover, see partial-main.
 * html), not one per card — position:fixed and repositioned per-hover,
 * so it can float outside any one card's own bounds/overflow:hidden
 * without every doc card in a page of results carrying its own mostly-
 * unused DOM node.
 * ========================================================================== */
import { el, escapeHtml } from '../lib/ui-helpers.js';
import { getLastDocQuery } from '../lib/query-state.js';

const SHOW_DELAY_MS = 350; // settles past a fast mouse sweep across many cards
const HIDE_DELAY_MS = 100;

let showTimer = null;
let hideTimer = null;

/** Escapes the raw chunk text first (this is still untrusted document
 * content, same as any other filename/metadata field elsewhere in this
 * app), then wraps the query's own terms in <mark> — matching against
 * the *already-escaped* text and escaped terms, so a literal HTML
 * special character typed into the search box can't do anything but
 * fail to match, never re-open a tag. The one bit of raw markup this
 * function introduces (the <mark> tags themselves) is a fixed string
 * this code writes, not anything derived from the chunk text or query. */
function highlightChunkText(rawText, query) {
  const escaped = escapeHtml(rawText || '');
  const terms = (query || '').split(/\s+/).map(t => t.trim()).filter(Boolean);
  if (!terms.length) return escaped;
  const pattern = terms
    .map(t => escapeHtml(t).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
    .filter(Boolean)
    .join('|');
  if (!pattern) return escaped;
  const re = new RegExp(`(${pattern})`, 'gi');
  return escaped.replace(re, '<mark>$1</mark>');
}

function showPeek(cardEl, chunkText) {
  const popover = el('peek-match-popover');
  if (!popover) return;
  popover.innerHTML = highlightChunkText(chunkText, getLastDocQuery());

  // Fixed positioning (not absolute) so this floats above sibling cards
  // and isn't clipped by .card's own overflow:hidden or the grid's —
  // see this file's header comment. Clamped to the viewport width so a
  // card near the right edge doesn't push the popover off-screen; not
  // re-positioned on scroll (a quick hover peek isn't expected to
  // survive a scroll anyway — see wireDocCardPeek's hide-on-scroll note
  // below for the one case that does need handling).
  const rect = cardEl.getBoundingClientRect();
  const width = 280;
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
  popover.style.width = `${width}px`;
  popover.style.left = `${left}px`;
  popover.style.top = `${rect.bottom + 6}px`;
  popover.classList.add('visible');
}

function hidePeek() {
  el('peek-match-popover')?.classList.remove('visible');
}

// Registered once at module load, not per-card (grid-view.js calls
// wireDocCardPeek once per doc card, and the grid gets torn down and
// rebuilt on every new search — a listener added inside that function
// would leak one extra `window` scroll listener per card, per search,
// forever). A hover that's mid-delay (or a popover already showing)
// when the page scrolls would otherwise end up positioned over empty
// space — showPeek's rect is only ever read at show-time, not tracked
// live, so closing immediately is simpler and safer than repositioning
// on every scroll frame for what's meant to be a momentary peek.
window.addEventListener('scroll', () => { clearTimeout(showTimer); hidePeek(); }, { passive: true, capture: true });

/** Wires the hover/focus popover onto one doc card. No-op — never
 * attaches a single listener — if this hit has no chunk_text at all
 * (e.g. Documents-mode folder browsing, which isn't a search result and
 * never had a matching chunk to begin with). */
export function wireDocCardPeek(cardEl, chunkText) {
  if (!chunkText) return;

  const scheduleShow = () => {
    clearTimeout(hideTimer);
    clearTimeout(showTimer);
    showTimer = setTimeout(() => showPeek(cardEl, chunkText), SHOW_DELAY_MS);
  };
  const scheduleHide = () => {
    clearTimeout(showTimer);
    hideTimer = setTimeout(hidePeek, HIDE_DELAY_MS);
  };

  cardEl.addEventListener('mouseenter', scheduleShow);
  cardEl.addEventListener('mouseleave', scheduleHide);
  // focusin/focusout (not focus/blur) so keyboard users tabbing through
  // the grid (see ui-helpers.js's makeFocusable) get the same popover,
  // and it still fires correctly given .card-quicklook/.card-check are
  // themselves focusable children of the card.
  cardEl.addEventListener('focusin', scheduleShow);
  cardEl.addEventListener('focusout', scheduleHide);
}
