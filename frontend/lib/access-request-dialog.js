'use strict';

/* ============================================================================
 * access-request-dialog.js — the "Request access" popup shown when someone
 * can't get through Google sign-in.
 *
 * Why this exists: while the Google OAuth app is in "Testing" status only
 * the accounts listed as test users can sign in. Everyone else lands on a
 * Google-owned "Access blocked" page inside the sign-in popup. That page is
 * on accounts.google.com, so this app cannot read it or redirect away from
 * it — the only signals we get are (a) the popup being closed before a
 * token arrived, and (b) an explicit "denied" error from the callback. Both
 * open this dialog; the sign-in page also has a permanent "Can't sign in?
 * Request access" link for people still staring at Google's error page.
 *
 * The contact address comes from AppConfig.accessRequestEmail
 * (config/app-config.js). If it's empty the dialog still opens, just with
 * wording that doesn't name an address — it never shows a made-up one.
 *
 * Built with DOM APIs + textContent only (no innerHTML), so the address and
 * any other text can never be interpreted as markup.
 * ========================================================================== */
import { AppConfig } from '../config/app-config.js';

let overlayEl = null;
let lastFocused = null;

function node(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}

function mailtoHref(email) {
  const subject = 'Access request for Semantic Search';
  const body = [
    'Hi,',
    '',
    'I would like access to Semantic Search.',
    '',
    'My Google account email (the one I will sign in with): ',
    '',
    'Thanks!',
  ].join('\n');
  return `mailto:${email}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    // Clipboard API can be unavailable (insecure context, denied permission).
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch (_) {
      return false;
    }
  }
}

function close() {
  if (!overlayEl) return;
  overlayEl.classList.remove('open');
  document.removeEventListener('keydown', onKeydown, true);
  if (lastFocused && typeof lastFocused.focus === 'function') lastFocused.focus();
  lastFocused = null;
}

function onKeydown(e) {
  if (e.key === 'Escape') { e.preventDefault(); close(); return; }
  if (e.key !== 'Tab' || !overlayEl) return;
  // Keep keyboard focus inside the dialog while it's open.
  const focusable = overlayEl.querySelectorAll('button, a[href]');
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}

function build(email) {
  const overlay = node('div', 'home-access-overlay');
  overlay.addEventListener('mousedown', (e) => { if (e.target === overlay) close(); });

  const modal = node('div', 'home-access-modal');
  modal.setAttribute('role', 'dialog');
  modal.setAttribute('aria-modal', 'true');
  modal.setAttribute('aria-labelledby', 'home-access-title');

  const closeBtn = node('button', 'home-access-x', '×');
  closeBtn.type = 'button';
  closeBtn.setAttribute('aria-label', 'Close');
  closeBtn.addEventListener('click', close);

  const title = node('div', 'home-access-title', 'Request access');
  title.id = 'home-access-title';

  modal.append(
    closeBtn,
    title,
    node('p', null,
      'Semantic Search is in private testing, so only approved Google accounts can sign in right now. ' +
      'If Google said "Access blocked" or the sign-in did not finish, you just need to be added.'),
  );

  if (email) {
    modal.append(node('p', null, 'Email the address below with the Google account you want to use, and you will be added:'));
    const row = node('div', 'home-access-email-row');
    row.append(node('span', 'home-access-email', email));
    const copyBtn = node('button', 'home-access-copy', 'Copy');
    copyBtn.type = 'button';
    copyBtn.addEventListener('click', async () => {
      const ok = await copyText(email);
      copyBtn.textContent = ok ? 'Copied' : 'Copy failed';
      setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1600);
    });
    row.append(copyBtn);
    modal.append(row);

    const mail = node('a', 'home-access-primary', 'Email to request access');
    mail.href = mailtoHref(email);
    modal.append(mail);
  } else {
    modal.append(node('p', null, 'Please ask the site owner to add your Google account as a tester.'));
  }

  const guest = node('button', 'home-access-secondary', 'Look around as a guest instead');
  guest.type = 'button';
  guest.addEventListener('click', () => {
    close();
    // home.js exposes this on window; no-op on pages that don't have it.
    if (typeof window.onGuestClick === 'function') window.onGuestClick();
  });
  modal.append(guest);

  overlay.append(modal);
  return overlay;
}

/** Opens the dialog. Safe to call repeatedly — rebuilt each time so a
 * changed AppConfig value is always reflected. */
export function showAccessRequestDialog() {
  const email = String(AppConfig.accessRequestEmail || '').trim();
  if (overlayEl) overlayEl.remove();
  overlayEl = build(email);
  document.body.appendChild(overlayEl);

  lastFocused = document.activeElement;
  overlayEl.classList.add('open');
  document.addEventListener('keydown', onKeydown, true);

  const firstAction = overlayEl.querySelector('.home-access-primary, .home-access-secondary');
  if (firstAction) firstAction.focus();
}
