'use strict';

/* ============================================================================
 * info-accordion.js — the collapsible "Info" strip under a photo (lightbox)
 * or a document (document viewer). Closed by default: only the strip shows.
 * Opening it reveals the file name, album, year, description and the action
 * buttons that used to sit under the picture all the time.
 *
 * Markup, with `prefix` "lb" or "dv" (see partials/partial-lightbox.html and
 * partial-doc-viewer.html):  #<prefix>-info-toggle (the button) and
 * #<prefix>-info-body (the content). Whether it is open is remembered while
 * the page is, and shared by both viewers, so flipping through photos keeps
 * the same state.
 * ========================================================================== */
import { el } from './ui-helpers.js';

let open = false;

function paint(prefix) {
  const toggle = el(`${prefix}-info-toggle`);
  const body = el(`${prefix}-info-body`);
  if (!toggle || !body) return;
  toggle.setAttribute('aria-expanded', String(open));
  toggle.closest('.lb-info')?.classList.toggle('open', open);
  body.hidden = !open;
}

/** Hooks up the toggle once and paints the remembered state. Safe to call
 * every time a viewer opens or moves to another item. */
export function wireInfoAccordion(prefix) {
  const toggle = el(`${prefix}-info-toggle`);
  if (!toggle) return;
  if (!toggle.dataset.wired) {
    toggle.dataset.wired = '1';
    toggle.addEventListener('click', (e) => {
      e.stopPropagation();
      open = !open;
      paint(prefix);
    });
  }
  paint(prefix);
}

export function isInfoOpen() { return open; }
