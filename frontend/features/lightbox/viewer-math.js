'use strict';

/* ============================================================================
 * viewer-math.js — the lightbox's zoom / pan / edge-arrow arithmetic, with no
 * DOM in it so it can be unit-tested under plain Node (see
 * tests/viewer-math.test.mjs). lightbox.js does all the measuring and event
 * wiring and just feeds numbers in here.
 *
 * Coordinate model: the image is laid out centred in the stage and drawn with
 *     transform: translate(x px, y px) scale(zoom) rotate(rot deg)
 * (transform-origin: centre), so (x, y) is the screen-space offset of the
 * image's centre from the stage's centre — panning is in screen space, and
 * rotating or zooming never changes what a pan of N pixels means.
 *
 *   state  = { zoom, x, y, rot }       rot in degrees, a multiple of 90
 *   stage  = { w, h }                  the visible window, px
 *   image  = { w, h }                  the image at zoom 1, unrotated, px
 *   px, py = pointer position relative to the stage's top-left corner, px
 * ========================================================================== */

export const MIN_ZOOM = 1;
export const MAX_ZOOM = 8;
export const WHEEL_STEP = 1.25;
export const DOUBLE_CLICK_ZOOM = 2.5;
export const ARROW_FLASH_MS = 1500;
export const EDGE_FRACTION = 0.15;
export const EDGE_MIN_PX = 80;
export const EDGE_MAX_PX = 160;
export const DRAG_THRESHOLD_PX = 3;

export const initialView = () => ({ zoom: 1, x: 0, y: 0, rot: 0 });

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const isQuarterTurn = (rot) => Math.abs(((rot % 180) + 180) % 180) === 90;

/** Size of the zoomed, rotated image's bounding box on screen. */
export function scaledSize(state, image) {
  const quarter = isQuarterTurn(state.rot);
  return { w: (quarter ? image.h : image.w) * state.zoom,
           h: (quarter ? image.w : image.h) * state.zoom };
}

/** Keep the scaled image's edges from crossing the stage's edges; on an
 * axis where the image is no bigger than the stage, centre it instead. */
export function clampPan(state, stage, image) {
  const box = scaledSize(state, image);
  const maxX = Math.max(0, (box.w - stage.w) / 2);
  const maxY = Math.max(0, (box.h - stage.h) / 2);
  return { ...state, x: clamp(state.x, -maxX, maxX) || 0, y: clamp(state.y, -maxY, maxY) || 0 };
}

/** Multiply the zoom by `factor` (result held to 1x–8x) so the image point
 * under (px, py) stays under it. Pass `image` to also clamp the pan. */
export function zoomAt(state, factor, px, py, stage, image = null) {
  const zoom = clamp(state.zoom * factor, MIN_ZOOM, MAX_ZOOM);
  const real = zoom / state.zoom;
  const cx = px - stage.w / 2;
  const cy = py - stage.h / 2;
  const next = { ...state, zoom, x: cx - real * (cx - state.x), y: cy - real * (cy - state.y) };
  if (zoom === MIN_ZOOM) { next.x = 0; next.y = 0; }
  if (!image) return next;
  if (factor <= 1) return clampPan(next, stage, image); // zooming out settles back to centre
  // Zooming in must keep the pointed spot under the pointer, even while the
  // picture is still narrower (or shorter) than the window.
  const box = scaledSize(next, image);
  return { ...next, x: clamp(next.x, -box.w / 2, box.w / 2) || 0, y: clamp(next.y, -box.h / 2, box.h / 2) || 0 };
}

/** Same as zoomAt but to an absolute zoom level. */
export function zoomTo(state, level, px, py, stage, image = null) {
  return zoomAt(state, level / state.zoom, px, py, stage, image);
}

/** Move the image by (dx, dy) screen pixels, clamped. */
export function panBy(state, dx, dy, stage, image) {
  const box = scaledSize(state, image);
  // A drag keeps edges tidy, but never snaps an off-centre picture back.
  const maxX = Math.max((box.w - stage.w) / 2, Math.abs(state.x));
  const maxY = Math.max((box.h - stage.h) / 2, Math.abs(state.y));
  return { ...state, x: clamp(state.x + dx, -maxX, maxX) || 0, y: clamp(state.y + dy, -maxY, maxY) || 0 };
}

/** Double-click / double-tap: zoomed in -> back to fit; at fit -> 2.5x there. */
export function toggleZoomAt(state, px, py, stage, image) {
  return state.zoom > MIN_ZOOM
    ? { ...state, zoom: MIN_ZOOM, x: 0, y: 0 }
    : zoomTo(state, DOUBLE_CLICK_ZOOM, px, py, stage, image);
}

/** Wheel -> zoom factor. A mouse wheel notch is one 1.25x step and smaller
 * touchpad scrolls zoom proportionally less; a trackpad
 * pinch (which browsers report as a wheel event with ctrlKey) sends many
 * tiny deltas, so it is scaled continuously instead of stepped. */
export function wheelFactor(deltaY, ctrlKey = false, deltaMode = 0) {
  if (!deltaY) return 1;
  if (ctrlKey) return Math.exp(-clamp(deltaY, -50, 50) * 0.01);
  const px = deltaMode === 1 ? deltaY * 33 : deltaY; // some browsers report lines
  return WHEEL_STEP ** (-clamp(px, -100, 100) / 100);
}

/** Which edge zone, if any, a pointer at `x` (relative to the viewer's left
 * edge) is in. The zone is 15% of the viewer width held to 80–160 px;
 * the boundary itself counts as inside. */
export function edgeZone(x, width) {
  const zone = clamp(width * EDGE_FRACTION, EDGE_MIN_PX, EDGE_MAX_PX);
  const inLeft = x <= zone;
  const inRight = x >= width - zone;
  if (inLeft && inRight) return x < width / 2 ? 'left' : 'right'; // very narrow viewer
  return inLeft ? 'left' : inRight ? 'right' : null;
}

/** Which arrows should be showing right now. Never Previous on the first
 * photo or Next on the last; none at all mid-drag; both for ARROW_FLASH_MS
 * after an arrow key; otherwise only the one whose edge the mouse is in. */
export function visibleArrows({ zone = null, keyPressedAt = null, now = 0, index = 0, count = 0, dragging = false }) {
  if (dragging) return { prev: false, next: false };
  const flash = keyPressedAt != null && now - keyPressedAt < ARROW_FLASH_MS;
  return {
    prev: index > 0 && (flash || zone === 'left'),
    next: index < count - 1 && (flash || zone === 'right'),
  };
}
