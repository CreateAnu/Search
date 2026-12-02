'use strict';

/* ============================================================================
 * toast.js — small, dependency-free toast notifications.
 *
 * Why this exists alongside the inline .ad-error banners: an inline error
 * is easy to miss if the user has already looked away from the form (e.g.
 * tabbed back after a slow request), and it disappears the moment the form
 * re-renders. A toast is transient but attention-grabbing, and — unlike
 * the inline banner — it can also confirm success ("Signed in as ...")
 * without needing a permanent home in the layout.
 *
 * Deliberately generic (KISS/DRY): this file knows nothing about admin,
 * login, or any other feature. Any module can `import { showToast }`.
 * The stack container is created lazily on first use, so pages that never
 * call showToast() pay no cost.
 * ========================================================================== */
import { escapeHtml } from './ui-helpers.js';

let stackEl = null;
function getStack() {
  if (!stackEl) {
    stackEl = document.createElement('div');
    stackEl.className = 'toast-stack';
    // aria-live region: the container persists, individual toasts are
    // announced as they're appended. "polite" here — role on each toast
    // (below) is what makes errors interrupt (role="alert") vs success/
    // info wait their turn (role="status").
    stackEl.setAttribute('aria-live', 'polite');
    stackEl.setAttribute('aria-atomic', 'true');
    document.body.appendChild(stackEl);
  }
  return stackEl;
}

const ICONS = {
  error:   '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v6"/><path d="M12 16.5h.01"/></svg>',
  success: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
  info:    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 16v-5"/><path d="M12 7.5h.01"/></svg>',
};

/**
 * @param {string} message      Plain text — never HTML (see escapeHtml below).
 * @param {object} [opts]
 * @param {'error'|'success'|'info'} [opts.type='info']
 * @param {number} [opts.duration=5000]  ms before auto-dismiss; 0 = stays until closed.
 * @returns {() => void} dismiss  Call to close it early (rarely needed).
 */
export function showToast(message, { type = 'info', duration = 5000 } = {}) {
  const stack = getStack();
  const toast = document.createElement('div');
  toast.className = `toast toast-${type}`;
  // role="alert" interrupts screen readers immediately — reserved for
  // errors, since those are the ones the user must act on. Success/info
  // use "status" so they're announced without cutting off other speech.
  toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
  toast.innerHTML =
    `<span class="toast-icon">${ICONS[type] || ICONS.info}</span>` +
    `<span class="toast-msg">${escapeHtml(message)}</span>` +
    `<button class="toast-close" type="button" aria-label="Dismiss">&times;</button>`;
  stack.appendChild(toast);

  // Animate in on the next frame (can't transition from a just-inserted
  // node's own insertion in the same frame).
  requestAnimationFrame(() => toast.classList.add('toast-in'));

  let timer = null;
  const arm = () => { if (duration > 0) timer = setTimeout(dismiss, duration); };
  const disarm = () => { if (timer) clearTimeout(timer); };

  function dismiss() {
    disarm();
    toast.classList.remove('toast-in');
    toast.classList.add('toast-out');
    toast.addEventListener('transitionend', () => toast.remove(), { once: true });
  }

  toast.querySelector('.toast-close').addEventListener('click', dismiss);
  // Hovering (reading it) pauses the countdown; leaving resumes it.
  toast.addEventListener('mouseenter', disarm);
  toast.addEventListener('mouseleave', arm);
  arm();

  return dismiss;
}

/**
 * Fair warning for a bulk operation (local upload, Drive import) large
 * enough to plausibly run into a rate limit partway through — either
 * Google's own Drive API quota, or this app's self-protective
 * backend/middleware/rate_limit.py. Shown once, before the operation
 * starts, so a later stall or failure doesn't come as a surprise. No-op
 * at or below `threshold`, so ordinary small uploads stay silent.
 */
export function warnIfLargeBatch(count, { threshold = 100, noun = 'file' } = {}) {
  if (!(count > threshold)) return;
  showToast(
    `Working on ${count} ${noun}s — a batch this size can run into rate limits partway through and may take a while.`,
    { type: 'info', duration: 8000 }
  );
}

/**
 * The "if it still happens" half of warnIfLargeBatch above: a calmer,
 * specific popup for a 429 that made it all the way to the UI (see
 * lib/api-client.js's #request for the backoff that runs first, and
 * providers/drive-provider.js's importRootFolder for the progress-poll
 * case) — used instead of dumping the raw "rate limit exceeded" error
 * text, so hitting a rate limit reads as "try again shortly," not as an
 * unexplained crash.
 */
export function showRateLimitToast(context = 'This') {
  showToast(`${context} hit a rate limit and stopped — nothing was lost; try again in a minute or two.`, {
    type: 'error', duration: 8000,
  });
}
