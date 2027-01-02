'use strict';

/* ============================================================================
 * mode-provider.js — which top-level search mode is active (text / docs) and
 * the header/panel changes that go with switching between them. Kept as its
 * own tiny module because both search.js and datasets.js need to know the
 * current mode without depending on the whole app.js entry point (which is
 * what actually owns the mode-switch-icon click handler).
 *
 * Image search isn't a mode here — it's a one-off action triggered from the
 * camera icon inside the search bar (see partial-header.html's
 * #img-search-popover and search.js's runImageSearchWithFile), independent
 * of whatever mode is currently active, the same way a doc-filename query
 * typed into the text box works regardless of mode.
 *
 * There's no "Text" icon/pill either — Text is the default, baseline mode,
 * not something worth its own explicit button. A pill used to exist purely
 * as an escape hatch back to Text from whatever other mode was active;
 * now that job falls to the search box itself, via onSearchBoxFocus below:
 * clicking (or tabbing) into it while Docs or Albums is active *is* the
 * "I want to search photos by text now" signal, so it switches back to
 * Text on its own — see app.js, which wires this to the box's 'focus'
 * event. Docs keeps its own explicit toggle (now the leading icon in the
 * search bar — #mode-switch-btn, see partial-header.html and
 * SEARCH_BAR_MODE_SWITCH_PLAN.md — previously a separate `Docs` text
 * pill) plus its own sidebar nav button, since it's a genuinely separate
 * index (documents vs. photos), not just "some other mode" the way
 * Text-vs-everything-else used to be framed.
 *
 * That icon and the sidebar's "Browse documents" button both land on
 * setMode('docs'), but they mean different things: the icon just picks
 * which corpus a typed query searches, the sidebar button means "show me
 * everything, browsable by folder". setMode()'s `browse` option (default
 * false) is what keeps those apart — only browse:true (every sidebar
 * Albums/Documents/Labels button) triggers the folder-cover/album-cover/
 * label-list auto-load; the icon's toggleSearchMode() below omits it, the
 * same way switching to Text was always search-only, never a "browse
 * every photo" action.
 *
 * Note: the "People" mode (face-cluster browsing) was removed when the
 * backend dropped face detection/person clustering for v1 — see
 * backend/STRUCTURE.md's "face detection / person clustering removed for
 * v1" migration note. It may come back as a separate, independently
 * deployed service later.
 * ========================================================================== */
import { el, emptyStateHeroMarkup } from '../lib/ui-helpers.js';
import { loadAlbumCovers } from '../features/albums/albums.js';
import { loadDocFolders } from '../features/documents/documents.js';
import { loadLabels } from '../features/labels/labels.js';
import { clearResults } from './results-provider.js';
import { hidePagination } from '../components/pagination-bar.js';

let mode = 'text';

// setMode('text')/setMode('docs') end by focusing the search box themselves
// (see below) — armed just before that call so onSearchBoxFocus can tell
// "the mode switch itself just moved focus here" apart from "the person
// actually clicked/tabbed into the box", and ignore the former. Only armed
// when the box doesn't already have focus, since .focus() on an
// already-focused element fires no 'focus' event at all — arming it
// unconditionally would leave it stuck true, wrongly swallowing the next
// genuine focus.
let suppressNextFocusSwitch = false;

// Whether the Labels sub-list (partial-sidebar.html's
// #sidebar-labels-sublist) is expanded or collapsed *while Labels is the
// active mode* — a real, independent dropdown state, not just "are we in
// Labels mode" (see applyLabelsSublistVisibility below, which combines
// both). Starts expanded to match the design reference, and persists
// across mode switches for the rest of the session — like an ordinary
// tree item, folding it away and switching to Documents and back doesn't
// forget that you folded it.
let labelsExpanded = true;

export function getMode() { return mode; }

/** Combines "is Labels even the active mode" (setMode() hides the list
 * outright on any other mode — a stale label list under an unhighlighted
 * nav row would make no sense) with the independent labelsExpanded flag
 * above (onLabelsNavClick below's own on/off switch) into the one
 * [hidden] attribute the list actually has. Also keeps the Labels row's
 * own chevron rotation/aria-expanded in sync — see css-sidebar.css's
 * .sidebar-nav-btn.expanded .sidebar-nav-chevron. */
function applyLabelsSublistVisibility() {
  const sublist = el('sidebar-labels-sublist');
  const navBtn = el('nav-labels');
  if (!sublist) return;
  const expanded = (mode === 'labels') && labelsExpanded;
  sublist.hidden = !expanded;
  if (navBtn) {
    navBtn.classList.toggle('expanded', labelsExpanded);
    navBtn.setAttribute('aria-expanded', String(labelsExpanded));
  }
}

/** The Labels row (partial-sidebar.html's single #nav-labels button — the
 * label text and its chevron used to be two separate buttons; merged into
 * one, since "switch to Labels" and "show the Labels list" were never
 * really two different intents worth two different clicks). Entering
 * Labels from any other mode always opens the list in the same click —
 * labelsExpanded is forced true here rather than left at whatever an
 * earlier visit's collapse set it to, so clicking "Labels" reliably shows
 * the list every time, not just the first time. Clicking again while
 * Labels is already active instead folds/unfolds the list in place
 * (the cover-card grid stays put) — ordinary disclosure-row behavior,
 * now that there's only the one control to carry both jobs. */
export function onLabelsNavClick() {
  if (mode !== 'labels') {
    labelsExpanded = true;
    setMode('labels', { browse: true });
    return;
  }
  labelsExpanded = !labelsExpanded;
  applyLabelsSublistVisibility();
}

export function setMode(m, { browse = false } = {}) {
  mode = m;
  syncModeSwitchButton(m);
  el('nav-albums')?.classList.toggle('active', m === 'albums');
  el('nav-documents')?.classList.toggle('active', m === 'docs');
  el('nav-labels')?.classList.toggle('active', m === 'labels');
  applyLabelsSublistVisibility();
  const controls = el('controls-bar');   // no longer in the page (the tray shows the selection)
  if (controls) controls.style.display = (m === 'docs') ? 'none' : '';
  el('text-q').placeholder = m === 'docs'
    ? 'Search documents — meeting minutes, reports, programmes…'
    : 'Search photos by description, event, year…';
  if (m === 'text' || m === 'docs') {
    if (document.activeElement !== el('text-q')) suppressNextFocusSwitch = true;
    el('text-q').focus();
  }
  // browse (default false) distinguishes "enter this mode to browse its
  // full contents" (the sidebar's Albums/Documents/Labels buttons, which
  // all pass browse:true below) from "enter this mode as a search
  // target" (the header's #mode-switch-btn, via toggleSearchMode() —
  // Text's own equivalent, i.e. no auto-load, has always been the
  // default here; docs used to get no such choice and always
  // auto-loaded folders regardless of which of the two ways got you
  // here, which is what made the search-switch icon behave like a
  // second, redundant "Browse documents" button instead of a plain
  // search-target toggle. See the m === 'docs' && !browse branch below,
  // and this file's own header comment on the icon vs. the sidebar nav
  // button being genuinely different intents now.
  if (m === 'albums' && browse) loadAlbumCovers();
  if (m === 'docs' && browse) loadDocFolders();
  if (m === 'labels' && browse) loadLabels();
  // Bug fix: entering Docs/Albums/Labels always repopulated the grid
  // (loadDocFolders()/loadAlbumCovers() above), but coming back to Text
  // had no equivalent — the previous mode's results (e.g. every document)
  // just sat there while the placeholder/icon quietly claimed Photos mode
  // was active. setMode('text') only fires on an actual transition into
  // Text (see onSearchBoxFocus's `mode !== 'text'` guard and
  // toggleSearchMode's ternary — neither calls it redundantly), so it's
  // safe to unconditionally reset here rather than guessing which mode we
  // came from. Mirrors datasets.js's onDatasetSwitched, which resets the
  // grid to the same "search to begin" prompt for the same reason.
  if (m === 'text') {
    clearResults();
    hidePagination();
    el('grid').innerHTML = emptyStateHeroMarkup('photos');
    el('results-count').textContent = '';
  }
  // Docs' own version of the reset above — only when *not* browsing (a
  // real browse call already fills the grid with folder covers itself,
  // via loadDocFolders() above, and shouldn't have that immediately
  // clobbered by this). This is what makes the search-switch icon show
  // an empty "search documents" hero instead of the folder grid.
  if (m === 'docs' && !browse) {
    clearResults();
    hidePagination();
    el('grid').innerHTML = emptyStateHeroMarkup('docs');
    el('results-count').textContent = '';
  }
}

// Keeps #mode-switch-btn showing whatever mode is actually active,
// regardless of which of setMode()'s four callers changed it (this
// button's own click, the sidebar's Documents nav item, or the search
// box focus-reverting to Text) — living inside setMode() itself rather
// than in the button's click handler is what makes that true; see
// partial-header.html's own comment on this button.
//
// Also fires the actual swap animation (see css-header.css's
// .ms-swap-fwd/.ms-swap-rev + @keyframes) — but only on a real change,
// keyed off the button's own current class rather than trusting the
// caller to know the previous mode, so a redundant setMode('docs') call
// while already in docs mode (or the very first setMode('text') call on
// page load) can't fire a spurious replay.
function syncModeSwitchButton(m) {
  const btn = el('mode-switch-btn');
  if (!btn) return;
  const showingDocs = m === 'docs';
  const wasShowingDocs = btn.classList.contains('showing-docs');
  btn.classList.toggle('showing-docs', showingDocs);

  if (showingDocs !== wasShowingDocs) {
    // Drop any swap still mid-flight and force a reflow before re-adding
    // — without this, re-adding the same class name (e.g. a rapid
    // double-click landing back on the same direction) is a no-op and
    // the animation never restarts. Interrupting the previous swap this
    // way means it jumps to the new direction's 0% keyframe rather than
    // continuing smoothly from wherever it was — a cosmetic trade-off,
    // not a sync one: .showing-docs (above) always reflects the true
    // mode instantly, and animationend below guarantees the swap
    // classes never accumulate.
    btn.classList.remove('ms-swap-fwd', 'ms-swap-rev');
    void btn.offsetWidth;
    btn.classList.add(showingDocs ? 'ms-swap-fwd' : 'ms-swap-rev');
    if (!btn.dataset.msSwapListenerAttached) {
      btn.dataset.msSwapListenerAttached = '1';
      btn.addEventListener('animationend', () => {
        btn.classList.remove('ms-swap-fwd', 'ms-swap-rev');
      });
    }
  }

  const label = showingDocs ? 'Switch to photo search' : 'Switch to document search';
  btn.setAttribute('aria-label', label);
  btn.title = label;
}

// The search bar's new leading icon (see partial-header.html) — a thin
// wrapper around setMode(), not a second state machine: Photos and Docs
// are the only two modes it ever needs to flip between (clicking it from
// Albums/Labels isn't a case the UI exposes — the icon only lives in the
// search bar, which those two modes don't use), so this always resolves
// to the mode the icon *isn't* currently showing.
export function toggleSearchMode() {
  setMode(mode === 'docs' ? 'text' : 'docs');
}

// The search box's one-way ticket back to Text — see the header comment
// above. Wired up in app.js as a 'focus' listener on #text-q, so it fires
// for both a mouse click and a keyboard Tab into the box.
export function onSearchBoxFocus() {
  if (suppressNextFocusSwitch) { suppressNextFocusSwitch = false; return; }
  if (mode !== 'text') setMode('text');
}