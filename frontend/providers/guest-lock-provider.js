'use strict';

/* ============================================================================
 * guest-lock-provider.js — Phase 3 of GUEST_DEMO_MODE_PLAN.md (§4.4): the
 * frontend grey-out treatment for every control on the real write surface,
 * applied once a guest session is confirmed at boot (app.js).
 *
 * This is UX only, never the security boundary — backend/dependencies.py's
 * require_non_guest / require_non_guest_optional (plan §3.3) are what
 * actually block a guest's write. Every id below is locked purely so a
 * guest never has to find that out by clicking something and getting a
 * raw 403 toast back. A control losing this treatment (a typo'd id, a
 * future redesign that renames one) degrades to "looks normal, still
 * 403s server-side" — annoying, never unsafe.
 *
 * Selection/tray trade-off (§4.4, already decided): selection itself —
 * checkboxes on grid items, the tray sliding up with a live count, typing
 * into the tag-name field — is left completely alone here. Only the
 * handful of controls that actually hit the network are locked, which is
 * also why bulk-move-btn / bulk-delete-btn / lb-move-doc-btn /
 * dv-move-photo-btn are in the list below even though they're already
 * unreachable for a guest today (all four are gated on
 * driveManager.isConnected, which a guest can never make true — see
 * selection-provider.js's updateTray / lightbox.js's lbShow / doc-viewer.js's
 * dvShow). That's a second, independent reason they're inert, not a
 * substitute for this one — the two shouldn't quietly end up depending on
 * each other.
 *
 * The one write control this file does NOT cover: tag-panel.js's
 * per-label delete glyph (.tc-del). That one's rebuilt from scratch on
 * every renderTagPanel() call, so a one-time sweep over today's DOM can
 * never catch a copy of it rendered five minutes from now — that file
 * checks tenancyManager.isGuest itself, right where the element is
 * created, instead. See its own comment for why (and for how this was
 * the "per-label delete affordance… I haven't traced its UI trigger yet"
 * gap this section's previous draft flagged).
 * ========================================================================== */
import { el } from '../lib/ui-helpers.js';

const _LOCK_TITLE = 'Not available in the demo';

/** Every static write control this app currently ships, keyed by id.
 * `badge: true` gets the small "Demo" corner pill; `badge: false` gets
 * only the opacity/cursor/title treatment — a purely visual call (every
 * id here is equally locked underneath either way), made per-control to
 * avoid a pill reading as clutter or overlapping a neighbour in an
 * already-dense row (the Drive two-step picker, the metadata-pill bar a
 * lightbox/doc-viewer Move button sits in) or showing up on something
 * that's already invisible (the two per-item Move buttons, both
 * display:none for a guest regardless — see this file's header comment). */
const _WRITE_CONTROLS = [
  { id: 'pf-drive-btn', badge: true },
  { id: 'pf-upload-btn', badge: true },
  { id: 'apply-tag-btn', badge: true },
  { id: 'pf-drivefiles-choose-btn', badge: false },
  { id: 'pf-drivefiles-start-btn', badge: false },
  { id: 'pf-index-folder-btn', badge: false },
  { id: 'pf-local-files', badge: false },
  { id: 'pf-upload-zone', badge: false }, // the dropzone wrapper around pf-local-files — see lockControl's own comment on why this one's included too
  { id: 'bulk-move-btn', badge: false },
  { id: 'bulk-delete-btn', badge: false },
  { id: 'bulk-rotate-left-btn', badge: false },
  { id: 'bulk-rotate-right-btn', badge: false },
  { id: 'lb-move-doc-btn', badge: false },
  { id: 'dv-move-photo-btn', badge: false },
];

function lockControl(node, { badge = true } = {}) {
  if (!node) return;
  node.classList.add('locked-in-demo');
  if (!badge) node.classList.add('locked-in-demo--no-badge');
  node.title = _LOCK_TITLE;
  // The real `disabled` attribute where the element actually has one —
  // that alone makes a <button>/<input> inert (no click, no keyboard
  // activation) with no extra JS; the CSS class just adds the demo-
  // specific *look* on top. `pf-upload-zone` itself is a plain <div> (no
  // `disabled` to set), included here anyway: it's the dropzone that
  // visually wraps the real, already-disabled pf-local-files input (see
  // css-profile.css's `.pf-upload-zone input` — an invisible,
  // inset:0 file input is what actually catches the click), and without
  // its own `.locked-in-demo` the zone's `:hover` rule would still light
  // up on mouse-over even though clicking it does nothing — this class's
  // `pointer-events: none` suppresses that hover, not just the click.
  if ('disabled' in node) node.disabled = true;
}

/** `<a>` has no `disabled` attribute to reach for, and CSS's
 * `pointer-events: none` only ever blocks *pointer* input — a focused
 * link still follows its `href` on a keyboard Enter regardless. Removing
 * `href` is what actually makes it inert either way, and is also the
 * more honest signal: with no destination, it's no longer exposed to
 * assistive tech as a link at all, rather than one that silently does
 * nothing. */
function lockLink(node) {
  if (!node) return;
  lockControl(node, { badge: false });
  node.removeAttribute('href');
  node.setAttribute('aria-disabled', 'true');
  node.tabIndex = -1;
}

/** Called once at boot (app.js) when tenancyManager.isGuest is true. Pure
 * DOM sweep — every id above is already live in the DOM by the time this
 * runs (app-loader.js splices every partial in before app.js is even
 * imported, and this only ever runs after initProfile() resolves — see
 * app.js's own comment on that ordering), so there's nothing async here. */
export function lockWriteControlsForGuest() {
  _WRITE_CONTROLS.forEach(({ id, badge }) => lockControl(el(id), { badge }));
  lockLink(el('pf-storage-link'));

  // pf-import-hint / pf-index-folder-hint (partial-header.html) normally
  // read "Connect Google Drive above first" — accurate for a real
  // signed-in tenant who just hasn't connected Drive yet, but a dead-end
  // loop for a guest: pf-drive-btn is locked too, so "connect it" isn't
  // actually something they can do next. Swapped for the same factual,
  // no-CTA copy every other locked control uses, rather than leaving a
  // hint that implicitly points a guest at another locked button.
  // profile.js's renderDriveSection() only ever toggles these two
  // elements' `.visible` class, never their text, so overwriting it once
  // here is safe — nothing later resets it back.
  const importHint = el('pf-import-hint');
  if (importHint) importHint.textContent = _LOCK_TITLE;
  const indexFolderHint = el('pf-index-folder-hint');
  if (indexFolderHint) indexFolderHint.textContent = _LOCK_TITLE;
}
