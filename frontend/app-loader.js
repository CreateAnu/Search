'use strict';

/* ============================================================================
 * app-loader.js — fetches the HTML partials that make up the page body,
 * splices them into the shell markup in index.html, and only then boots
 * the application module. No build step, no template engine — this works
 * with any static file server (Flask, python -m http.server, etc). It does
 * require the page be served over HTTP, not opened as a local file:// —
 * which was already a requirement for this app's API calls.
 * ========================================================================== */

async function loadPartial(placeholderId, path) {
  const res = await fetch(path);
  if (!res.ok) throw new Error(`could not load ${path} (HTTP ${res.status})`);
  const html = await res.text();
  const placeholder = document.getElementById(placeholderId);
  if (!placeholder) throw new Error(`no placeholder #${placeholderId} found in index.html`);
  placeholder.outerHTML = html;
}

// Fades index.html's inline #boot-loader out and drops it from the DOM —
// see that block's own comment for why it exists. A CSS transition, not an
// instant removal, so the shell doesn't just replace one pop-in (blank ->
// everything at once) with another (loader -> everything at once). Falls
// back to a hard removal if transitionend never fires (e.g. the tab was
// backgrounded mid-transition, which can suspend rAF/transition timers) so
// this can never leave a full-viewport, click-blocking element stranded.
function hideBootLoader() {
  const loader = document.getElementById('boot-loader');
  if (!loader) return;
  loader.classList.add('boot-loader-out');
  const remove = () => loader.remove();
  loader.addEventListener('transitionend', remove, { once: true });
  setTimeout(remove, 500);
}

async function boot() {
  await Promise.all([
    loadPartial('app-header', './partials/partial-header.html'),
    loadPartial('app-sidebar', './partials/partial-sidebar.html'),
    // app-tray's own placeholder now lives inside partial-main.html's
    // .shell (moved there so the tray is a real flow child of .shell,
    // not a viewport-wide overlay — see css-selection.css's .tray
    // comment), so it only exists in the DOM once app-main's own fetch
    // below has already landed. Chained onto that promise instead of
    // sitting in this same Promise.all batch, which would let the two
    // fetches race — app-tray's getElementById could fire before
    // app-main's outerHTML swap ever happens, intermittently throwing
    // "no placeholder #app-tray found" depending on network timing.
    // Chaining (rather than awaiting the whole batch first) still lets
    // it start the moment app-main resolves, in parallel with whatever
    // else here is still in flight.
    loadPartial('app-main', './partials/partial-main.html')
      .then(() => loadPartial('app-tray', './partials/partial-tray.html')),
    loadPartial('app-lightbox', './partials/partial-lightbox.html'),
    loadPartial('app-doc-viewer', './partials/partial-doc-viewer.html'),
    loadPartial('app-dataset-modal', './partials/partial-dataset-modal.html'),
    loadPartial('app-inspect-sheet', './partials/partial-inspect-sheet.html'),
  ]);
  // The real shell exists now — start the fade immediately rather than
  // waiting on app.js too (import() resolving only means its top-level
  // synchronous code ran, not that its own async boot work, e.g.
  // initProfile(), has finished — that's what the grid's own skeleton
  // loading state, already built for exactly this, is for).
  hideBootLoader();
  // app.js queries the DOM and calls ping() as soon as it's imported, so it
  // must not load until every partial above is actually in the page.
  await import('./app.js');
}

boot().catch(({ message }) => {
  document.body.innerHTML = `<pre style="padding:2rem;color:#DC2626;font-family:monospace;white-space:pre-wrap">Failed to load the app shell: ${message}

Make sure this page is served over HTTP (not opened as a local file), and that the partial-*.html / *.js / *.css files sit next to index.html.</pre>`;
});
