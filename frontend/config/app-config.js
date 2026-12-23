'use strict';

/* ============================================================================
 * app-config.js — the one place that decides where the API lives and the
 * handful of tunables (page sizes, timeouts, limits) the rest of the app
 * reads instead of hard-coding numbers.
 * ========================================================================== */

/* ── CONFIG (Portability) ───────────────────────────────────────────────────
 * No endpoint is hard-coded. Resolution order: a window.__APP_CONFIG__
 * injected by whoever serves this page, a <meta name="api-base"> tag, then
 * finally same-host on the known dev port as a last-resort default (keeps
 * zero-config local usage working).
 *
 * This is also the hook for pointing a packaged desktop build at a remote,
 * always-on server instead of localhost — set window.__APP_CONFIG__.apiBase
 * (or a <meta name="api-base"> tag) before this script runs, and nothing
 * else in the app needs to change.
 *
 * Deliberately does NOT read an ?api= query param, even though that's the
 * most convenient override to type by hand: every fetch() in the app funnels
 * through ApiClient#request using whatever this resolves to (lib/api-client.js),
 * including the admin login POST (plaintext username/password) and every
 * Bearer-token call. A query param is something an attacker puts in a link,
 * not something this page's own deployer controls — a single crafted
 * "…/index.html?api=https://attacker.example" link would silently repoint
 * every request an already-signed-in admin makes, credentials included, at
 * a server the attacker owns. window.__APP_CONFIG__ and the <meta> tag below
 * don't have that problem: both are set by whoever serves this page, which
 * is the trust boundary that actually matters here. */
/* Known production sites -> their API. Used only when neither
 * window.__APP_CONFIG__ nor the <meta> tag supplied a value (e.g. if
 * config/runtime-config.js failed to deploy and 404s). Hard-coded here on
 * purpose: this file is deployed with the site, so it can't go missing the
 * way a generated file can, and it is set by the deployer, not by a URL. */
const PRODUCTION_API_BY_HOST = Object.freeze({
  'findmystuff.in':     'https://api.findmystuff.in',
  'www.findmystuff.in': 'https://api.findmystuff.in',
});

function resolveApiBase() {
  const fromWindow = window.__APP_CONFIG__?.apiBase;
  const fromMeta   = document.querySelector('meta[name="api-base"]')?.content;
  const fallback   = PRODUCTION_API_BY_HOST[location.hostname]
    || `${location.protocol}//${location.hostname}:5050`;
  return (fromWindow || fromMeta || fallback).replace(/\/+$/, '');
}

/* ── ACCESS-REQUEST EMAIL ───────────────────────────────────────────────────
 * Shown in the "Request access" popup for people who can't sign in while the
 * Google OAuth app is in Testing mode. SET YOUR EMAIL HERE, between the
 * quotes, e.g. 'you@gmail.com'. Left empty, the popup still works but only
 * says "ask the site owner" — it never invents an address. */
const ACCESS_REQUEST_EMAIL = 'Anuragsatav0507@gmail.com';

export const AppConfig = Object.freeze({
  apiBase: resolveApiBase(),
  accessRequestEmail: ACCESS_REQUEST_EMAIL,
  requestTimeoutMs: 15000,
  // Uploads (and Drive imports) sit on one HTTP request from "bytes sent"
  // through "server has embedded/indexed every file" — see lib/api-client.js's
  // #uploadForm doc comment. This MUST be generous, not just "timeoutMs
  // plus a bit": a batch of documents can legitimately take minutes to
  // extract + embed server-side after the last byte has already landed.
  // This was previously unset, which meant ApiClient's own
  // `uploadTimeoutMs = timeoutMs` default silently kicked in — every
  // upload/import got the 15s search-request budget above and failed with
  // "Upload timed out" well before any real batch could finish embedding.
  uploadTimeoutMs: 10 * 60 * 1000, // 10 minutes
  maxRetries: 2,          // bounded — never retry forever
  pageSizeImages: 24,
  pageSizeDocs: 10,
  searchNImages: 100,      // results fetched per query, paged client-side
  searchNDocs: 60,
  searchThreshold: 0.9,     // display-only "good match" cutoff for image/text search — does not exclude results
  searchDocThreshold: 0.55, // same, for doc search
  maxQueryLength: 300,
  maxTagNameLength: 80,
  // ── upload/import progress estimation (lib/upload-progress.js) ──────────
  // Once every byte is sent, the server is still embedding/extracting with
  // no progress signal back to the browser (a single response ends the
  // request — see #uploadForm's doc comment). These are rough, deliberately
  // conservative per-file time budgets used only to drive an *estimated*
  // percentage + ETA during that blind stretch, never to decide when the
  // work is actually done — the tracker always waits for the real response
  // before showing 100%. Tune these against your own embedding backend if
  // the estimate is consistently too optimistic or pessimistic.
  embedSecondsPerImage: 1.2,
  embedSecondsPerDocument: 3.5,
});
