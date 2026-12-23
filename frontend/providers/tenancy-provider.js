'use strict';

/* ============================================================================
 * tenancy-provider.js — the *actual* per-person "log in with Google" state
 * for regular users, as opposed to providers/admin-provider.js (the single
 * site-owner's username/password login) or providers/drive-provider.js
 * (connecting a Drive account for storage — a separate OAuth handshake,
 * see that file). lib/api-client.js already had getSignInLoginUrl() /
 * tenancyMe() / tenancyAddMember() methods for this — this provider was
 * just missing, which is why regular sign-in had no UI at all until now.
 *
 * Same deliberate tradeoff as drive-provider.js and admin-provider.js: the
 * Bearer session token from GET /auth/signin/callback is held in memory
 * only (never localStorage/sessionStorage), so closing or reloading the
 * tab always means signing in again. If that turns out to be too
 * aggressive for a "log in once, stay logged in" consumer product, the fix
 * is on the backend (a real session cookie), not here — see this file's
 * connect() for why an in-memory token requires the whole sign-in step to
 * happen without ever navigating this tab away.
 *
 * The handshake mirrors drive-provider.js exactly: connect() opens
 * GET /auth/signin/login in a popup (not a top-level redirect — a redirect
 * would navigate this tab away and back, wiping the in-memory token before
 * it could ever be used). The backend redirects that popup to
 * signin-callback.html with the token in the URL *fragment*; that page's
 * only job is to postMessage the fragment back to window.opener and close
 * itself — see that file.
 *
 * home.js (home.html) reads this provider's singleton, tenancyManager, and
 * calls connect() to start a fresh sign-in — home.html is the app's real
 * entry point now (see partials/partial-header.html), not login.html.
 * login.html/login.js still exist and still work end to end, but nothing
 * links to them anymore as of the profile-panel rework (see
 * features/profile/profile.js's header comment) — orphaned the same way
 * features/drive/drive.js was (that one, plus features/admin/admin.js and
 * features/api-client/api-client.js, have since been deleted outright —
 * all three were fully orphaned, zero live imports anywhere, and one of
 * them being edited by mistake instead of its live counterpart is how
 * admin-page.js ended up calling a method admin-provider.js never had).
 * login.html/login.js are left as-is deliberately: unlike those three,
 * login.html is still a directly reachable URL, not just an unreferenced
 * module — deleting it is a bigger call than this pass makes.
 * setStorageFolder() below is separately dead regardless of entry point —
 * see its own docstring.
 * ========================================================================== */
import { api, ValidationError } from '../lib/api-client.js';

const _CALLBACK_ORIGIN = window.location.origin;
const _POPUP_FEATURES = 'width=480,height=640,menubar=no,toolbar=no,status=no';

/** Thrown by connect() when sign-in simply didn't complete in a way that
 * usually means "not an approved tester" while the Google app is in Testing
 * mode: the popup was closed before a token arrived (Google's own "Access
 * blocked" page can't be read cross-origin, so closing is the only signal
 * we get), or the callback reported a denied/missing-code outcome.
 * `reason` is 'closed' or 'denied'. home.js turns this into the "Request
 * access" dialog instead of a plain error line. */
export class SignInIncompleteError extends Error {
  constructor(reason, message) {
    super(message);
    this.name = 'SignInIncompleteError';
    this.reason = reason;
  }
}

// The backend relays Google's refusal as "missing 'code' from Google" (the
// consent screen was cancelled/denied, so no code came back); also match an
// explicit access_denied in case the message is ever passed through as-is.
const _DENIED_PATTERN = /access[_ ]denied|missing 'code'|\bdenied\b/i;

export class TenancyManager {
  #api;
  #token = null;
  #user = null;
  #tenant = null;
  #isGuest = false;

  constructor(apiClient) { this.#api = apiClient; }

  get isSignedIn() { return !!this.#token; }
  get user()        { return this.#user; }
  get tenant()      { return this.#tenant; }
  get token()       { return this.#token; }
  /** True once this tenant has a Drive folder on file — the whole point
   * of the onboarding flow in login.js. */
  get hasStorageFolder() { return !!this.#tenant?.storage_folder_id; }
  /** True for a "Continue as guest" session (GUEST_DEMO_MODE_PLAN.md) —
   * modeled as "signed in, with a flag" rather than a second parallel
   * manager, so every feature module that already gates on isSignedIn/
   * .token (albums.js, documents.js, labels.js, selection.js) keeps
   * working for a guest with zero changes of its own — see §4.1. Callers
   * that need to *change* behavior for a guest (locking write controls,
   * the tour FAB) check this flag explicitly instead. */
  get isGuest() { return this.#isGuest; }

  /** Opens the Google sign-in consent screen in a popup and resolves once
   * signin-callback.html hands a token back via postMessage — rejects if
   * the popup is blocked, the user closes it early, or Google/the backend
   * returns an error. Works for both new and returning users — Google
   * sign-in doubles as sign-up on first use, there's no separate form. */
  connect() {
    return new Promise((resolve, reject) => {
      const popup = window.open(this.#api.getSignInLoginUrl(), 'tenancy-oauth', _POPUP_FEATURES);
      if (!popup) {
        reject(new ValidationError('Your browser blocked the popup — allow popups for this site and try again'));
        return;
      }

      let settled = false;
      const cleanup = () => {
        settled = true;
        window.removeEventListener('message', onMessage);
        clearInterval(watcher);
      };

      const onMessage = async (event) => {
        if (event.origin !== _CALLBACK_ORIGIN) return; // ignore anything not from our own signin-callback.html
        const data = event.data;
        if (!data || data.source !== 'signin-oauth-callback') return;
        cleanup();
        if (data.error) {
          reject(_DENIED_PATTERN.test(data.error)
            ? new SignInIncompleteError('denied', data.error)
            : new ValidationError(data.error));
          return;
        }
        try {
          await this.#adopt(data.token);
          resolve(this);
        } catch (err) {
          reject(err);
        }
      };
      window.addEventListener('message', onMessage);

      const watcher = setInterval(() => {
        if (popup.closed && !settled) {
          cleanup();
          reject(new SignInIncompleteError('closed', 'Sign-in window was closed before finishing'));
        }
      }, 500);
    });
  }

  /** Hydrates state from a token this tab already has — used by the main
   * app (features/profile/profile.js) to pick up the session token
   * login.js hands off through the post-redirect URL fragment, without
   * making the user sign in a second time. See that file for why a
   * fragment (not storage) is how it crosses the page navigation. */
  signInWithToken(token) { return this.#adopt(token); }

  /** home.js's "Continue as guest" — see GUEST_DEMO_MODE_PLAN.md §4.1.
   * Mints a fresh role="guest" token (routes/guest_routes.py's POST
   * /auth/guest/session) and adopts it. Deliberately does NOT go through
   * #adopt()/tenancyMe(): there's no /tenancy/me round-trip for a guest
   * to make — no real user, no real tenant, nothing the frontend doesn't
   * already know (the fixed demo tenant every guest resolves to
   * server-side, see dependencies.build_guest_tenant_context) — so this
   * resolves the moment the token comes back, no second network call in
   * the way a real sign-in's #adopt() needs. Rejects with whatever
   * api.guestSession() rejects with (a 503 ApiError when guest mode isn't
   * configured on this deployment) — home.js's onGuestClick turns that
   * into a toast the same way any other startup failure would. */
  async connectAsGuest() {
    const { session_token } = await this.#api.guestSession();
    this.#adoptGuest(session_token);
  }

  /** index.html's counterpart to connectAsGuest() above — hydrates from a
   * guest token this tab already has (home.js's post-"Continue as guest"
   * redirect hands it through the URL fragment, same #session_token
   * mechanism a real sign-in uses, plus &is_guest=1 — see
   * features/profile/profile.js's initFromRedirect()). Never mints a new
   * token itself (that already happened once, on home.html) and, like
   * connectAsGuest(), never calls /tenancy/me — there's nothing there for
   * a guest that this tab doesn't already know. */
  adoptGuestToken(token) { this.#adoptGuest(token); }

  #adoptGuest(token) {
    this.#token = token;
    this.#user = null;
    this.#tenant = null;
    this.#isGuest = true;
  }

  /** The fix for the thing this file's header comment calls out as a
   * possible problem: with the token held only in memory, a plain
   * reload (no fragment on the URL) used to always mean signed-out,
   * even seconds after a real sign-in. This asks
   * routes/signin_routes.py's GET /auth/signin/session — backed by its
   * httpOnly cookie, never touched by this file directly — "is there
   * still a valid session for this browser?" and adopts it silently if
   * so. Callers (profile.js, storage.js, home.js) should treat this as
   * best-effort: resolves `true` on success, `false` on any failure
   * (no cookie, expired, server unreachable) rather than throwing —
   * "not signed in" is an ordinary outcome here, not an error to
   * surface. */
  async restoreSession() {
    try {
      const { session_token } = await this.#api.signinSession();
      await this.#adopt(session_token);
      return true;
    } catch {
      return false;
    }
  }

  async #adopt(token) {
    this.#token = token;
    // A real sign-in is never a guest session, even if this same
    // instance previously held one (signOut() already clears #isGuest
    // too, so this is belt-and-suspenders, not the only place it's
    // reset — see that method).
    this.#isGuest = false;
    try {
      const { user, tenant } = await this.#api.tenancyMe(token);
      this.#user = user;
      this.#tenant = tenant;
    } catch (err) {
      // Only a genuine auth rejection means the token itself is no
      // good — anything else (429 from backend/middleware/rate_limit.py,
      // a dropped connection, a 5xx) is a failure to *check* the
      // session, not proof the session is invalid. Wiping state on
      // those transient failures is what used to bounce an already
      // signed-in tenant to the signed-out header the moment a bulk
      // upload/import (which can burn through the same shared per-IP
      // rate-limit budget — see AGENTS.md item 1/2) made an unrelated
      // /tenancy/me call fail. Leave #user/#tenant as whatever they
      // already were in that case; #token stays set too, so isSignedIn
      // still reads true (renderProfile() already degrades fine with a
      // null user — blank email, '?' avatar — rather than crashing).
      if (err.status === 401 || err.status === 403) {
        this.#token = null;
        this.#user = null;
        this.#tenant = null;
      }
      throw err;
    }
  }

  /** Re-fetches /tenancy/me — call after setStorageFolder() so `tenant`
   * reflects whatever the backend actually saved, rather than assuming
   * the local optimistic update matches it. */
  async refresh() {
    if (!this.#token) return;
    const { user, tenant } = await this.#api.tenancyMe(this.#token);
    this.#user = user;
    this.#tenant = tenant;
  }

  /** Records which Drive folder this tenant's stuff lives in. `driveToken`
   * is providers/drive-provider.js's driveManager.token — the Drive
   * account has to already be connected before this can succeed, since
   * the backend needs to know which Drive account the folder id belongs
   * to (see ApiClient.tenancySetStorageFolder's comment). */
  async setStorageFolder(folderId, driveToken) {
    if (!this.#token) throw new ValidationError('Sign in first');
    if (!driveToken) throw new ValidationError('Connect Google Drive first');
    const trimmed = String(folderId ?? '').trim();
    if (!trimmed) throw new ValidationError('Enter or pick a folder first');
    await this.#api.tenancySetStorageFolder(trimmed, driveToken, this.#token);
    await this.refresh();
    return this.#tenant;
  }

  /** Clears local state immediately (so the UI updates right away even
   * if the network is slow/down), then best-effort clears the httpOnly
   * cookie GET /auth/signin/session reads — otherwise a signed-out tab
   * would come right back to signed-in on its next reload via
   * restoreSession() above, which would make sign-out look broken.
   * Swallows the network call's own errors: the local state is already
   * cleared either way, and there's no cookie-specific error worth
   * surfacing to whoever clicked "Sign out". */
  async signOut() {
    this.#token = null;
    this.#user = null;
    this.#tenant = null;
    // A guest session has no server-side row to sign out of at all (see
    // dependencies.build_guest_tenant_context's docstring) — the
    // signinLogout() call below is specifically about clearing the real
    // sign-in's httpOnly cookie, which a guest never had in the first
    // place. Reset the flag either way so a stale instance can't keep
    // reading as a guest after this.
    const wasGuest = this.#isGuest;
    this.#isGuest = false;
    if (wasGuest) return;
    try { await this.#api.signinLogout(); } catch { /* already signed out locally either way */ }
  }
}

export const tenancyManager = new TenancyManager(api);
