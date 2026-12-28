// Run:  node --test tests/viewer-math.test.mjs      (from the frontend folder)
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  initialView, zoomAt, zoomTo, clampPan, panBy, toggleZoomAt, wheelFactor, edgeZone, visibleArrows,
  MIN_ZOOM, MAX_ZOOM, ARROW_FLASH_MS,
} from '../features/lightbox/viewer-math.js';

const stage = { w: 1000, h: 600 };
const image = { w: 1000, h: 600 };
const near = (a, b, eps = 1e-9) => assert.ok(Math.abs(a - b) < eps, `${a} !~ ${b}`);

// where an image-local point (relative to image centre) lands in stage coords
const screenOf = (s, qx, qy) => [stage.w / 2 + s.x + s.zoom * qx, stage.h / 2 + s.y + s.zoom * qy];

test('zoom is held between 1x and 8x', () => {
  let s = initialView();
  for (let i = 0; i < 40; i++) s = zoomAt(s, 1.25, 500, 300, stage, image);
  assert.equal(s.zoom, MAX_ZOOM);
  for (let i = 0; i < 60; i++) s = zoomAt(s, 1 / 1.25, 500, 300, stage, image);
  assert.equal(s.zoom, MIN_ZOOM);
  assert.deepEqual([s.x, s.y], [0, 0]);
  assert.equal(zoomAt(initialView(), 0.5, 100, 100, stage).zoom, 1);
});

test('the image point under the cursor stays put while zooming (unclamped)', () => {
  const px = 700, py = 200;
  let s = { zoom: 2, x: 120, y: -40, rot: 0 };
  // image-local point currently under the cursor
  const q = [(px - stage.w / 2 - s.x) / s.zoom, (py - stage.h / 2 - s.y) / s.zoom];
  const z = zoomAt(s, 1.25, px, py, stage);           // no image => no clamping
  const [sx, sy] = screenOf(z, q[0], q[1]);
  near(sx, px); near(sy, py);
  near(z.zoom, 2.5);
});

test('zooming from fit at the pointer keeps that point fixed when clamping allows it', () => {
  const px = 800, py = 450;
  const q = [(px - 500) / 1, (py - 300) / 1];
  const z = zoomAt(initialView(), 3, px, py, stage, image);
  // at 3x the image is 3000x1800 so pan range is ±1000/±600 — no clamping at this point
  const [sx, sy] = screenOf(z, q[0], q[1]);
  near(sx, px); near(sy, py);
});

test('clampPan: edges cannot pass the stage edges, centred when smaller', () => {
  const s = clampPan({ zoom: 2, x: 99999, y: -99999, rot: 0 }, stage, image);
  assert.equal(s.x, 500); assert.equal(s.y, -300);     // (2000-1000)/2, (1200-600)/2
  const t = clampPan({ zoom: 1, x: 80, y: -70, rot: 0 }, stage, image);
  assert.deepEqual([t.x, t.y], [0, 0]);
  // image smaller than stage on one axis only
  const wide = clampPan({ zoom: 2, x: 400, y: 400, rot: 0 }, { w: 1000, h: 1400 }, { w: 1000, h: 600 });
  assert.equal(wide.x, 500 > 400 ? 400 : 500); assert.equal(wide.y, 0);
});

test('clampPan: a quarter turn swaps which dimension limits each axis', () => {
  const portrait = { w: 600, h: 1000 };
  const up = clampPan({ zoom: 1.5, x: 9999, y: 9999, rot: 0 }, stage, portrait);
  assert.deepEqual([up.x, up.y], [0, 450]);            // 900 wide <= 1000 -> centred; 1500 tall -> (1500-600)/2
  for (const rot of [90, 270, -90]) {
    const t = clampPan({ zoom: 1.5, x: 9999, y: 9999, rot }, stage, portrait);
    assert.deepEqual([t.x, t.y], [250, 150], `rot ${rot}`);   // box is 1500 x 900
  }
  const half = clampPan({ zoom: 1.5, x: 9999, y: 9999, rot: 180 }, stage, portrait);
  assert.deepEqual([half.x, half.y], [0, 450]);
});

test('panBy clamps and toggleZoomAt flips between fit and 2.5x at the pointer', () => {
  const z = zoomTo(initialView(), 2, 500, 300, stage, image);
  const p = panBy(z, 10000, 0, stage, image);
  assert.equal(p.x, 500);
  const d = toggleZoomAt(initialView(), 900, 300, stage, image);
  near(d.zoom, 2.5);
  assert.ok(d.x < 0, 'zooming at the right side pans the image left');
  const back = toggleZoomAt(d, 900, 300, stage, image);
  assert.deepEqual(back, initialView());
});

test('wheelFactor: one notch = 1.25x either way; ctrl (trackpad pinch) is continuous', () => {
  assert.equal(wheelFactor(-100), 1.25);
  assert.equal(wheelFactor(100), 1 / 1.25);
  assert.equal(wheelFactor(0), 1);
  const small = wheelFactor(-2, true);
  assert.ok(small > 1 && small < 1.05);
});

test('edgeZone: 15% of the width, clamped to 80–160 px, boundary inclusive', () => {
  const W = 1000;                                       // 15% = 150
  assert.equal(edgeZone(0, W), 'left');
  assert.equal(edgeZone(150, W), 'left');               // exactly 15%
  assert.equal(edgeZone(160, W), null);                 // 16%
  assert.equal(edgeZone(500, W), null);
  assert.equal(edgeZone(840, W), null);
  assert.equal(edgeZone(850, W), 'right');
  assert.equal(edgeZone(W, W), 'right');                // right edge
  // wide viewer: 15% of 2000 = 300 -> held to 160
  assert.equal(edgeZone(160, 2000), 'left'); assert.equal(edgeZone(161, 2000), null);
  assert.equal(edgeZone(1840, 2000), 'right'); assert.equal(edgeZone(1839, 2000), null);
  // narrow viewer: 15% of 300 = 45 -> raised to 80
  assert.equal(edgeZone(80, 300), 'left'); assert.equal(edgeZone(81, 300), null);
  // tiny viewer where the zones would overlap: nearest side wins
  assert.equal(edgeZone(30, 120), 'left'); assert.equal(edgeZone(90, 120), 'right');
});

test('visibleArrows: hidden at the first/last photo, hidden while dragging, edge or key driven', () => {
  const base = { zone: null, keyPressedAt: null, now: 0, index: 2, count: 5, dragging: false };
  assert.deepEqual(visibleArrows(base), { prev: false, next: false });             // centre
  assert.deepEqual(visibleArrows({ ...base, zone: 'left' }), { prev: true, next: false });
  assert.deepEqual(visibleArrows({ ...base, zone: 'right' }), { prev: false, next: true });
  // first photo: Previous never shows
  assert.deepEqual(visibleArrows({ ...base, index: 0, zone: 'left' }), { prev: false, next: false });
  assert.deepEqual(visibleArrows({ ...base, index: 0, zone: 'right' }), { prev: false, next: true });
  // last photo: Next never shows
  assert.deepEqual(visibleArrows({ ...base, index: 4, zone: 'right' }), { prev: false, next: false });
  assert.deepEqual(visibleArrows({ ...base, index: 4, zone: 'left' }), { prev: true, next: false });
  // single photo
  assert.deepEqual(visibleArrows({ ...base, index: 0, count: 1, zone: 'left', keyPressedAt: 0 }), { prev: false, next: false });
  // dragging hides everything, even with the mouse in a zone or a fresh key press
  assert.deepEqual(visibleArrows({ ...base, zone: 'left', dragging: true, keyPressedAt: 0 }), { prev: false, next: false });
});

test('visibleArrows: after an arrow key both show for 1.5 s, then hide', () => {
  const base = { zone: null, keyPressedAt: 1000, index: 2, count: 5, dragging: false };
  assert.deepEqual(visibleArrows({ ...base, now: 1000 }), { prev: true, next: true });
  assert.deepEqual(visibleArrows({ ...base, now: 1000 + ARROW_FLASH_MS - 1 }), { prev: true, next: true });
  assert.deepEqual(visibleArrows({ ...base, now: 1000 + ARROW_FLASH_MS }), { prev: false, next: false });
  // flash still respects the ends
  assert.deepEqual(visibleArrows({ ...base, now: 1100, index: 0 }), { prev: false, next: true });
  assert.deepEqual(visibleArrows({ ...base, now: 1100, index: 4 }), { prev: true, next: false });
});

test('zoomAt: pointed spot stays put on a photo narrower than the window', () => {
  const wide = { w: 1400, h: 750 }, portrait = { w: 500, h: 750 };
  let s = initialView();
  for (let i = 0; i < 5; i++) s = zoomAt(s, 1.25, 600, 200, wide, portrait);
  near((600 - 700 - s.x) / s.zoom, -100, 1e-6);
  near((200 - 375 - s.y) / s.zoom, -175, 1e-6);
});

test('wheelFactor: a small touchpad scroll zooms only a little', () => {
  assert.ok(wheelFactor(-4) < 1.01);
});
