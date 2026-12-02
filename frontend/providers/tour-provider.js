'use strict';

/* ============================================================================
 * tour-provider.js — GUEST_DEMO_MODE_PLAN.md §5. The step list + the tour's
 * state machine (current index, start/next/back/end). No rendering here —
 * components/tour-overlay.js owns the spotlight/tooltip markup and calls
 * into this module for "what does the current step look like, and what
 * happens when we move to another one". Same split as
 * providers/selection-provider.js (state) vs features/selection/selection.js
 * (the flow that acts on it).
 *
 * MERGE NOTE — read this before touching this file from another phase/plan:
 * every step below targets a plain CSS selector for an element that already
 * exists in the DOM (almost always an existing id — #nav-albums,
 * #apply-tag-btn, #pf-drive-btn, etc.), and every DOM interaction a step
 * needs (opening the profile drawer, expanding an accordion, selecting a
 * demo card so the tray has something to show) is done by dispatching a
 * real click on the element that already owns that behavior — profile.js's
 * own listeners, the accordion's own delegated click handler, selection-
 * provider.js's own toggleSelect() — rather than importing and calling
 * another feature's private functions. That means:
 *   - Phase 3 (locking every write control, providers/guest-lock-provider.js)
 *     only ever adds a class/attribute (`.locked-in-demo`, `disabled`,
 *     `title`) to elements this file already points at by id — confirmed
 *     true once that phase actually landed, not just a hope going in. It
 *     never renamed or removed any of them, so nothing here needed to
 *     change to pick it up (see the STEPS doc comment below for the one
 *     place their behavior actually interacts — Move/Delete's own,
 *     separate visibility gate).
 *   - Any other in-flight branch that changes profile.js/selection-
 *     provider.js/etc.'s internals is safe too, as long as the public ids
 *     /behavior of the elements listed in STEPS below stay put — this file
 *     never imports those modules' private helpers, only the two exported
 *     selection-provider.js bits it needs to stage the tray demo (see
 *     ensureCardSelected below), so there's very little surface for a
 *     conflict to land on in the first place.
 * If a selector genuinely gets renamed elsewhere, this is the one place
 * that needs to know — see STEPS.
 *
 * UI_UX_MOTION_REDESIGN_PLAN.md §4a split #pf-panel's body into two tabs
 * (Data Sources / Account & System) without renaming anything — but a
 * step's target now has to be on whichever tab is active to be
 * spotlightable at all, so the four drawer-targeting steps below each
 * call ensureTabActive() first, the same idempotent-helper pattern as
 * ensureDrawerOpen()/ensureAccordionOpen() above them.
 * ========================================================================== */
import { selectionStore, toggleSelect } from './selection-provider.js';
import { setMode } from './mode-provider.js';

/** How long to wait after triggering something that opens with a CSS
 * transition (the profile drawer's slide-in, the tray's slide-up) before
 * measuring its position — matches --dur-slow (css-base.css) plus a small
 * buffer. Only ever awaited when a beforeShow hook actually changed
 * something; an already-open drawer/already-visible tray costs nothing. */
const TRANSITION_SETTLE_MS = 300;

function wait(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

/** True once the element exists, isn't display:none/visibility:hidden, and
 * actually intersects the viewport — not just "present in the DOM". A
 * transform-based hide (the tray's translateY(100%), the drawer's
 * translateX(100%)) still lays the element out, so a plain offsetParent/
 * display check alone would call both of those "visible" even when fully
 * off-screen; checking the rendered rect against the viewport catches both
 * without this file needing to know *how* each component hides itself. */
export function isOnScreen(node) {
  if (!node || !node.isConnected) return false;
  const style = getComputedStyle(node);
  if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
  const rect = node.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  return rect.bottom > 0 && rect.right > 0 &&
         rect.top < (window.innerHeight || document.documentElement.clientHeight) &&
         rect.left < (window.innerWidth || document.documentElement.clientWidth);
}

/* ── side-effect helpers — each is idempotent (safe to call on every
 * show(), whether or not a previous step already did it, and whether or
 * not the guest closed/reopened something manually in between) ────────── */

/** Opens the profile drawer via its own avatar-button click handler
 * (profile.js's togglePanel) if it isn't open already. Returns true if
 * this call is what opened it, so the caller knows whether to wait out
 * the slide-in transition. */
function ensureDrawerOpen() {
  const panel = document.getElementById('pf-panel');
  const btn = document.getElementById('pf-avatar-btn');
  if (!panel || !btn) return false;
  if (panel.classList.contains('open')) return false;
  btn.click(); // profile.js's own openPanel() — this file never imports it directly
  return true;
}

/** Expands one of the drawer's [data-accordion] sections via its own head
 * button, the same delegated handler profile.js already wires up on
 * #pf-panel — reused rather than duplicated here. No-op if already open
 * or the accordion isn't in the DOM. */
function ensureAccordionOpen(accordionId) {
  const acc = document.getElementById(accordionId);
  if (!acc || acc.classList.contains('open')) return false;
  acc.querySelector('.pf-accordion-head')?.click();
  return true;
}

/** Switches the drawer to the given tab ('data' | 'account') via its own
 * tab button click (profile.js's setPfTab) — UI_UX_MOTION_REDESIGN_PLAN.
 * md §4a split #pf-panel's single scrolling body into two tabs, so a
 * step whose target now lives on the non-default tab (Account & System)
 * has to switch first or it's spotlighting a `hidden` element. Every
 * control's id stayed put across that split (see partial-header.html's
 * own comment on this), so no selector below needed to change — only
 * this one new beforeShow call, added to the four steps whose targets
 * moved. No-op (returns false) if the requested tab's already active. */
function ensureTabActive(tabName) {
  const btn = document.getElementById(tabName === 'account' ? 'pf-tab-account-btn' : 'pf-tab-data-btn');
  if (!btn || btn.classList.contains('active')) return false;
  btn.click();
  return true;
}

// The one demo card the tour itself selected (if any), so teardown() can
// undo exactly that and nothing else — never a blanket clearSelection(),
// in case the guest selected other cards of their own while the tour was
// open (see teardown()).
let tourSelectedUid = null;
// Whether *this tour* is the one that opened the drawer, so teardown()
// only closes it if the guest didn't already have it open on their own
// before reaching step 11.
let tourOpenedDrawer = false;

/** Makes sure at least one demo card is selected, so the tray/its buttons
 * have something real to show (GUEST_DEMO_MODE_PLAN.md §5.2's beforeShow,
 * extended from "the target's collapsed" to "the target has nothing to
 * show yet"). Falls back to switching into Albums view first if nothing's
 * on screen to select at all — the same thing clicking the sidebar's
 * Albums row (step 4) does — so this step demos correctly even if a guest
 * opens the tour before browsing anything themselves. Leaves whatever the
 * guest already had selected alone; only ever selects one *additional*
 * card if nothing at all is selected yet. */
async function ensureCardSelected() {
  if (selectionStore.size > 0) return; // guest (or an earlier pass through this step) already has something selected
  let card = document.querySelector('.card[data-uid]');
  if (!card) {
    setMode('albums');
    // loadAlbumCovers() runs inside setMode() without a promise this file
    // can await — give the grid a moment to paint, then look again. A
    // fixed delay rather than a MutationObserver: this only ever gates a
    // tour step from advancing, never the app's own real loading state,
    // so "roughly long enough" is fine and keeps this file from having to
    // understand albums.js's internals.
    await wait(450);
    card = document.querySelector('.card[data-uid]');
  }
  if (!card) return; // still nothing (e.g. an empty demo dataset) — the fallback selector in STEPS takes over
  const uid = card.dataset.uid;
  toggleSelect(uid);
  tourSelectedUid = uid;
}

/** One stop per real feature — GUEST_DEMO_MODE_PLAN.md §5.3. `body` is
 * plain factual copy, never a CTA (§4.4) — steps 8–14 point at controls
 * that Phase 3's guest-lock-provider.js locks (greys out, real `disabled`
 * attribute, "Demo" badge), so their copy explains what the control would
 * do in a real account rather than inviting a click. `fallbackSelector`
 * is used when `selector` isn't on-screen at all (see isOnScreen above) —
 * most steps don't need one; the tray/tray-action steps do, because
 * providers/selection-provider.js's updateTray() only ever shows
 * bulk-move-btn/bulk-delete-btn once Drive's connected, which a guest
 * session can never be (Drive-connect is itself one of the locked
 * controls — see guest-lock-provider.js's own comment on this being a
 * deliberate second, independent reason those two are inert). Locking a
 * control doesn't hide it, so apply-tag-btn/pf-drive-btn/pf-storage-link/
 * etc. all keep resolving to themselves just fine, greyed-out badge and
 * all — it's only Move/Delete's separate visibility gate that stops them
 * from ever being a spotlightable element on their own, permanently, not
 * just until some later phase changes something. */
const STEPS = [
  {
    title: 'Search by meaning',
    body: 'Type a description, an event, or a year — this searches what\u2019s actually in the photo or document, not just its filename.',
    selector: '#text-q',
    placement: 'bottom',
  },
  {
    title: 'Photos \u2194 Docs',
    body: 'This switch flips the search bar between your photos and your documents.',
    selector: '#mode-switch-btn',
    placement: 'bottom',
  },
  {
    title: 'Search by image',
    body: 'Upload a photo instead of typing — it finds similar or matching images the same way.',
    selector: '#img-search-btn',
    placement: 'bottom',
  },
  {
    title: 'Albums',
    body: 'Browse every album in the demo library, grouped the way they\u2019d be grouped in a real account.',
    selector: '#nav-albums',
    placement: 'right',
  },
  {
    title: 'Documents',
    body: 'The same idea, for documents — PDFs, spreadsheets, and more, organized into folders.',
    selector: '#nav-documents',
    placement: 'right',
  },
  {
    title: 'Labels',
    body: 'Anything tagged gets collected here too, so you can pull up "Founders Day" or "Q3 report" as its own list.',
    selector: '#nav-labels',
    placement: 'right',
  },
  {
    title: 'Select to act on results',
    body: 'Select any photo or document and a toolbar like this slides up from the bottom \u2014 Apply tag, Move, and Delete all live here.',
    selector: '#tray',
    fallbackSelector: '#grid',
    placement: 'top',
    beforeShow: ensureCardSelected,
  },
  {
    title: 'Apply tag',
    body: 'In a real account, this saves the tag you type above onto everything selected.',
    selector: '#apply-tag-btn',
    fallbackSelector: '#tray',
    placement: 'top',
    beforeShow: ensureCardSelected,
  },
  {
    title: 'Move — not available in the demo',
    body: 'In a real account, this moves everything selected into a different album or folder.',
    selector: '#bulk-move-btn',
    fallbackSelector: '#tray',
    placement: 'top',
    beforeShow: ensureCardSelected,
  },
  {
    title: 'Delete — not available in the demo',
    body: 'In a real account, this removes everything selected for good.',
    selector: '#bulk-delete-btn',
    fallbackSelector: '#tray',
    placement: 'top',
    beforeShow: ensureCardSelected,
  },
  {
    title: 'Your account',
    body: 'This is where sign-in, Google Drive, and uploads live — all real controls, laid out exactly like a signed-in account.',
    selector: '#pf-avatar-btn',
    placement: 'left',
    beforeShow: async () => { if (ensureDrawerOpen()) { tourOpenedDrawer = true; await wait(TRANSITION_SETTLE_MS); } },
  },
  {
    title: 'Connect Google Drive — not available in the demo',
    body: 'In a real account, this links your Google Drive so its photos and documents get indexed here too.',
    selector: '#pf-drive-btn',
    placement: 'left',
    beforeShow: async () => {
      const openedDrawer = ensureDrawerOpen();
      if (openedDrawer) tourOpenedDrawer = true;
      const switchedTab = ensureTabActive('data');
      if (openedDrawer || switchedTab) await wait(TRANSITION_SETTLE_MS);
    },
  },
  {
    title: 'Insert Files From Drive / Upload — not available in the demo',
    body: 'In a real account, either brings new photos or documents in \u2014 straight from Drive, or from a file on your device.',
    selector: '#pf-drivefiles-accordion',
    placement: 'left',
    beforeShow: async () => {
      const openedDrawer = ensureDrawerOpen();
      if (openedDrawer) tourOpenedDrawer = true;
      const switchedTab = ensureTabActive('data');
      const openedAccordion = ensureAccordionOpen('pf-drivefiles-accordion');
      if (openedDrawer || switchedTab || openedAccordion) await wait(TRANSITION_SETTLE_MS);
    },
  },
  {
    title: 'Manage storage — not available in the demo',
    body: 'This is where a real account would see how much storage its photos and documents are using.',
    selector: '#pf-storage-link',
    placement: 'left',
    beforeShow: async () => {
      const openedDrawer = ensureDrawerOpen();
      if (openedDrawer) tourOpenedDrawer = true;
      const switchedTab = ensureTabActive('account');
      if (openedDrawer || switchedTab) await wait(TRANSITION_SETTLE_MS);
    },
  },
  {
    title: 'Exit demo',
    body: 'This always works \u2014 it takes you back to the sign-in screen, no questions asked.',
    selector: '#pf-signout-btn',
    placement: 'left',
    beforeShow: async () => {
      const openedDrawer = ensureDrawerOpen();
      if (openedDrawer) tourOpenedDrawer = true;
      const switchedTab = ensureTabActive('account');
      if (openedDrawer || switchedTab) await wait(TRANSITION_SETTLE_MS);
    },
  },
];

let currentIndex = -1; // -1 = not running
let onChangeCallback = null;

/** Undoes only what the tour itself changed — see tourSelectedUid/
 * tourOpenedDrawer above. Deliberately narrow (never clearSelection(),
 * never force-closes a drawer the guest opened themselves before the tour
 * got to step 11) so ending the tour never discards something the guest
 * did on their own. */
function teardown() {
  if (tourSelectedUid && selectionStore.has(tourSelectedUid)) {
    toggleSelect(tourSelectedUid);
  }
  tourSelectedUid = null;
  if (tourOpenedDrawer) {
    const panel = document.getElementById('pf-panel');
    if (panel?.classList.contains('open')) document.getElementById('pf-avatar-btn')?.click();
  }
  tourOpenedDrawer = false;
}

/** Resolves the element the current step should spotlight — its own
 * selector if that's genuinely on screen, else its fallback (if any), else
 * null (tour-overlay.js renders a centered, cutout-less tooltip in that
 * case rather than pointing at nothing). Runs the step's beforeShow first
 * so either selector gets a fair chance to already be visible. */
async function resolveCurrentTarget() {
  const step = STEPS[currentIndex];
  if (!step) return null;
  if (step.beforeShow) await step.beforeShow();
  let node = document.querySelector(step.selector);
  // scrollIntoView before the visibility check, not after: a target that's
  // merely scrolled out of #pf-panel-body's own overflow (e.g. a later
  // accordion, once the drawer's grown tall enough to scroll) still
  // measures as "in the viewport" via getBoundingClientRect alone —
  // isOnScreen has no idea it's clipped by a scrollable ancestor. Harmless
  // no-op for anything already on screen; 'nearest' so this never yanks
  // the whole drawer/page around for a target that's already visible.
  node?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  if (!isOnScreen(node)) {
    node = step.fallbackSelector ? document.querySelector(step.fallbackSelector) : null;
    node?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
  return isOnScreen(node) ? node : null;
}

function notify() {
  if (typeof onChangeCallback === 'function') onChangeCallback();
}

export const tourProvider = {
  get stepCount() { return STEPS.length; },
  get currentIndex() { return currentIndex; },
  get isActive() { return currentIndex >= 0; },
  get currentStep() { return STEPS[currentIndex] || null; },

  /** Registers the one callback tour-overlay.js uses to know "a step
   * changed, please re-render" — set once at mount, not per-call. */
  onChange(cb) { onChangeCallback = cb; },

  /** Resolves once the requested step's beforeShow (if any) has settled,
   * with the element it should spotlight (or null — see
   * resolveCurrentTarget above). Callers always await this before reading
   * currentIndex/currentStep for rendering. */
  async start() {
    currentIndex = 0;
    const target = await resolveCurrentTarget();
    notify();
    return target;
  },
  async next() {
    if (currentIndex < 0) return this.start();
    if (currentIndex >= STEPS.length - 1) { this.end(); return null; }
    currentIndex += 1;
    const target = await resolveCurrentTarget();
    notify();
    return target;
  },
  async back() {
    if (currentIndex <= 0) return resolveCurrentTarget();
    currentIndex -= 1;
    const target = await resolveCurrentTarget();
    notify();
    return target;
  },
  end() {
    currentIndex = -1;
    teardown();
    notify();
  },
};
