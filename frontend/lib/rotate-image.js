'use strict';

/* ============================================================================
 * rotate-image.js — turns a picture by a saved quarter-turn for display.
 * The file itself is never changed: the app stores `rotation` (0/90/180/270,
 * clockwise) with each photo, and the grid thumbnails and the lightbox call
 * this to show it the right way up.
 * ========================================================================== */

export function normalizeRotation(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n % 90 !== 0) return 0;
  return ((n % 360) + 360) % 360;
}

/** Resolves to a data URL of `src` turned clockwise by `degrees`. Returns
 * `src` unchanged when there is nothing to turn, or when it cannot be
 * decoded — a picture shown sideways beats no picture. */
export function rotateDataUrl(src, degrees) {
  const deg = normalizeRotation(degrees);
  if (!src || deg === 0) return Promise.resolve(src);
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => {
      try {
        const quarter = deg === 90 || deg === 270;
        const canvas = document.createElement('canvas');
        canvas.width = quarter ? img.naturalHeight : img.naturalWidth;
        canvas.height = quarter ? img.naturalWidth : img.naturalHeight;
        const ctx = canvas.getContext('2d');
        ctx.translate(canvas.width / 2, canvas.height / 2);
        ctx.rotate((deg * Math.PI) / 180);
        ctx.drawImage(img, -img.naturalWidth / 2, -img.naturalHeight / 2);
        resolve(canvas.toDataURL('image/jpeg', 0.92));
      } catch {
        resolve(src);
      }
    };
    img.onerror = () => resolve(src);
    img.src = src;
  });
}
