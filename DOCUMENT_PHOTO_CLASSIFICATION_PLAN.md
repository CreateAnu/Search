# Document-Photo Auto-Classification — Build Plan

**Goal:** when someone uploads an image file that's actually a photo of a
document (a homework page, a printed letter, a form — a human would
immediately call it "a document," even though it's stored as a `.jpg`),
the system should detect that automatically and route it into Documents
instead of (or in addition to) the photo library.

This does **not** overlap with the existing `_looks_like_a_real_image` /
`_looks_like_a_real_document` checks in `controllers/admin_controller.py`
— those only verify a file's bytes match its claimed extension (a real
JPEG header, a real `%PDF-` header). This plan adds a new, separate
*content* classifier: not "is this a valid image," but "is this image a
picture of a page of text."

---

## Status

| Step | Status |
|---|---|
| 1. Classifier | ✅ Built — `services/document_photo_classifier.py` |
| 2. Move mechanics (photo → document) | ✅ Built — `services/document_photo_router.py`'s `convert()` |
| 2. Move mechanics (document → photo) | ✅ Built — `services/document_photo_router.py`'s `revert_to_photo()` |
| 3. Two new admin endpoints | ✅ Built — `POST /admin/images/reclassify`, `POST /admin/documents/reclassify` (see note below on the URL shape) |
| 4. Wired into all three ingest paths | ✅ Built — one change to `services/indexing_service.py`'s `index_folder`, since all three named paths already funnel through it |
| 5. One-time backfill script | ✅ Built — `scripts/reclassify_photo_library.py --dry-run` |
| 6. Frontend toggle | ⛔ **Deliberately skipped** — deprioritized; revisit later |

Off by default: `SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED=false` (see
`.env.example`). Also requires `SEARCH_OCR_ENABLED=true` to actually
move anything — without it, a classified photo's synthetic PDF has no
extractable text and the photo is silently left as a photo (see
`DocumentPhotoRouter.convert`'s docstring). The two admin endpoints
work regardless of that flag — a manual reclassify is always available,
whether or not automatic classification at ingest is turned on.

Endpoint URL shape deviates from this doc's original sketch:
`POST /admin/images/{file_id}/reclassify` isn't viable as written,
since `file_id` is always `folder_name/filename` and so always
contains a `/` a URL path segment can't carry (same reason every other
file_id-bearing endpoint in this codebase already puts it in the body
instead — see routes/media_routes.py's `/doc/view`). Built instead as
`POST /admin/images/reclassify` / `POST /admin/documents/reclassify`,
body `{"dataset_id"?: str, "file_id": str}`.

Reachable only via direct API calls right now — no UI button exists
(step 6).

---

## Decisions already made

| Question | Decision |
|---|---|
| What happens to a photo once classified as a document? | **Moved** — it's removed from the image library and only appears in Documents. Not dual-indexed. |
| Where does classification run? | **Everywhere**: new uploads, Google Drive import, *and* a one-time backfill over the existing photo library. |
| How are uncertain/borderline cases handled? | **Every item gets a manual toggle**, not just borderline ones — you can flip any item between Photos and Documents at any time, in case the auto-classifier gets it wrong. |

The manual-toggle decision has one direct consequence: a reclassified
document needs to remember it *came from* a photo, so the toggle can
also work in reverse. A PDF someone uploaded directly can't sensibly
become "a photo," so the reverse toggle only appears on documents whose
origin was an image.

---

## Current architecture (for context — nothing below has changed yet)

- **Images** and **documents** are two entirely separate pipelines, split
  purely by file extension:
  - `services/indexing_service.py` — `VALID_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")`
  - `services/doc_indexing_service.py` — `VALID_DOC_EXTENSIONS = (".pdf", ".docx", ".txt", ".md")`
- Each pipeline has its own **vector store** (Chroma, via the `VectorStore`
  ABC in `services/vector_store.py`) and its own **catalog** — a small
  JSON file per dataset (`services/catalog.py`'s `RecordCatalog`:
  `image_catalog.json`, `doc_catalog.json`) that mirrors just the
  fields needed for "list this folder" / "look up this file" without a
  full Chroma scan.
- Three places currently sort an uploaded/imported file into one
  pipeline or the other by extension alone:
  - `controllers/admin_controller.py` — `upload_images` / `upload_documents`
  - `controllers/drive_import_controller.py` — Drive import
  - `services/indexing_service.py` — `index_folder` (bulk local-folder scan)
- OCR already exists as of a previous change (`services/ocr_provider.py`):
  `OcrProvider` ABC, `RapidOcrProvider` (default, free/offline, via
  RapidOCR/ONNXRuntime — replaced the original tesseract-based provider
  2026-08 for better accuracy on skewed/low-quality photos, at the cost
  of a larger dependency footprint; see that class's docstring),
  `GoogleVisionOcrProvider` (opt-in, hosted), `create_ocr_provider()`
  factory. Wired into `DocIndexingService`'s PDF text extraction as a
  fallback for scanned/image-only PDFs.

---

## The plan

### 1. The classifier — `services/document_photo_classifier.py` (new) ✅ Built

Reuses RapidOCR (already a dependency, via `services/ocr_provider.py`'s
`RapidOcrProvider`) directly on the raw uploaded image — no new ML
model, no new API, no new cost.

- Calls RapidOCR's own text-detection + recognition pass, which returns
  per-region recognized text *and* a confidence score per region (see
  `services/document_photo_classifier.py`'s `classify_document_photo`,
  which splits each region's text into words and treats a region's
  confidence as applying to each of its words — the closest analogue to
  the old pytesseract-based version's true per-word confidence).
- A real document photo returns many words at high confidence; a photo
  of a person, pet, or landscape returns little or garbled text.
- Two new config thresholds decide the cutoff:
  - `SEARCH_DOC_PHOTO_MIN_WORDS` — minimum recognized word count
  - `SEARCH_DOC_PHOTO_MIN_CONFIDENCE` — minimum average word confidence
- Returns a small dataclass (`DocumentPhotoResult`: `is_document`,
  `word_count`, `avg_confidence`, `text`), not just a bare bool — see
  its own docstring for why. `looks_like_document_photo(image_bytes) ->
  bool` also exists as a convenience wrapper for a caller that only
  wants the yes/no answer.

### 2. Move mechanics ✅ Built, both directions

Reclassifying a file (either direction) means:

- **Photo → Document:** wrap the image into a synthetic 1-page PDF using
  PyMuPDF (`page.insert_image` — already a dependency from the OCR work),
  run it through the same text-extraction path a real uploaded PDF gets
  (OCR fallback → chunk → embed), add it to `doc_catalog.json` and the
  doc vector store, then delete the original record from
  `image_catalog.json` and the image vector store. Built as
  `services/document_photo_router.py`'s `DocumentPhotoRouter.convert()`.
- The original image bytes are kept alongside the synthetic PDF (not
  discarded) — resolved: neither the original image's Drive file nor
  its local file is ever deleted by `convert()`, in either the ingest-
  routing case (the image was never indexed as a photo, so there's
  nothing to remove) or the backfill-script/admin-endpoint case (only
  the *indexing* record is removed; the underlying file is left alone).
  The doc catalog record gets `source_type: "photo"` and a
  `source_image` snapshot of the original photo's own catalog record,
  which is exactly what `revert_to_photo` below reads back.
- **Document → Photo:** built as `DocumentPhotoRouter.revert_to_photo()`.
  Only permitted when `source_type == "photo"` (raises `ValidationError`
  otherwise — a real uploaded PDF has no original photo to revert to).
  Re-fetches the original image's bytes from wherever `source_image
  ["filepath"]` still points (Drive or local disk — never deleted by
  `convert`), re-embeds them (the image's old embedding was deleted
  along with its vector-store record, so this is a real re-embed, not a
  cache hit), restores the image record under its original `file_id`,
  deletes the doc record, and best-effort deletes the synthetic PDF's
  stored bytes (this app created that file solely to carry OCR text, so
  it has no purpose once the doc record referencing it is gone).

### 3. Two new admin endpoints ✅ Built

- `POST /admin/images/reclassify` — Photo → Document
- `POST /admin/documents/reclassify` — Document → Photo
  (rejects with a clear error if `source_type != "photo"`)

Body for both: `{"dataset_id"?: str, "file_id": str}`. Deviates from
this doc's original URL sketch (`POST /admin/images/{file_id}/reclassify`)
— see the Status section above for why. Neither endpoint checks the
classifier's own word-count/confidence thresholds first: calling this
endpoint is itself the override, for exactly the cases the automatic
classifier (step 4) gets wrong in either direction.

Built in `controllers/admin_controller.py` (`reclassify_photo_to_document`,
`reclassify_document_to_photo`) and `routes/admin_routes.py`, following
the existing conventions of `sync_with_drive`/`calibrate_threshold` in
those same files — admin-role-gated, `dataset_id` optional (falls back
to the active dataset), `ValidationError` → 400, `NotFoundError` → 404
via the app's global exception handler.


### 4. Auto-classification wired into all three ingest paths ✅ Built

- `controllers/admin_controller.py` — `upload_images`
- `controllers/drive_import_controller.py` — Drive import
- `services/indexing_service.py` — `index_folder`

All three currently sort a file into image-vs-doc purely by extension;
this adds the content check on the image branch specifically (documents
uploaded directly as `.pdf`/`.docx`/etc. are unaffected).

Built as a single change to `index_folder` rather than three separate
ones: both controllers already call into `index_folder` under the hood
(`upload_images` and Drive import both go through
`controllers/index_controller.py`'s `index_folder`, which calls
`IndexingService.index_folder`), so wiring the classification check
into that one method covers all three call sites at once. A dataset's
`DocumentPhotoRouter` (services/document_photo_router.py) is threaded
into its `IndexingService` in `services/dataset_session.py`'s
`get_or_build`, only when `config.doc_photo_classification_enabled` is
true — `None` otherwise, which is a no-op identical to pre-classification
behavior. Off by default (`SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED`, see
`.env.example`) since this changes ingest behavior for an existing
deployment, unlike the classifier/mover code themselves.

### 5. One-time backfill script — `scripts/reclassify_photo_library.py` (new) ✅ Built

Mirrors the shape of `scripts/doc_indexer.py`. Walks the existing
`image_catalog.json`, runs the classifier against everything already
indexed, and moves whatever clears the threshold. Since this is the one
step that touches an existing, already-indexed library:

- Ships with a `--dry-run` flag that reports what *would* move without
  actually moving anything, so the thresholds can be sanity-checked
  against real data first.

### 6. Frontend toggle ⛔ Deliberately skipped

A "Move to Documents" / "Move to Photos" action on each item's card:

- `frontend/features/albums` — photo grid, "Move to Documents" action
- `frontend/features/documents` — document list, "Move to Photos" action
  (only rendered when the record's `source_type == "photo"`)

Deprioritized — revisit later. The two backend endpoints from step 3
exist and are directly callable (`curl`/Postman/etc.) in the meantime;
`albums.js`/`documents.js` also have no admin-auth token available to
them at all today (only `admin.html`/`admin-page.js` does, via
`providers/admin-provider.js`), so wiring this into those two grids as
originally sketched would need new auth plumbing there first, on top
of the UI itself. A same-shape addition to `admin.html`'s existing
"Sync with Drive"-style card (file_id input + two buttons) is the more
likely fit whenever this gets built — noted here for whoever picks it
up.

---

## Suggested build order

1. ✅ Classifier + move mechanics, both directions (steps 1-2) —
   validated against real OCR output before touching any ingest path.
2. ✅ Manual-toggle endpoints (step 3).
3. ✅ Wire auto-classification into the three ingest paths (step 4).
4. ✅ Backfill script with `--dry-run` (step 5).
5. ⛔ Frontend toggle (step 6) — skipped, see that section above.

## Open / not yet decided

- Exact confidence-score threshold values for
  `SEARCH_DOC_PHOTO_MIN_WORDS` / `SEARCH_DOC_PHOTO_MIN_CONFIDENCE` —
  defaults (12 words / 60% avg confidence) carried over from the
  original tesseract-era numbers unchanged; still need tuning against
  real example photos, ideally via `--dry-run` on a real library.
- The frontend toggle (step 6) — not built; see that section above for
  where it likely belongs.
- Frontend visual treatment of the toggle (icon vs. text button, confirm
  dialog or one-click, etc.) — not decided; moot until steps 3/6 exist.