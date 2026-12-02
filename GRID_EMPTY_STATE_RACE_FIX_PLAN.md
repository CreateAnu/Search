# Grid Empty-State Race-Condition Fix Plan

**Status: ✅ Built** — see "What was actually built" at the end of this doc.

Scope: `providers/results-provider.js` only (specifically `clearResults()` and
`PaginationController`). Every call site that calls `clearResults()` —
`providers/mode-provider.js` (×2), `features/albums/albums.js` (×1),
`features/documents/documents.js` (×2), `features/people/people.js` (×1) —
is reviewed below but **none of them need to change**. `components/grid-view.js`
(`renderGrid`/`renderDocGrid`) and `lib/ui-helpers.js` (`withGridTransition`)
are also out of scope — see §2 for why.

---

## 1. Root cause

This is the bug behind the report: the Photos hero shows on load, but by the
time it's visible it's already been replaced by "No results found" (and the
same thing happens switching into Docs mode — its hero gets clobbered by
"No matching documents found"). The diagnosis already pasted into the request
is correct; here's the full call chain it's describing, with line refs:

```
mode-provider.js  setMode('text')
  → clearResults()                                results-provider.js:85
      → resultsController.setItems([])             results-provider.js:88
          → onChange fires synchronously            (PaginationController.setItems, :40-44)
          → renderCurrentResultsPage()               results-provider.js:122
              → renderGrid([])                       results-provider.js:126
                  → withGridTransition(mutate)        grid-view.js:49
                      → document.startViewTransition(mutate)   ui-helpers.js:194
                      // mutate() is now QUEUED, not run — it executes on a
                      // later task once the browser has snapshotted #grid's
                      // current pixels, not on this call stack.
  → hidePagination()                               (synchronous, runs now)
  → el('grid').innerHTML = emptyStateHeroMarkup('photos')   (synchronous, runs now — hero is written)
  → el('results-count').textContent = ''

  [later, deferred task runs]
  → mutate() executes: grid.innerHTML = '<div class="state-empty">No results found</div>'
  // overwrites the hero that was just written above
```

The deferred write always wins because it's *scheduled after* the synchronous
code that follows it in `setMode()` — by the time it runs, the hero is already
on screen, so it's the last thing to touch `#grid`.

One detail worth confirming while testing: this only reproduces in browsers
that implement the View Transitions API (Chrome/Edge/Safari, per
`withGridTransition`'s own comment and `css-results.css:69`). Where it isn't
supported, `withGridTransition` calls `mutate()` immediately/synchronously
(`ui-helpers.js:194`), so `clearResults()`'s "No results found" write and
`setMode()`'s hero write both happen synchronously and in-order — hero wins,
no bug. That's consistent with this being visible now (View Transitions
shipped fairly recently) rather than something that would've shown up when
`clearResults()` was first written.

### Same pattern exists at 4 other call sites

Every other caller of `clearResults()` does the identical thing — call it,
then immediately overwrite `#grid` with something else:

| Caller | What it writes right after `clearResults()` |
|---|---|
| `mode-provider.js` `setMode('text')` | hero markup (the reported bug) |
| `mode-provider.js` `setMode('docs', {browse:false})` | docs hero markup (same bug, mirror case) |
| `albums.js` `loadAlbumCovers()` | `setGridLoading('Loading albums…')`, then later the real cover grid |
| `documents.js` `loadAllDocuments()` | `setGridLoading('Loading documents…')`, then `showResults()` |
| `documents.js` `loadDocFolders()` | `setGridLoading('Loading document folders…')`, then the real folder grid |
| `people.js` `clearPersonFilter()` | `emptyStateMarkup('Select a person above…')` |

None of these six call sites has ever wanted `clearResults()`'s own grid
write to actually appear — every one of them immediately supplies its own.
The other five aren't confirmed to be visibly broken today (harder to catch —
a one-frame flash under a loading skeleton, rather than a hero staying wrong
indefinitely), but they're exposed to the exact same race for the exact same
reason, so a fix that only patches `mode-provider.js` would leave this bug
latent in four other places.

## 2. Where the fix belongs (and where it doesn't)

- **Not `renderGrid`/`renderDocGrid`'s empty-state markup.** `"No results
  found"` / `"No matching documents found"` are correct and wanted when a
  *real* search comes back with zero hits — that path (`showResults()` →
  `resultsController.setItems(hits)`) is completely separate from
  `clearResults()` and must keep working exactly as it does today.
- **Not `withGridTransition`.** Deferring the DOM write is the entire point
  of that function (it's what lets the crossfade happen at all, per its own
  comment) — "fixing" that would mean removing the transition, not fixing
  this bug.
- **Not a `setTimeout`/`requestAnimationFrame` reorder in `mode-provider.js`.**
  That would mean guessing at the transition's internal timing, would still
  be racy on a slow device, and wouldn't touch the other four call sites.
- **The actual bug:** `clearResults()` triggers a grid *render* (via
  `resultsController.setItems([])`) that not one of its six callers ever
  wants to see, because `setItems()` was written for the one case that does
  want a render (a real search's hits landing) and has no render-free path
  for "just reset the state, I'm about to draw my own thing."

## 3. The fix

`results-provider.js`:

1. Give `PaginationController` a second, render-free reset:

   ```js
   resetItems() {
     this.#items = Object.freeze([]);
     this.#page = 1;
     // no this.#onChange(this) call — caller renders #grid itself next
   }
   ```

2. Point `clearResults()` at it instead of `setItems([])`:

   ```js
   export function clearResults() {
     lastSearchHits = [];
     activeTagName = null;
     resultsController.resetItems(); // state reset only — never touches #grid
   }
   ```

That's the whole fix. `setItems()` itself is untouched, so `showResults()`,
`showTagFilter()`, and `clearTagFilter()` — the cases that *do* want
`resultsController`'s own render — behave exactly as before.

**Why dropping the `onChange`-driven `renderPagination()` call is safe:**
every one of the six `clearResults()` callers already calls `hidePagination()`
itself immediately after (see the table in §1) — and `renderPagination()`
with `totalItems === 0` just calls `hidePagination()` anyway
(`pagination-bar.js:23`). So the pagination side of `onChange` was already
redundant at every existing call site; removing it changes nothing observable.

**No call-site changes needed.** `mode-provider.js`, `albums.js`,
`documents.js`, and `people.js` don't change at all — they were already doing
the right thing (clear state, then draw what you actually want); they were
just losing a race against a `clearResults()` that insisted on drawing
something of its own, later.

## 4. Build phases

1. Add `PaginationController#resetItems()` — isolated, one method, no other
   file touched yet.
2. Switch `clearResults()` to call it instead of `setItems([])`.
3. Manual QA pass (no frontend test runner in this repo, consistent with
   every other plan doc here):
   - Fresh load, Photos mode, no query → hero shows and *stays* — no flash
     of "No results found" first.
   - Click the mode-switch icon into Docs → docs hero shows and stays.
   - Focus the search box to bounce back to Text
     (`onSearchBoxFocus` → `setMode('text')`, same `clearResults()` call,
     different caller) → photos hero shows and stays.
   - Run a real photo search that returns zero hits → confirm
     `renderGrid`'s own `"No results found"` still appears — this path
     never touches `clearResults()`, so it should be unaffected, but it's
     the thing most likely to silently regress if the wrong function got
     edited.
   - Same zero-hit check for a doc search (`"No matching documents found"`).
   - Sidebar → Albums → Documents → Labels → back to Photos — confirm the
     loading skeleton and then the real cover/folder grid both still show
     correctly (they never needed `clearResults()`'s render, but worth
     confirming nothing regressed).
   - Apply and then clear a tag filter — touches the same
     `resultsController`, unaffected code path, quick sanity check.
   - If convenient, repeat the first three checks with View Transitions
     disabled (or in a browser without support) — this is the path that was
     never actually broken; confirm it's still not broken.
4. Regression check: a fresh grep for `clearResults(` at implementation time,
   to catch any call site added since this plan was written that might
   actually be relying on its old (accidental) render behavior. None of the
   six current call sites do (see §1's table).

## 5. Why this is the root fix, not a workaround

- Fixed once, in the one function every affected call site shares — not
  once per call site, and not missed at the four sites that haven't been
  reported yet.
- Removes the unwanted render itself, rather than reordering code to try to
  win a race against it — no timing assumptions, nothing that depends on
  guessing how long a view transition takes.
- Identical behavior with and without View Transitions API support, since
  there's no longer a deferred write to race against either way.
- Zero change to the real "search came back empty" experience — that path
  (`showResults()`) never goes through `clearResults()`, so
  `renderGrid`/`renderDocGrid`'s own empty-state text is untouched.

---

## What was actually built

Section 3's fix landed exactly as planned, in `providers/results-provider.js`
only — no other file needed to change:

- `PaginationController` gained `resetItems()`: sets `#items = []` and
  `#page = 1`, does **not** call `#onChange`. `setItems()` itself is
  untouched.
- `clearResults()` now calls `resultsController.resetItems()` instead of
  `resultsController.setItems([])`.

Confirmed via `node --check` on `results-provider.js` and every file that
either calls `clearResults()` or imports from `grid-view.js`
(`mode-provider.js`, `albums.js`, `documents.js`, `people.js`,
`grid-view.js` itself) — all pass, none needed edits. A fresh grep for every
`clearResults()` call site (six, matching §1's table) confirms none of them
relied on its old render side effect.

Not verified here (no browser in this environment, same limitation noted in
the other plan docs' own "what was actually built" sections): the actual
in-browser click-through — hero staying on screen through a fresh load and
through both mode switches, with and without View Transitions support. That's
§4's manual QA list; worth running it before calling this closed.
