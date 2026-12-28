'use strict';

/* zoom-pan.js — wheel / drag / pinch / double-click zoom for one element
 * inside a clipping stage. All arithmetic is in ../lightbox/viewer-math.js;
 * this only measures, listens and applies. Used by the document viewer. */
import {
  initialView, clampPan, zoomAt, panBy, toggleZoomAt, wheelFactor,
  MIN_ZOOM, DRAG_THRESHOLD_PX,
} from '../lightbox/viewer-math.js';

export function createZoomPan({ stage, content, onChange = () => {} }) {
  let view = initialView();
  const pointers = new Map(); // pointerId -> {x, y}
  let moved = false;          // past the 3 px click threshold
  let travel = { x: 0, y: 0 };
  let lastTap = 0;
  let lastType = 'mouse';
  let liveTimer = 0;

  const stageSize = () => ({ w: stage.clientWidth, h: stage.clientHeight });
  const contentSize = () => ({ w: content.offsetWidth, h: content.offsetHeight });

  /** Client -> stage px, dividing out the viewer box's spring-in scale. */
  const scale = () => (stage.clientWidth / stage.getBoundingClientRect().width) || 1;
  const point = (x, y) => {
    const r = stage.getBoundingClientRect(), k = scale();
    return { px: (x - r.left) * k, py: (y - r.top) * k };
  };

  function apply(next, { live = false } = {}) {
    view = next;
    clearTimeout(liveTimer);
    content.style.transition = live ? 'none' : '';
    if (live) liveTimer = setTimeout(() => { content.style.transition = ''; }, 140);
    const identity = view.zoom === MIN_ZOOM && !view.x && !view.y;
    content.style.transform = identity ? '' : `translate(${view.x}px, ${view.y}px) scale(${view.zoom})`;
    stage.classList.toggle('zoomed', view.zoom > MIN_ZOOM);
    onChange(view);
  }

  function reset() {
    pointers.clear();
    stage.classList.remove('dragging');
    apply(initialView(), { live: true });
  }

  function zoomBy(factor) {
    const s = stageSize();
    apply(zoomAt(view, factor, s.w / 2, s.h / 2, s, contentSize()));
  }

  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    const { px, py } = point(e.clientX, e.clientY);
    apply(zoomAt(view, wheelFactor(e.deltaY, e.ctrlKey, e.deltaMode), px, py, stageSize(), contentSize()), { live: true });
  }, { passive: false });

  stage.addEventListener('pointerdown', (e) => {
    lastType = e.pointerType;
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (!pointers.size) { moved = false; travel = { x: 0, y: 0 }; }
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    try { stage.setPointerCapture(e.pointerId); } catch { /* pointer already gone */ }
  });

  stage.addEventListener('pointermove', (e) => {
    const prev = pointers.get(e.pointerId);
    if (!prev) return;
    const before = [...pointers.values()].slice(0, 2);
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const after = [...pointers.values()].slice(0, 2);
    const k = scale();

    if (after.length === 2) { // pinch: zoom about the midpoint, then follow it
      moved = true;
      const dist = ([a, b]) => Math.hypot(a.x - b.x, a.y - b.y) || 1;
      const mid = ([a, b]) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });
      const m0 = mid(before), m1 = mid(after), { px, py } = point(m1.x, m1.y);
      const zoomed = zoomAt(view, dist(after) / dist(before), px, py, stageSize(), contentSize());
      apply(panBy(zoomed, (m1.x - m0.x) * k, (m1.y - m0.y) * k, stageSize(), contentSize()), { live: true });
      return;
    }

    if (view.zoom <= MIN_ZOOM) return;
    let dx = e.clientX - prev.x, dy = e.clientY - prev.y;
    if (!moved) {
      travel.x += dx; travel.y += dy;
      if (Math.hypot(travel.x, travel.y) < DRAG_THRESHOLD_PX) return;
      moved = true; dx = travel.x; dy = travel.y;
    }
    stage.classList.add('dragging');
    apply(panBy(view, dx * k, dy * k, stageSize(), contentSize()), { live: true });
  });

  function release(e) {
    if (!pointers.delete(e.pointerId)) return;
    if (pointers.size) return;
    stage.classList.remove('dragging');
    if (e.type === 'pointerup' && e.pointerType === 'touch' && !moved) { // double-tap
      const now = performance.now();
      if (now - lastTap < 320) {
        const { px, py } = point(e.clientX, e.clientY);
        apply(toggleZoomAt(view, px, py, stageSize(), contentSize()));
        lastTap = 0;
      } else lastTap = now;
    }
  }
  stage.addEventListener('pointerup', release);
  stage.addEventListener('pointercancel', release);

  stage.addEventListener('dblclick', (e) => {
    if (lastType === 'touch') return; // handled as a double-tap above
    const { px, py } = point(e.clientX, e.clientY);
    apply(toggleZoomAt(view, px, py, stageSize(), contentSize()));
  });
  content.addEventListener('dragstart', (e) => e.preventDefault());

  return {
    reset,
    zoomIn: () => zoomBy(1.25),
    zoomOut: () => zoomBy(1 / 1.25),
    /** Same zoom level, scrolled to the top (used when turning PDF pages). */
    toTop: () => apply(clampPan({ ...view, y: Number.MAX_SAFE_INTEGER }, stageSize(), contentSize()), { live: true }),
    reclamp: () => apply(clampPan(view, stageSize(), contentSize()), { live: true }),
    get zoom() { return view.zoom; },
  };
}
