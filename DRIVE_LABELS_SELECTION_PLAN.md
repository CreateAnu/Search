# Drive Onboarding, Labels, and Selection-Toolbar Plan

Scope: **signed-in tenant users only.** The admin panel (`admin_routes.py`,
`admin_controller.py`, `admin-page.js`) is explicitly out of scope for
everything below — none of these four items touch it.

This groups four reported issues into eight build phases, ordered so each
phase either ships something usable on its own or lays the foundation the
next phase needs. Each issue section below states the current behavior in
this codebase (with file references) before proposing the fix, so the
"why" doesn't get lost between now and whenever this actually gets built.

---

## Issue 1 — Drive connection: onboarding flow + persistence

### 1a. Current onboarding flow doesn't match what's wanted

Today, `home.js` is a single-step flow: sign in with Google, land straight
in the app. Drive connect lives inside the profile panel
(`features/profile/profile.js`) as an optional action, reachable any time,
never forced. This was a deliberate earlier change — `home.js`'s own
header comment notes Drive connect "used to gate entry" (the old
`login.html` steps 2/3) and was moved into the profile panel on purpose,
to stop blocking the way in.

Wanted instead: right after Google sign-in succeeds, a modal —
*"You must connect Google Drive to use this app"* — with an OK button
that flows straight into the Drive OAuth popup, so sign-in and Drive
connect feel like one continuous step rather than two separate,
independently-discoverable actions.

### 1b. Drive connection doesn't survive a reload — this part IS a bug

Traced this one down. It's not a token expiring — it's a missing piece of
frontend wiring, and the backend already has everything needed to fix it
with no backend changes at all:

- `tenancy-provider.js`'s `TenancyManager` has a `restoreSession()` method:
  on boot, it calls `GET /auth/signin/session` (backed by a real httpOnly
  cookie) and silently re-adopts the session if one exists. This is why
  sign-in itself "remembers." It's called from `home.js` on load and
  `profile.js` on panel open.
- `drive-provider.js`'s `DriveManager` has **no equivalent method.** The
  only place `#adopt()` (the method that sets `isConnected = true`) ever
  gets called is from `connect()`, i.e., after a fresh OAuth popup
  round-trip. There's no "check whether Drive is already connected and
  adopt silently" path anywhere.
- The backend already persists the connection permanently, server-side,
  in the `drive_connections` table — `GET /auth/google/status`
  (`drive_auth_routes.py`) already returns everything needed
  (`connected`, `email`, `sync_root_folder_name`, `sync_enabled`,
  `last_synced_at`) for an already-connected tenant, and cleanly 404s
  ("no Drive connection found for this tenant") for one that isn't
  connected. Nothing about this expires or needs re-consent.

So: the backend has known the whole time. The frontend just never asks.

### Decisions (settled)

- **Who hits the modal:** everyone, whenever they're signed in but Drive
  isn't connected — first-time users and anyone who disconnects later
  (`profile.js`'s existing disconnect action) alike. Concretely: show it
  whenever `tenancyManager.isSignedIn && !driveManager.isConnected` is
  true right after boot/sign-in. Once connected, this condition is never
  true again for that tenant unless they explicitly disconnect — so in
  practice each tenant "hits it" once per connection, not on every
  ordinary sign-in.
- **Cancel/close:** no entry. Replace the normal redirect into the app
  with a clear "Drive is required to use this app" screen, not a silent
  block — see copy draft below. This is *not* a hard dead end, though:
  the screen keeps a "Try again" button that reopens the same Drive
  connect flow, so a change of mind doesn't require reloading the page
  or signing in again from scratch. (Flag this if a harder stop —
  no retry, straight back to sign-in — is actually what's wanted;
  "don't let them in" was clear, "give them a way back in" is my own
  assumption on top of that.)
- **Modal copy must be transparent about what Drive access is for and
  what it does/doesn't grant** — see draft below.

### Draft modal copy

> **Connect Google Drive to continue**
>
> Your photos and documents live in your own Google Drive — this app
> indexes them (thumbnails, text extraction, search) so you can find and
> browse them here, but Drive stays where the actual files are kept.
>
> When you connect, Google only ever grants this app access to the
> specific files and folders **you** choose — never your whole Drive, and
> nothing else in your account is visible to it.
>
> Drive is required — there's nothing to show you until it's connected.
>
> `[ Connect Google Drive ]`

And for the cancel/no-entry screen:

> **Drive connection required**
>
> This app needs access to a Google Drive folder to store and show your
> photos and documents — without it there's nothing here to browse yet.
>
> `[ Try again ]`  `[ Sign out ]`

Two things worth double-checking before this ships as real copy, not
just a draft:
- **"nothing else in your account is visible to it"** is accurate *for
  the multi-tenant self-serve sign-up path specifically* — that path
  requests the narrower `drive.file` scope (`services/drive_storage.py`'s
  `DRIVE_FILE_SCOPES`), which only grants access to files/folders the
  person explicitly picks through Google's own picker/consent UI. The
  separate, broader `drive` scope (`_SCOPES` in that same file) exists
  for a different, single-tenant/operator path — worth confirming the
  onboarding modal is only ever shown on the self-serve path this scope
  claim is actually true for, not accidentally also on the operator one.
- Whether "this app indexes them... but nothing else touches our
  servers" level of claim is accurate depends on exactly what gets
  stored server-side today (thumbnails cached, extracted text, vector
  embeddings, etc.) — the copy above deliberately avoids an absolute
  "nothing ever touches our servers" claim for that reason, but it's
  worth a real check against what `document_photo_router.py` /
  `indexing_service.py` actually persist before this goes out, since
  inaccurate privacy copy is a worse outcome than being a little more
  conservative in what it promises.

### Steps

1. **Fix persistence first (Phase 1 below) — small, isolated, immediately
   useful on its own regardless of what happens with 1a.** Add
   `DriveManager.restoreConnection(tenantToken)`, mirroring
   `TenancyManager.restoreSession()`: call `GET /auth/google/status`,
   adopt the result on success (200), stay unconnected on failure (404
   or anything else) — same "best-effort, not an error to surface"
   posture `restoreSession()` already has. Wire it in right after
   `tenancyManager.restoreSession()` succeeds, in both places that call
   it today (`home.js`, `profile.js`).
2. **Then the onboarding modal (Phase 2 below).** After
   `tenancyManager.connect()` resolves in `home.js`'s `onGoogleClick()`
   (and after a successful `restoreSession()` that finds Drive *not*
   connected), show the mandatory modal above. Its button triggers
   `driveManager.connect(tenancyManager.token)` immediately — same call
   `profile.js`'s existing "Connect Drive" button already makes.
   Cancelling/closing shows the "Drive connection required" screen
   instead of `goToApp()`'s normal redirect.

---

## Issue 2 — Labels only work on photos, not documents

### Current state

"Labels" in this codebase are `TagStore` in `selection-provider.js` — an
in-memory `Map` of tag name → items, applied via `applyTag()` in
`selection.js`. The apply/filter/badge machinery itself isn't
photo-specific — it just operates on whatever's in `selectionStore`.

The actual gap is one level down: `grid-view.js`'s `renderGrid()` (the
photo grid) wires `card.onclick = () => toggleSelect(uid)` and renders a
`.card-tag-badge` div per card. Its document counterpart, `renderDocGrid()`
(same file), does neither — a doc card's only click behavior is
`dvOpen(uid)` (open the document viewer). There's no checkbox, no
tag badge, no way to select a document at all today, which is why
labeling "only" ever worked for images — documents were never wired into
selection in the first place.

### Steps

1. Give document cards the same selection affordances photo cards have:
   a checkbox, `card.onclick` toggling selection (needs to coexist with
   the existing click-to-open-viewer behavior — likely: click selects,
   double-click opens, matching the photo grid's click-selects/
   double-click-opens convention already used for images), and a
   `.card-tag-badge`.
2. Confirm `applyTag()`'s item-shape mapping (currently pulls
   `dataset_id, filename, drive_url, filepath, modality, year,
   folder_name, event, similarity, match` off the hit) also makes sense
   for a `DocHit` — e.g. `doc_type` isn't in that list today and probably
   should be, so a tag panel entry for a document can show something more
   useful than blank.
3. This phase can ship with tags still in-memory (today's behavior) — it
   only fixes documents being unselectable. Issue 3 below is what makes
   labels durable; the two are independent and can land in either order,
   though doing 2 first means 3's persistence work only has to be built
   once, for both photos and documents together, instead of twice.

---

## Issue 3 — Labels don't survive a session; want a browsable label list

### Current state

Confirmed fully client-side and session-only: `TagStore` lives entirely
in a JS `Map` in the tab's memory. There is no backend concept of a tag
at all — no table, no route, nothing in `backend/` matches "tag" as a
labeling feature (the only backend hits for "tag" are unrelated: face
clustering, Drive sync's internal bookkeeping, etc.). `exportTags()`
exists as the only escape hatch today — a manual "download as JSON" — but
that's a workaround, not persistence.

### Steps

1. **New backend persistence layer.** A `labels` (or `tags`) table,
   scoped per tenant, per this codebase's existing multi-tenant pattern
   (every other tenant-scoped table keys off `tenant_id`; see
   `services/tenancy/` for the existing pattern to follow) — one row per
   label name, and a join table (or a `label_id` + `file_id` +
   `dataset_id` rows table) recording which files carry which label.
   New routes, tenant-scoped the same way `tenant_storage_routes.py`'s
   reclassify routes are (signed-in required; Drive connection not
   obviously required here, since labels are an app-level concept, not a
   Drive one — worth confirming): `GET /tenant-storage/labels` (list),
   `POST /tenant-storage/labels` (create/apply to a set of file_ids),
   `DELETE /tenant-storage/labels/{name}` (remove + untag), and
   `GET /tenant-storage/labels/{name}` (list a label's members, mixing
   both photos and documents once Issue 2 lands).
2. **Point `TagStore`/`applyTag()`/`deleteTag()`/`toggleTagFilter()` at
   the new API** instead of the in-memory `Map` — `selection-provider.js`
   and `selection.js` both need real backend calls in place of pure
   client-side state. `tag-panel.js`'s rendering can likely stay mostly
   as-is if the new API's shape mirrors `TagStore.entries()`'s existing
   `[name, items[]]` shape closely.
3. **A persistent "Labels" browse surface**, per the ask: a list button
   sitting beneath Albums and Documents in the nav, opening a list of all
   labels (from step 1's `GET /labels`); clicking one shows every
   image/document carrying it — effectively a saved, permanent version of
   what `toggleTagFilter()`'s temporary "filter the current grid to this
   tag" already does today, except reachable on its own rather than only
   from an active selection, and it should survive navigating away and
   coming back (which today's filter, tied to `results-provider.js`'s
   in-memory active filter, does not).

---

## Issue 4 — Selection toolbar only has "Label"; wants Delete + Move too

### Current state

`partial-tray.html`'s selection tray has exactly two actions: **Clear**
and **Apply tag**. No delete, no move, despite the move-to-Documents/
move-to-Photos feature already existing per-item in the lightbox/doc
viewer (see the earlier reclassify work: `POST /tenant-storage/images
/reclassify` and `.../documents/reclassify`, both signed-in +
Drive-connected only).

There is also currently **no delete capability anywhere in this app for
a single photo or document** — not in the admin panel, not anywhere. It
doesn't need to be invented from nothing, though: `IndexingService.
sync_with_drive` (`services/indexing_service.py`) already does exactly
this kind of removal internally when a file vanishes from Drive —
`self._store.delete(stale_ids)` (the vector store's existing `delete()`
primitive) paired with `self._catalog.remove_many(stale_ids)` (the
catalog's existing `remove_many()`). A user-facing delete action is
mostly a matter of exposing that same pair of calls through a new
tenant-scoped route, not building new primitives.

### Steps

1. **Move, bulk version.** The per-item reclassify endpoints already
   exist; this just needs a loop in the frontend (call
   `tenantReclassifyPhotoToDocument`/`tenantReclassifyDocumentToPhoto`
   once per selected item, same as the lightbox/doc-viewer buttons do for
   one) plus a toolbar button, a confirm prompt showing the count, and
   per-item success/failure handling (a mixed batch — some already
   moved, one mid-Drive-hiccup — needs a clear partial-failure summary,
   not just an all-or-nothing toast). No new backend endpoint is strictly
   required, though a real bulk endpoint (one request instead of N) would
   be worth it once this is something people do to dozens of items at
   once rather than one-at-a-time from the lightbox — same reasoning as
   nearly every other bulk-vs-one-at-a-time tradeoff already documented
   elsewhere in this codebase's comments.
2. **Delete.** New tenant-scoped route(s) — same shape as the reclassify
   routes (signed-in + Drive-connected, dataset forced server-side) —
   wrapping `vector_store.delete()` + `catalog.remove_many()` per the
   precedent in `sync_with_drive` above. **Needs a decision before
   building:** does "delete" only remove the item from this app's index
   (leaving the underlying file untouched in the tenant's own Drive,
   symmetric with how "move" doesn't touch Drive either), or does it also
   delete the file from Drive itself? The former is lower-risk and
   matches how every other action in this app treats a tenant's Drive as
   theirs to manage, not this app's to mutate on their behalf — but worth
   confirming explicitly given how unrecoverable a real Drive delete
   would be.
3. **Toolbar UI.** Extend `partial-tray.html` with "Move to
   Documents"/"Move to Photos" (label depends on what's currently
   selected — see below) and "Delete" buttons alongside the existing
   Clear/Apply tag, each following the existing `onclick="..."` +
   window-global-function wiring pattern `applyTag()`/`clearSelection()`
   already use.
4. **Mixed-type selections.** Once Issue 2 lands, a selection can contain
   both photos and documents at once. Move only makes sense in one
   direction per item (a photo can only move to Documents, a document
   only back to Photos, and only if it came from a photo — see the
   `source_type` field added for exactly this in the earlier reclassify
   work) — so a single "Move" button covering a mixed selection needs to
   either run each item through its own correct direction automatically,
   or the button needs to become two (disabled/hidden appropriately)
   depending on what's selected. Delete has no such split — it works the
   same for either type.

---

## Issue 5 — Upload-time classifier never actually runs (root cause of both new reports)

### Current state

- `services/document_photo_classifier.py` (a real, OCR-based
  word-count + confidence classifier — not a stub) genuinely is wired
  into `IndexingService.index_folder`
  (`services/indexing_service.py` lines ~116-160), and every ingest path
  — browser upload, Drive import, bulk local-folder indexing — funnels
  through that one method, so the wiring itself is shared everywhere,
  not missing from some paths and present in others.
- It only runs, though, when `self._document_photo_router is not None`
  — which `services/dataset_session.py`'s `get_or_build` only ever
  passes when `config.doc_photo_classification_enabled` is `True`. That
  flag (`SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED`, `config.py` line 168)
  **defaults to `False`**, and isn't set — or even mentioned — in
  `.env.example`, `render.yaml`, or `docker-compose.yml`. Unless that
  exact env var was set by hand somewhere outside this repo,
  classification has been off on every deploy this whole time.
- Net effect: every uploaded image goes straight into Photos regardless
  of how document-like it looks — exactly the "clear document ended up
  in Albums" report.
- Side note, not itself a bug: `document_photo_classifier.py`'s own
  module docstring ("no callers yet... wiring those up is a later step")
  is stale — it predates the real wiring landing, and reads as though
  the feature was never connected to anything at all. Worth a quick doc
  fix alongside the real one so it doesn't send the next person
  debugging this exact symptom down the wrong path, the way it nearly
  did here.

### "Documents doesn't show any images" — same root cause, not a second bug

Checked whether a converted document actually displays once one exists,
rather than assuming: `document_photo_router.py`'s `convert()` builds a
synthetic PDF that embeds the *actual photo* as its one page
(`build_synthetic_pdf` → `page.insert_image(...)` — a real embedded
image, not OCR text on a blank page), stores it with `doc_type: "pdf"`,
and the doc grid already renders a real page-1 thumbnail for anything
with `doc_type === "pdf"` (`grid-view.js`'s `loadDocThumb`). So the
display path is fine as-is — nothing to fix there. Documents has never
shown an image-derived entry for the same reason as above: classification
has always been off, so nothing has ever gone through `convert()` except
whatever's been run by hand through the reclassify endpoints or the
backfill script.

### Steps

1. Turn `SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED` on for real, and add
   it — documented, not just theoretically possible — to
   `.env.example`/`render.yaml`/`docker-compose.yml`, so it's a visible
   setting rather than something only discoverable by reading
   `config.py` directly.
2. Before trusting it on real content, sanity-check the two threshold
   envs (`SEARCH_DOC_PHOTO_MIN_WORDS`, default 12;
   `SEARCH_DOC_PHOTO_MIN_CONFIDENCE`, default 60.0) against a handful of
   real photos already in this app's library — an ordinary portrait or
   landscape shot with a sign or T-shirt logo in frame (should stay a
   photo) alongside an actual scanned page (should convert) — rather
   than trusting the defaults blind.
3. Fix `document_photo_classifier.py`'s stale docstring to reflect the
   wiring that actually exists now.
4. Photos already misclassified before this is turned on (the one just
   uploaded included) won't retroactively move themselves once the flag
   flips — `scripts/reclassify_photo_library.py --dry-run` (already
   built, per `DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md` step 5) exists for
   exactly this: a one-time backfill pass over an already-indexed
   library. Worth running once, dry-run first, right after step 2 is
   settled.

---

## Suggested build order

Phases are ordered by dependency, not by issue number — several issues
share foundations, so building in this order avoids doing the same
groundwork twice:

1. **Turn on and document the classifier flag** (Issue 5) — config +
   one env var, no code changes, arguably the single highest-impact,
   lowest-effort item here. Worth doing first regardless of what order
   the rest lands in, since it's what makes new uploads land in the
   right place going forward, before any of the manual-move UI below
   gets used to clean up the backlog.
2. **Drive connection persistence fix** (Issue 1b) — small, isolated,
   frontend-only, no dependencies. A plain bug fix with no design
   decisions blocking it.
3. **Mandatory Drive-connect modal** (Issue 1a) — now fully specced
   above, decisions settled.
4. **Document selection support** (Issue 2, step 1) — checkbox/click/tag
   badge on doc cards, matching the photo grid. Foundation for both the
   rest of Issue 2 and Issue 4's toolbar working on documents at all.
5. **Backend labels persistence + API** (Issue 3, step 1) — the new
   table(s) and routes. Foundation for the rest of Issue 3 and for
   finishing Issue 2.
6. **Wire the existing tag UI to the new persisted API**, for both photos
   and documents together (Issue 2 step 2 + Issue 3 step 2 — same change,
   one pass).
7. **Labels browse view** (Issue 3, step 3) — the nav list button + label
   detail view, now that labels actually persist.
8. **Selection toolbar: Move** (Issue 4, step 1) — no new backend
   dependency, can actually land any time after the original reclassify
   work (already shipped) — could move earlier in this order if wanted.
9. **Selection toolbar: Delete** (Issue 4, step 2) — needs its own
   decision (Drive-touching or index-only) settled first, then the new
   route(s) plus the toolbar button from step 3 of Issue 4.

## Open questions to settle before or during the relevant phase

- Issue 1a is settled — see its "Decisions (settled)" section above.
  The one loose end there: confirming the `drive.file`-scope privacy
  claim in the modal copy is checked against what actually gets stored
  server-side before that copy ships as real, final text.
- Issue 3: should the new labels API require Drive to be connected (like
  the reclassify routes) or just sign-in (labels are arguably an
  app-level concept, independent of Drive)?
- Issue 4: does Delete remove the item from this app's index only, or
  also delete the underlying file from the tenant's Drive?
- Issue 5: what should the real threshold values end up being, once
  checked against this app's actual photo library rather than the
  classifier module's untouched defaults?
