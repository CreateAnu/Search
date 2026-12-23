'use strict';

/* ============================================================================
 * home.js — home.html's behavior. The app's one real sign-in entry point
 * (see partials/partial-header.html, which links here instead of
 * login.html), and — as of DRIVE_LABELS_SELECTION_PLAN.md Issue 1a — the
 * one place the mandatory Drive-connect gate lives: sign in with Google,
 * then straight into Drive connect if this tenant doesn't already have
 * one, and only then into the search UI. Drive connect/import *actions*
 * (reconnect, disconnect, photo import) still live in the profile panel
 * (features/profile/profile.js) for anyone already past this gate —
 * this file only owns getting a tenant *to* "Drive connected" the first
 * time (or again, after an explicit disconnect — see profile.js's
 * onDriveClick, which bounces back here for exactly that reason).
 *
 * There's no email/password path: the backend only supports Google
 * identity (see providers/tenancy-provider.js) — that form was removed
 * from home.html rather than left pointing at a route that doesn't exist.
 *
 * tenancyManager (providers/tenancy-provider.js) owns the sign-in OAuth
 * handshake, driveManager (providers/drive-provider.js) owns the Drive
 * one — this file is just the DOM flow stitching the two together, same
 * split as login.js and admin-page.js.
 *
 * onGuestClick() below (GUEST_DEMO_MODE_PLAN.md) is the one path out of
 * here that deliberately does NOT go through proceedPastSignIn() — a
 * guest is never signed in with Google and never needs Drive, so it goes
 * straight from tenancyManager.connectAsGuest() to index.html.
 * ========================================================================== */
import { showToast } from './lib/toast.js';
import { tenancyManager, SignInIncompleteError } from './providers/tenancy-provider.js';
import { showAccessRequestDialog } from './lib/access-request-dialog.js';
import { driveManager, DriveConnectIncompleteError } from './providers/drive-provider.js';

// Hands the session token to index.html through the URL fragment (never a
// query param, never storage — same reasoning as login.js's goToApp() and
// every other token in this app: it survives exactly one navigation and
// features/profile/profile.js reads and immediately strips it on boot.
function goToApp() {
  window.location.href = `index.html#session_token=${encodeURIComponent(tenancyManager.token)}`;
}

function showSignInBody() {
  document.getElementById('home-drive-overlay').classList.remove('open');
  document.getElementById('home-drive-required-body').classList.remove('visible');
  document.getElementById('home-signin-body').style.display = '';
}

function showDriveModal() {
  document.getElementById('home-signin-body').style.display = 'none';
  document.getElementById('home-drive-required-body').classList.remove('visible');
  document.getElementById('home-drive-modal-error').classList.remove('visible');
  document.getElementById('home-drive-overlay').classList.add('open');
}

/** The fallback a failed/abandoned Drive-connect attempt lands on —
 * "Cancel/close: no entry" per the plan's settled decision. Not a dead
 * end: its own "Try again" button re-runs onConnectDriveClick(). */
function showDriveRequired(message) {
  document.getElementById('home-drive-overlay').classList.remove('open');
  document.getElementById('home-signin-body').style.display = 'none';
  const errEl = document.getElementById('home-drive-required-error');
  if (message) {
    errEl.textContent = message;
    errEl.classList.add('visible');
  } else {
    errEl.classList.remove('visible');
  }
  document.getElementById('home-drive-required-body').classList.add('visible');
}

/** Runs right after a sign-in is established (fresh via onGoogleClick, or
 * silently restored on boot below) — the one place that decides whether
 * this tenant goes straight into the app or hits the Drive gate first.
 * driveManager.restoreConnection() is the Issue 1b fix: it's what lets
 * this check reflect a *previous* connection instead of always reading
 * "not connected" right after a fresh sign-in. */
async function proceedPastSignIn() {
  const connected = await driveManager.restoreConnection(tenancyManager.token);
  if (connected) { goToApp(); return; }
  showDriveModal();
}

async function onGoogleClick() {
  const errEl = document.getElementById('home-signin-error');
  const btn = document.getElementById('home-google-btn');
  errEl.classList.remove('visible');
  btn.disabled = true;
  try {
    await tenancyManager.connect();
    showToast(`Signed in as ${tenancyManager.user?.email}`, { type: 'success' });
    await proceedPastSignIn();
  } catch (err) {
    if (err instanceof SignInIncompleteError) {
      // Closed popup / denied consent — most often "not an approved tester"
      // while the Google app is in Testing mode. Offer a way in instead of
      // an error line. (Popup closed on purpose just dismisses the dialog.)
      showAccessRequestDialog();
    } else {
      errEl.textContent = err.message || 'Sign-in failed — please try again';
      errEl.classList.add('visible');
    }
  } finally {
    btn.disabled = false;
  }
}

/** The permanent "Can't sign in? Request access" link under the Google
 * button — for people stuck on Google's own "Access blocked" page, which
 * this app can't detect or replace. */
function onRequestAccessClick() {
  showAccessRequestDialog();
}

/** The modal's one button, and the "required" screen's "Try again" —
 * same handler, since both are just "attempt driveManager.connect()
 * again." Opens the real OAuth popup, so this only ever runs off a
 * genuine click (see connect()'s docstring on why an unprompted
 * window.open would just get blocked). `btn` is whichever of the two
 * buttons was actually clicked (see home.html's onclick="...(this)"). */
async function onConnectDriveClick(btn) {
  btn.disabled = true;
  try {
    await driveManager.connect(tenancyManager.token);
    showToast(`Drive connected as ${driveManager.email}`, { type: 'success' });
    goToApp();
  } catch (err) {
    if (err instanceof DriveConnectIncompleteError) {
      // Closed popup / denied consent — most often Google's "Access
      // blocked" page for a non-tester. Show the "required" screen calmly
      // (no red error) with the Request access dialog on top.
      showDriveRequired();
      showAccessRequestDialog();
    } else {
      showDriveRequired(err.message || 'Drive connection failed — please try again');
    }
  } finally {
    btn.disabled = false;
  }
}

/** "Continue as guest" — GUEST_DEMO_MODE_PLAN.md §2/§4.1. Deliberately
 * skips proceedPastSignIn()/the Drive-connect gate entirely: a guest
 * never needs Drive, there's nothing to connect, and the fixed demo
 * dataset is already indexed and waiting (§3.1) — mint a guest token and
 * go straight into index.html. `is_guest=1` alongside the usual
 * #session_token fragment is what tells profile.js's initFromRedirect()
 * to adopt this token as a guest (tenancyManager.adoptGuestToken())
 * instead of the normal sign-in path, which would try — and fail — to
 * call /tenancy/me for a token that has no real tenant behind it. */
async function onGuestClick() {
  const btn = document.getElementById('home-guest-btn');
  btn.disabled = true;
  try {
    await tenancyManager.connectAsGuest();
    window.location.href = `index.html#session_token=${encodeURIComponent(tenancyManager.token)}&is_guest=1`;
  } catch (err) {
    showToast(err.message || 'Could not start the demo — please try again', { type: 'error' });
  } finally {
    btn.disabled = false;
  }
}

/** "Sign out" on the "Drive connection required" screen — a full sign-out
 * (not just backing out of the Drive step), since there's nothing this
 * app can show a signed-in-but-Drive-less tenant anyway; back to a plain
 * sign-in is the only other place for this button to go. */
async function onDriveGateSignOutClick() {
  await tenancyManager.signOut();
  driveManager.reset();
  showSignInBody();
}

Object.assign(window, { onGoogleClick, onGuestClick, onConnectDriveClick, onDriveGateSignOutClick, onRequestAccessClick });

// A returning visitor with a still-valid session cookie (see
// providers/tenancy-provider.js's restoreSession()) shouldn't have to
// click "Sign in with Google" again just because they landed back on
// this page — straight into proceedPastSignIn() instead, same as a
// fresh sign-in. Silent: no button state to reset, no toast, since from
// the visitor's point of view they were simply never signed out.
tenancyManager.restoreSession().then((restored) => { if (restored) proceedPastSignIn(); });
