/* Generated at container start by deploy/caddy/entrypoint.sh (a plain
 * `sed` substitution — see that script) from this template, into
 * config/runtime-config.js, which is what the HTML files actually load.
 * Never edit runtime-config.js by hand; it's regenerated on every
 * container start and not meant to be committed.
 *
 * If this file is served AS-IS (i.e. runtime-config.js was never
 * generated — you're not running this via deploy/docker-compose.yml),
 * window.__APP_CONFIG__ never gets set, and config/app-config.js's
 * resolveApiBase() falls through to its <meta name="api-base"> / same-
 * host:5050 defaults exactly as it always has — this file existing is
 * purely an enhancement for the Caddy-fronted deploy, not something the
 * rest of the app depends on.
 */
window.__APP_CONFIG__ = { apiBase: "https://api.findmystuff.in" };