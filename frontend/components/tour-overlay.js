'use strict';

/* ============================================================================
 * tour-overlay.js — GUEST_DEMO_MODE_PLAN.md §5. The FAB that opens the
 * guest tour, and the dim-overlay-with-a-cutout + tooltip card that walk
 * through it. Pure rendering + wiring; every question about *what* the
 * current step is comes from providers/tour-provider.js.
 *
 * Hand-rolled, no external library — matching index.html's own "no build
 * step / template engine" note. The cutout is the classic box-shadow trick
 * (a small transparent box with an enormous spread-radius shadow reads as
 * "the rest of the page, dimmed") rather than an SVG mask, since every
 * target here is a plain rectangle.
 *
 * MERGE NOTE: this file creates and appends its own DOM (the FAB + overlay)
 * at mount time instead of adding markup to any partials/*.html file or a
 * new placeholder in index.html — the only other file this phase touches
 * is index.html's <head>, for the css-tour.css stylesheet link (and even
 * that's additive — see that file for the .locked-in-demo rules Phase 3
 * adds to the same stylesheet). Nothing here assumes anything about
 * app-loader.js's partial list, so it has nothing to conflict with there.
 * ========================================================================== */
import { tourProvider, isOnScreen } from '../providers/tour-provider.js';

let fabEl = null;
let overlayEl = null;
let spotlightEl = null;
let tooltipEl = null;
let stepCountEl = null;
let titleEl = null;
let bodyEl = null;
let backBtn = null;
let nextBtn = null;

let reposition = null; // set once mounted — the fn window resize/scroll re-run while the tour's open
let keydownHandler = null;

/* ── two-stage FAB: tap once to arm (slides a "Start tour" label out next
 * to the icon), tap again to actually start — a single-tap FAB that
 * immediately drops a dark overlay over the whole page turned out to be
 * too easy to hit by accident (scrolling, reaching for something else on
 * a touch screen); this adds one deliberate confirming tap first. Pure
 * UI state, nothing tour-provider.js needs to know about — arming never
 * touches tourProvider at all, only actually starting does. */
let fabArmed = false;
let fabArmTimeout = null;
let fabPopTimeout = null;
const FAB_ARM_TIMEOUT_MS = 4500; // auto-disarm if the second tap never comes
const FAB_POP_MS = 420; // matches --dur-spring's .4s + a hair of buffer — see the pop keyframe in css-tour.css

function armFab() {
  if (fabArmed) return;
  fabArmed = true;
  fabEl.classList.add('armed');
  playFabPop();
  fabEl.setAttribute('aria-label', 'Start tour — tap again to begin');
  fabEl.title = 'Tap again to start the tour';
  document.addEventListener('click', onDocumentClickWhileArmed);
  document.addEventListener('keydown', onKeydownWhileArmed);
  clearTimeout(fabArmTimeout);
  fabArmTimeout = window.setTimeout(disarmFab, FAB_ARM_TIMEOUT_MS);
}

function disarmFab() {
  if (!fabArmed) return;
  fabArmed = false;
  fabEl.classList.remove('armed');
  playFabPop();
  fabEl.setAttribute('aria-label', 'Take the tour');
  fabEl.title = 'Take the tour';
  document.removeEventListener('click', onDocumentClickWhileArmed);
  document.removeEventListener('keydown', onKeydownWhileArmed);
  clearTimeout(fabArmTimeout);
  fabArmTimeout = null;
}

// Same "click outside closes it" convention as the profile drawer/image-
// search popover elsewhere in this app (see app.js's
// onImageSearchPopoverOutsideClick) — bubbles up from wherever the click
// landed, so the FAB's own onFabClick (a plain listener on the button
// itself) always runs first for a click on the FAB; this only ever sees
// clicks that weren't already handled as "the FAB was tapped again".
function onDocumentClickWhileArmed(e) {
  if (fabEl.contains(e.target)) return;
  disarmFab();
}

function onKeydownWhileArmed(e) {
  if (e.key === 'Escape') disarmFab();
}

/* One-shot bounce played on both the arm and the disarm transition (see
 * css-tour.css's @keyframes tour-fab-pop) — layered on top of whatever
 * width/label transition the .armed class toggle itself triggers, so the
 * FAB actually *pops* out and back in rather than just smoothly resizing.
 * Removed again after it plays so it can be re-triggered on the next tap
 * (an animation already applied is a no-op if re-added without first
 * removing it — a class toggle alone wouldn't replay on rapid taps). */
function playFabPop() {
  if (prefersReducedMotion()) return;
  fabEl.classList.remove('tour-fab-pop');
  void fabEl.offsetWidth; // force reflow so re-adding the class below actually restarts the animation
  fabEl.classList.add('tour-fab-pop');
  window.clearTimeout(fabPopTimeout);
  fabPopTimeout = window.setTimeout(() => fabEl.classList.remove('tour-fab-pop'), FAB_POP_MS);
}

function prefersReducedMotion() {
  return !!window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/* How long the tooltip's own fade-out half takes before its content/
 * position are swapped and it fades back in — see transitionToStep()
 * below and css-tour.css's .tour-tooltip--fade. Kept separate from that
 * file's var(--dur-base) (rather than reading it out of computed style)
 * since this number also has to drive a real setTimeout, not just a CSS
 * transition — the two are kept in sync by hand, and both are small/
 * fast enough that a little drift wouldn't be visible anyway. Not used
 * at all under prefers-reduced-motion — see transitionToStep. */
const TOOLTIP_FADE_MS = 150;

/* Bumped on every render (either kind, below) so a tooltip fade-out timer
 * from a step the guest already clicked past knows to no-op instead of
 * clobbering whatever the *next* click already rendered — see
 * transitionToStep()'s own use of this. */
let renderSeq = 0;

function buildFab() {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.id = 'tour-fab';
  btn.className = 'tour-fab';
  btn.setAttribute('aria-label', 'Take the tour');
  btn.title = 'Take the tour';
  // Idle: just the icon (.tour-fab-icon), a small round mark — this app
  // draws every icon as inline SVG (see partial-header.html) rather than
  // an icon font, so this matches that convention instead of introducing
  // a new one. .tour-fab-label sits alongside it, collapsed to nothing
  // until armFab() adds .armed (see css-tour.css) — the first tap slides
  // it out, the second (now-labeled) tap is what actually starts the
  // tour; see onFabClick below.
  btn.innerHTML = `
    <span class="tour-fab-icon" aria-hidden="true">
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <circle cx="12" cy="12" r="10"/>
        <path d="m16.24 7.76-2.12 6.36-6.36 2.12 2.12-6.36z"/>
      </svg>
    </span>
    <span class="tour-fab-label">Start tour</span>`;
  btn.addEventListener('click', onFabClick);
  return btn;
}

function buildOverlay() {
  const overlay = document.createElement('div');
  overlay.id = 'tour-overlay';
  overlay.className = 'tour-overlay';
  overlay.hidden = true;
  overlay.innerHTML = `
    <div class="tour-scrim" id="tour-scrim"></div>
    <div class="tour-spotlight" id="tour-spotlight"></div>
    <div class="tour-tooltip" id="tour-tooltip" role="dialog" aria-modal="false" aria-label="Product tour">
      <div class="tour-tooltip-head">
        <span class="tour-step-count" id="tour-step-count"></span>
        <button type="button" class="tour-close" id="tour-close" aria-label="Skip tour" title="Skip tour">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>
        </button>
      </div>
      <div class="tour-tooltip-title" id="tour-tooltip-title"></div>
      <div class="tour-tooltip-body" id="tour-tooltip-body"></div>
      <div class="tour-tooltip-actions">
        <button type="button" class="tour-btn tour-btn-text" id="tour-back">Back</button>
        <button type="button" class="tour-btn tour-btn-primary" id="tour-next">Next</button>
      </div>
    </div>`;
  return overlay;
}

/* ── positioning ──────────────────────────────────────────────────────────
 * Both the cutout and the tooltip are recomputed from the target's live
 * getBoundingClientRect() on every show — nothing here is cached across
 * steps, since the same #tray/#pf-panel elements move (slide in/up) or get
 * reused between steps. */

function positionSpotlight(target, { moving = false } = {}) {
  // The spotlight's own box-shadow (css-tour.css) is what dims the whole
  // page *and* cuts the hole out of it — see that file's comment. The
  // separate #tour-scrim only ever covers the no-target/centered case
  // (nothing to cut a hole around, but the tooltip still wants a dimmed
  // backdrop), so exactly one of the two is ever visible at once.
  overlayEl.classList.toggle('tour-overlay--no-target', !target);
  if (!target) {
    spotlightEl.style.opacity = '0';
    spotlightEl.classList.remove('is-moving');
    return;
  }
  const r = target.getBoundingClientRect();
  const pad = 6;
  spotlightEl.style.opacity = '1';
  spotlightEl.style.top = `${Math.max(r.top - pad, 0)}px`;
  spotlightEl.style.left = `${Math.max(r.left - pad, 0)}px`;
  spotlightEl.style.width = `${r.width + pad * 2}px`;
  spotlightEl.style.height = `${r.height + pad * 2}px`;
  // `moving` is only true when transitioning from one real step to
  // another (see transitionToStep below) — that's the one case where the
  // top/left/width/height change above should actually read as travel.
  // css-tour.css's --tour-travel transition plays either way (it's what
  // makes the spotlight glide instead of snap), this class just layers on
  // the brief "in transit" ring for that specific case; the listener
  // removing it again lives in initTourFab().
  if (moving) spotlightEl.classList.add('is-moving');
}

function positionTooltip(target, placement) {
  const margin = 14;
  const vw = window.innerWidth || document.documentElement.clientWidth;
  const vh = window.innerHeight || document.documentElement.clientHeight;
  // Measured at whatever position it's already sitting at (the previous
  // step's, or nothing yet on the very first call) — deliberately NOT
  // reset to a temporary 0,0 first. offsetWidth/offsetHeight below force
  // a synchronous layout flush regardless of what top/left currently
  // are, so a temporary reset isn't needed for the measurement to be
  // accurate. This only matters for showStepImmediate's callers now
  // (transitionToStep repositions while already invisible via
  // .tour-tooltip--fade, so it wouldn't visibly flick either way) but
  // there's no reason to reintroduce the flick for the immediate path.
  tooltipEl.style.visibility = 'hidden';
  const tw = tooltipEl.offsetWidth;
  const th = tooltipEl.offsetHeight;

  let top, left;
  if (!target) {
    // No live element to point at — center it, and skip the arrow/cutout
    // pairing entirely (see css-tour.css's [data-placement="center"]).
    top = (vh - th) / 2;
    left = (vw - tw) / 2;
    tooltipEl.dataset.placement = 'center';
  } else {
    const r = target.getBoundingClientRect();
    let place = placement || 'bottom';
    // Flip if the preferred side genuinely doesn't fit, rather than
    // clipping off-screen — same idea as a native <select>'s dropdown
    // flipping to open upward near the bottom of the viewport.
    if (place === 'bottom' && r.bottom + margin + th > vh) place = 'top';
    else if (place === 'top' && r.top - margin - th < 0) place = 'bottom';
    else if (place === 'right' && r.right + margin + tw > vw) place = 'left';
    else if (place === 'left' && r.left - margin - tw < 0) place = 'right';

    switch (place) {
      case 'top':    top = r.top - margin - th; left = r.left + r.width / 2 - tw / 2; break;
      case 'left':   top = r.top + r.height / 2 - th / 2; left = r.left - margin - tw; break;
      case 'right':  top = r.top + r.height / 2 - th / 2; left = r.right + margin; break;
      case 'bottom':
      default:       top = r.bottom + margin; left = r.left + r.width / 2 - tw / 2; break;
    }
    tooltipEl.dataset.placement = place;
  }

  top = Math.min(Math.max(top, margin), vh - th - margin);
  left = Math.min(Math.max(left, margin), vw - tw - margin);
  tooltipEl.style.top = `${top}px`;
  tooltipEl.style.left = `${left}px`;
  tooltipEl.style.visibility = 'visible';
}

function setTooltipContent(step) {
  stepCountEl.textContent = `Step ${tourProvider.currentIndex + 1} of ${tourProvider.stepCount}`;
  titleEl.textContent = step.title;
  bodyEl.textContent = step.body;
  backBtn.disabled = tourProvider.currentIndex === 0;
  nextBtn.textContent = tourProvider.currentIndex === tourProvider.stepCount - 1 ? 'Done' : 'Next';
}

/** First paint of a (re)opened tour, and the one plain re-measure
 * (currentReposition, on scroll/resize) that isn't a step change at all —
 * both want the spotlight/tooltip to land on-target straight away, no
 * fade or glide. .tour-spotlight--snap kills the spotlight's own
 * transition for one frame so it can't tween in from wherever a previous
 * tour session left it sitting; forcing a reflow before removing the
 * class is what makes that a real "jump straight there, then resume
 * transitioning normally" instead of the browser batching both style
 * changes into one animated frame. */
function showStepImmediate(target) {
  renderSeq += 1; // invalidate any transitionToStep() fade-timer still in flight
  const step = tourProvider.currentStep;
  if (!step) return;
  setTooltipContent(step);
  spotlightEl.classList.add('tour-spotlight--snap');
  positionSpotlight(target);
  void spotlightEl.offsetHeight; // force reflow — see comment above
  spotlightEl.classList.remove('tour-spotlight--snap');
  positionTooltip(target, step.placement);
  tooltipEl.classList.remove('tour-tooltip--fade');
}

/** An actual Back/Next/keyboard-arrow step change — this is the "dynamic,
 * moving from one part to the next" case. The spotlight is told to glide
 * (positionSpotlight's `moving: true`) immediately, in parallel with the
 * tooltip's own quick fade-out/reposition/fade-in (css-tour.css's
 * .tour-tooltip--fade) — see that file's comment on why the tooltip
 * can't just tween its position the same way the spotlight does.
 *
 * Skips the fade choreography entirely under prefers-reduced-motion and
 * updates in place instead: css-tour.css already forces
 * `transition: none` on .tour-tooltip for that case, but this function
 * doesn't know that on its own — without this check the 150ms setTimeout
 * below would still run unconditionally, holding the *previous* step's
 * text on screen for 150ms with nothing visibly happening (no fade to
 * explain the pause) before it jumps to the new content. Checking here
 * is what actually closes that gap, not the CSS alone. */
function transitionToStep(target) {
  const step = tourProvider.currentStep;
  if (!step) return;
  const seq = (renderSeq += 1);
  positionSpotlight(target, { moving: true });
  if (prefersReducedMotion()) {
    setTooltipContent(step);
    positionTooltip(target, step.placement);
    return;
  }
  tooltipEl.classList.add('tour-tooltip--fade');
  window.setTimeout(() => {
    // A later click (or the tour ending) already superseded this one —
    // applying a stale step's content/position now would flash the wrong
    // thing on screen right before the newer render finishes its own fade.
    if (seq !== renderSeq) return;
    setTooltipContent(step);
    positionTooltip(target, step.placement);
    tooltipEl.classList.remove('tour-tooltip--fade');
  }, TOOLTIP_FADE_MS);
}

function currentReposition() {
  // Re-resolves the same step's target (no beforeShow re-run, no index
  // change) purely to re-measure on scroll/resize — cheap and idempotent.
  // Uses the exact same isOnScreen() check the initial render used, not a
  // looser "does it exist" check — #tray and #pf-panel both stay in the
  // DOM (just transformed off-screen) when hidden, so a plain existence
  // check would wrongly snap the spotlight back onto one of those instead
  // of keeping whatever fallback was actually on screen.
  const step = tourProvider.currentStep;
  if (!step) return;
  let node = document.querySelector(step.selector);
  if (!isOnScreen(node)) {
    node = step.fallbackSelector ? document.querySelector(step.fallbackSelector) : null;
  }
  showStepImmediate(isOnScreen(node) ? node : null);
}

let repositionScheduled = false;
/** rAF-throttled wrapper around currentReposition() — scroll listens with
 * capture:true (see openOverlay) so it also fires for scrolling inside
 * #pf-panel-body, which can be frequent; no need to recompute more than
 * once per frame. */
function scheduleReposition() {
  if (repositionScheduled) return;
  repositionScheduled = true;
  requestAnimationFrame(() => { repositionScheduled = false; currentReposition(); });
}

async function goTo(action) {
  nextBtn.disabled = true;
  backBtn.disabled = true;
  try {
    const target = await action();
    if (!tourProvider.isActive) { closeOverlay(); return; }
    transitionToStep(target);
  } finally {
    nextBtn.disabled = false;
    backBtn.disabled = tourProvider.currentIndex === 0;
  }
}

function openOverlay() {
  overlayEl.hidden = false;
  window.addEventListener('resize', reposition);
  window.addEventListener('scroll', reposition, true); // capture: catches scroll inside #pf-panel-body too, not just window-level scroll
  keydownHandler = (e) => {
    if (e.key === 'Escape') { endTour(); return; }
    if (e.key === 'ArrowRight') { goTo(() => tourProvider.next()); return; }
    if (e.key === 'ArrowLeft') { goTo(() => tourProvider.back()); return; }
  };
  document.addEventListener('keydown', keydownHandler);
  fabEl.classList.add('seen'); // stop the idle jiggle for good once the tour's actually been opened once
}

function closeOverlay() {
  overlayEl.hidden = true;
  window.removeEventListener('resize', reposition);
  window.removeEventListener('scroll', reposition, true);
  if (keydownHandler) { document.removeEventListener('keydown', keydownHandler); keydownHandler = null; }
}

function endTour() {
  tourProvider.end();
  closeOverlay();
}

async function onFabClick() {
  if (!fabArmed) { armFab(); return; } // first tap: just reveal the label, don't start anything yet
  disarmFab(); // second tap on the now-labeled button: confirmed, actually start
  overlayEl.hidden = false; // show immediately so the first step's async beforeShow doesn't read as an unresponsive click
  const target = await tourProvider.start();
  if (!tourProvider.isActive) { closeOverlay(); return; } // start() itself hit end() (e.g. zero steps resolvable — shouldn't happen, defensive only)
  showStepImmediate(target); // fresh open — no stale position to glide/fade from, see that function's own comment
  openOverlay();
}

/** Mounts the FAB (and lazily, the overlay markup) into the page.
 * GUEST_DEMO_MODE_PLAN.md §5.1: call this only when
 * tenancyManager.isGuest — see app.js's boot sequence. Safe to call at
 * most once per page load; app.js only ever calls it that way. */
export function initTourFab() {
  if (fabEl) return; // already mounted — defensive, app.js only calls this once
  fabEl = buildFab();
  overlayEl = buildOverlay();
  document.body.appendChild(fabEl);
  document.body.appendChild(overlayEl);

  spotlightEl = overlayEl.querySelector('#tour-spotlight');
  tooltipEl = overlayEl.querySelector('#tour-tooltip');
  stepCountEl = overlayEl.querySelector('#tour-step-count');
  titleEl = overlayEl.querySelector('#tour-tooltip-title');
  bodyEl = overlayEl.querySelector('#tour-tooltip-body');
  backBtn = overlayEl.querySelector('#tour-back');
  nextBtn = overlayEl.querySelector('#tour-next');

  reposition = () => scheduleReposition();

  backBtn.addEventListener('click', () => goTo(() => tourProvider.back()));
  nextBtn.addEventListener('click', () => goTo(() => tourProvider.next()));
  // Removes the "in transit" ring (positionSpotlight's `moving: true`)
  // once the glide it was announcing actually finishes, rather than on a
  // guessed fixed delay — 'left' is an arbitrary pick among the four
  // properties css-tour.css transitions together on .tour-spotlight,
  // they all share one duration so any one of them firing means all of
  // them just did.
  spotlightEl.addEventListener('transitionend', (e) => {
    if (e.propertyName === 'left') spotlightEl.classList.remove('is-moving');
  });
  overlayEl.querySelector('#tour-close').addEventListener('click', endTour);
  // The dim area itself is inert on purpose (see css-tour.css's
  // .tour-scrim pointer-events: none) — a guest can still click through
  // to the real app mid-tour (e.g. actually try the search box a step
  // just pointed at) without that closing the tour, matching the "let
  // guests interact with everything real" spirit of the rest of this
  // plan. Only the explicit ✕/Escape/finishing the last step ends it.
}
