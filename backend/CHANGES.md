# Backend bug-fix patch — apply on top of your existing FastAPI backend

Extract this over your project root (paths match: `services/…`, `scripts/…`,
`app.py`, `requirements.txt`, `pyproject.toml`). No folder restructuring —
`routes/`, `controllers/`, `services/`, `middleware/` are untouched.

## 1. Delete these files (still present, now unused/stale/broken)

- `path.py` — debug scratch script; now actually broken (`config.chroma_path`
  no longer exists, it's `chroma_data_dir`).
- `pdf-diag.html` — standalone diagnostic page.
- `pexels-bossistudio-7339312.jpg` — stray 6.4MB stock photo.
- `doc-viewer.js` — frontend file, doesn't belong in the backend.
- `load_dataset.py` (repo root) — byte-for-byte duplicate of
  `scripts/load_dataset.py`. **It is now also broken**: it still calls
  `IndexingService(image_store, embedding_provider)` with the old
  constructor signature (see fix #3 below) and will raise `TypeError` if
  run. Use `scripts/load_dataset.py`.
- `calibrate.py` (repo root) — superseded by `scripts/calibrate_threshold.py`
  - `services/threshold_calibration.py`.

## 2. Bug fixes

**Event-loop-blocking embedding calls (the important one)** —
`services/image_search_service.py`, `services/doc_search_service.py`:
every embedding call was bare inside `async def`, stalling the whole
server for every concurrent request during a CLIP/Nomic inference call on
`/search/text`, `/search/image`, `/search/doc`. Now wrapped in
`run_in_threadpool`.

**Full-collection scans on every request** —
`services/text_matching.py` (`EventMatcher`, `DocNameMatcher`),
`services/album_service.py`, `services/doc_library_service.py`: these ran
an unscoped `store.get()` (fetch every record) on every text/doc search
and every album/document-library page load. New `services/catalog.py`
adds a small incrementally-updated JSON index per dataset
(`image_catalog.json` / `doc_catalog.json`); these four now read from it
instead. Datasets indexed before this fix self-heal automatically — each
class does a one-time fallback scan only if the catalog file doesn't
exist yet, then persists it, so nothing needs re-indexing.

**One-at-a-time embedding instead of batching** —
`services/indexing_service.py` (images), `services/doc_indexing_service.py`
(doc chunks): both embedded and wrote one record at a time. Now batch
(new `embed_image_files`/`embed_documents` methods on
`services/embedding_providers.py`), with a one-at-a-time fallback _within_
a batch if the batch embed call fails, so one corrupt file doesn't sink
the rest of its batch. Batch size comes from `SEARCH_CHROMA_BATCH_SIZE`
(already in your `.env`/config), threaded through
`app.py` → `services/dataset_session.py` → both indexing services.

**`add()` instead of `upsert()` for ingestion** —
`services/vector_store.py`, `services/sync_vector_store.py`: added
`upsert()` to the interface. Image indexing, doc indexing, and face
indexing (`services/face_services.py`) now all upsert, so re-running
indexing after a partial failure is a safe no-op/update instead of an
error.

**Merge didn't carry catalogs** — `services/dataset_registry.py` and
`services/sync_dataset_registry.py`'s `merge()` now also copy each source
dataset's catalog into the target (best-effort — if a source predates
this fix, the target's own backfill covers it), and `_copy_collection`
was switched from `add()` to `upsert()` too.

## 3. Constructor signature changes (only matters if you construct these directly elsewhere)

- `IndexingService(store, embedder, catalog, batch_size=64)` — was `(store, embedder)`
- `DocIndexingService(store, embedder, catalog, chunk_size, chunk_overlap, batch_size=64)` — was `(store, embedder, chunk_size, chunk_overlap)`
- `EventMatcher(store, catalog)` — was `(store)`
- `DocNameMatcher(store, catalog)` — was `(store)`
- `AlbumService(store, catalog, dataset_id)` — was `(store, dataset_id)`
- `DocLibraryService(store, catalog, dataset_id)` — was `(store, dataset_id)`
- `DatasetContext` gained `image_catalog_file` / `doc_catalog_file` fields
- `DatasetSessionManager.__init__` gained `chroma_batch_size` param

All call sites in the app itself (`app.py`, `services/dataset_session.py`,
`scripts/load_dataset.py`, `scripts/doc_indexer.py`) are already updated
in this patch.

## Not changed (deliberately out of scope per your last message)

- Folder structure (`routes/controllers/services` kept as-is)
- `/thumb`, `/full`, `/face-crop` still POST + base64-in-JSON — flagged
  in review as a breaking frontend-contract change, left alone until you
  want to coordinate it with the frontend work
- No test suite added
