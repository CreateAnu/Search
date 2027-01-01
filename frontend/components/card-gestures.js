'use strict';

/* ============================================================================
 * card-gestures.js — what a click, a press-and-hold and a key press do on a
 * photo / document card in the results grid.
 *
 *   click            opens the item (lightbox / document viewer)
 *   press and hold   selects the card (the edit pencil then appears)
 *   click, once something is selected
 *                    toggles that card, so more can be added or removed
 *   click on the tick circle
 *                    always toggles, for mouse users who don't want to hold
 *   Enter            opens, Space toggles selection
 *
 * A hold that moves more than a few pixels is a scroll, not a hold.
 * ========================================================================== */
import { selectionStore, toggleSelect } from '../providers/selection-provider.js';

export const HOLD_MS = 450;
const MOVE_TOLERANCE_PX = 10;

export function wireCardGestures(card, { uid, open }) {
  let timer = null;
  let startX = 0, startY = 0;
  let held = false;
  let dragged = false;     // the pointer travelled: a scroll or a drag, not a click
  let touching = false;

  const cancel = () => { if (timer) { clearTimeout(timer); timer = null; } };

  card.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (e.target.closest('.card-quicklook, .card-check')) return;
    touching = e.pointerType === 'touch';
    held = false;
    dragged = false;
    startX = e.clientX; startY = e.clientY;
    cancel();
    timer = setTimeout(() => {
      timer = null;
      held = true;
      if (!selectionStore.has(uid)) toggleSelect(uid);
      try { navigator.vibrate?.(15); } catch { /* not supported */ }
    }, HOLD_MS);
  });
  card.addEventListener('pointermove', (e) => {
    if (e.buttons && Math.hypot(e.clientX - startX, e.clientY - startY) > MOVE_TOLERANCE_PX) {
      dragged = true;
      cancel();
    }
  });
  for (const type of ['pointerup', 'pointercancel', 'pointerleave']) card.addEventListener(type, cancel);

  // A long press on a touch screen would otherwise pop the browser's own
  // image / link menu over the selection.
  card.addEventListener('contextmenu', (e) => { if (touching || held) e.preventDefault(); });

  card.addEventListener('click', (e) => {
    if (held) { held = false; return; }          // the release that ended a hold
    if (dragged) { dragged = false; return; }    // pressed here but released after moving away
    if (e.target.closest('.card-quicklook')) return;
    if (e.target.closest('.card-check') || selectionStore.size > 0) { toggleSelect(uid); return; }
    open();
  });

  // Registered before makeFocusable's own Enter/Space handler, so Space can
  // be claimed here: Enter keeps meaning "open", Space means "select".
  card.addEventListener('keydown', (e) => {
    if (e.key === ' ' && e.target === card) {
      e.preventDefault();
      e.stopImmediatePropagation();
      toggleSelect(uid);
    }
  });
}
