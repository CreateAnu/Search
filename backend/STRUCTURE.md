# Backend structure

## Migration note (face detection / person clustering removed for v1)

Everything below this note predates this change and still describes
`face_indexer.py`, `cluster.py`, `person_routes.py`, and the rest of the
face-detection stack in several places — left as historical record
rather than rewritten, same as this file already does for the
Chroma/Flask-era notes further down. What actually changed, as of this
removal (see `V1_SCOPE_DECISIONS.md` for the full rationale):

* **`insightface` / `onnxruntime` / `opencv-python` / `scikit-learn`
  dropped from `requirements.txt`**, along with the `libgl1` /
  `libglib2.0-0` apt packages the Dockerfile installed only for
  `opencv-python` to import. This is the single biggest driver of the
  image-size cut described in `V1_SCOPE_DECISIONS.md` §1.
* **Deleted outright**: `services/face_detection.py`,
  `services/face_services.py`, `services/face_index_manager.py`,
  `services/face_index_state.py`, `services/identity_repository.py`,
  `services/clustering.py`, `services/cross_dataset_identity.py`,
  `services/person_service.py`, `controllers/person_controller.py`,
  `routes/person_routes.py`, `scripts/face_indexer.py`,
  `scripts/cluster.py`. `/persons`, `/persons/label`, and
  `/search/person` are now unreachable (404) rather than unlinked from
  the frontend — the underlying `PersonService`/`PersonMatcher` no
  longer exist at all, not just their routes.
* **`DatasetContext`/`DatasetInfo`/`MergeStats`/`DeleteStats`
  (`services/dataset_registry.py` and the sync twin) lost every
  face-shaped field** — no more `face_collection_name`,
  `identities_file`, `face_crops_dir`, `face_index_state_file`,
  `face_count`, `faces_copied`, `persons_copied`. A dataset is now just
  two collections (images, docs), not three.
* **`/thumb /full` only** — `/face-crop` and `MediaService.get_face_crop`
  are gone; `/admin/reindex/faces` is gone too (it was already a
  dangling reference to a `admin_controller.reindex_faces` that had been
  removed but never unwired from `routes/admin_routes.py` — this
  finishes that in-progress cleanup).
* **Text search's person-name matching is gone.** `PersonMatcher` (in
  `services/text_matching.py`) and the cross-dataset face-similarity fan
  out in `controllers/search_controller.py` are both removed —
  `TextSearchResult` no longer carries `matched_person_id(s)` /
  `matched_person_name(s)`. Folder/event and date-range matching, and
  Nomic semantic ranking, are unaffected.
* **`load_dataset.py` is now Nomic image indexing only** — the old
  step 2/3 (InsightFace face indexing, DBSCAN clustering) are gone along
  with `--skip-faces` / `--skip-clustering` / `--dry-run` / `--eps` /
  `--min-samples`. `merge_datasets.py` / `delete_dataset.py` /
  `calibrate_threshold.py` / `doc_indexer.py` all construct
  `DatasetRegistry(...)` without `face_dims=` now.
* **The Chroma migration scripts (`migrate_chroma_to_pg.py`,
  `migrate_flat_chroma_to_pg.py`) skip any old `__faces` /
  `face_embeddings` collection** rather than migrating it — there's no
  Postgres table for face vectors to land in anymore.
* Intentionally NOT touched: this was a full removal, not a
  feature-flag. Per `V1_SCOPE_DECISIONS.md` §3, face detection may come
  back later as an entirely separate, independently-deployed service —
  at that point it gets its own new integration, rather than restoring
  any of the files removed here.

---

## Migration note (Chroma -> local Postgres + pgvector)

Everything below this note (including the "Flask -> FastAPI" note right
under it) predates this migration and still describes Chroma in several
places — left as historical record rather than rewritten, same as that
note already does for the Flask-era tree diagram below it. What actually
changed, as of this migration:

* **`services/vector_store.py` (`ChromaVectorStore`) / `services/sync_vector_store.py`
  (same)** are no longer used anywhere — kept in place, unused, purely as
  a rollback reference. The live adapters are **`services/pg_vector_store.py`**
  (`PGVectorStore` / `PGVectorClient`, async, API-only) and
  **`services/sync_pg_vector_store.py`** (`SyncPGVectorStore` /
  `SyncPGVectorClient`, sync, scripts-only) — both implement the same
  `VectorStore` ABC the Chroma adapters did, so nothing above
  `DatasetRegistry` changed.
* **Plain local Postgres + the `pgvector` extension — deliberately NOT
  pgvectorscale.** pgvectorscale's DiskANN index is a separate Rust/pgrx
  extension that isn't apt-installable and needs either a specific Docker
  image or a from-source build; this deployment runs on an already-local
  Postgres with no Docker involved, so ANN search uses pgvector's own
  built-in `hnsw` index type instead (`>= 0.5.0` required). Functionally
  equivalent for this archive's size (well under 100GB) — DiskANN's real
  advantage is datasets too big to fit in RAM.
* **One Postgres table per former Chroma collection**
  (`{dataset_id}__images` / `__faces` / `__docs`), each with an `hnsw`
  cosine index on `embedding` and a GIN index on the `metadata` JSONB
  column. Created lazily via `PGVectorClient.get_or_create_collection(name,
  dims)` — `dims` is new: Postgres needs the vector column's width at
  `CREATE TABLE` time, where Chroma inferred it from the first `add()`
  call. See `config.py`'s `pg_image_dims` / `pg_face_dims` / `pg_doc_dims`.
* **`CHROMA_HOST` / `CHROMA_PORT` / `CHROMA_SSL` / `SEARCH_CHROMA_PATH`
  -> `PG_DSN` / `PG_POOL_MIN_SIZE` / `PG_POOL_MAX_SIZE`** in `config.py`
  and `.env.example`. `SEARCH_CHROMA_BATCH_SIZE` renamed to the
  engine-neutral `SEARCH_INGEST_BATCH_SIZE` (same meaning, unrelated to
  the swap itself — Chroma's name for it just didn't fit anymore).
* **`run_chroma.sh` / `run_chroma.bat` / `docker-compose.yml` all
  removed** — nothing left to run as a separate server process; Postgres
  is assumed already running locally. `pip install` gained
  `psycopg[binary,pool]`, lost `chromadb`.
* **Existing data is not migrated automatically.** `scripts/migrate_chroma_to_pg.py`
  is a one-time script to run once, against a still-running old Chroma
  server, to bulk-copy every dataset's three collections into the new
  Postgres tables without re-running embedding/face-detection/clustering.
* Every other file's *logic* is unchanged — this was a pure storage-layer
  swap behind the `VectorStore` interface the previous migration already
  built for exactly this purpose (see that migration's own note below:
  "the storage backend ... can be swapped by writing one new adapter,
  with zero changes to the services or routes that use it").

---

## Migration note (Flask -> FastAPI, embedded Chroma -> Chroma server)

Everything below this note describes the structure as of the Flask-based
build. The framework and Chroma client mode have since changed; the
folder layout (routes/ + controllers/ + services/ + middleware/ + utils/

- scripts/) is unchanged on purpose. What's different:

* **Flask -> FastAPI.** `app.py` is now a FastAPI factory with an async
  `lifespan` (see its module docstring for why the Chroma client has to
  be built there and not earlier). Blueprints -> `APIRouter`s; every
  route handler is `async def`. New `dependencies.py` at the root holds
  the `Depends(...)` functions routes use to reach the long-lived
  `DatasetSessionManager` / `MediaService` built in `lifespan` (mirrors
  AGENTS.md Sec.4's `get_chroma_collection(request: Request)` pattern) —
  routers no longer close over `sessions` at creation time.
* **Embedded `PersistentClient` -> standalone Chroma server.** The API
  talks to Chroma over HTTP via `chromadb.AsyncHttpClient`
  (`services/vector_store.py`, now async — every method is a coroutine).
  Start the server with `run_chroma.sh` or `docker compose up chroma`
  before starting the API or running any script.
* **Two of every Chroma-touching thing, split by sync vs. async.** The
  API is fully async; the CLI pipeline in `scripts/` stays synchronous
  per AGENTS.md Sec.2 ("no benefit to making a one-shot batch process
  async"). Where a service is used by _both_ (only `IndexingService`
  and `DocIndexingService` — see their and `scripts/load_dataset.py` /
  `scripts/doc_indexer.py`'s docstrings), the async version stays the
  single implementation and the script wraps its one call in
  `asyncio.run(...)` with a short-lived `AsyncHttpClient` of its own.
  Everything else in `scripts/` (`face_indexer.py`, `cluster.py`,
  `merge_datasets.py`, `delete_dataset.py`, `calibrate_threshold.py`) is
  unchanged except swapping `PersistentClient` for a synchronous
  `HttpClient` pointed at the same server.
  - `services/vector_store.py` / `services/dataset_registry.py` — async,
    API-only.
  - `services/sync_vector_store.py` / `services/sync_dataset_registry.py`
    — sync, scripts-only. Same interface, same logic, no event loop.
* **`config.py`** is now `pydantic-settings` (`Settings`, aliased as
  `Config.from_env()` for every existing call site) instead of a plain
  dataclass, per AGENTS.md Sec.7. Adds `CHROMA_HOST` / `CHROMA_PORT` /
  `CHROMA_SSL` (intentionally not `SEARCH_`-prefixed).
* Root-level request/response shapes, route paths, and JSON bodies are
  all unchanged — the frontend needed no changes for this migration.

---

```
backend/
├── server.py                  Entry point — CLI args, builds services, starts Flask
├── app.py                     Flask factory: CORS, error handlers, blueprint registration only
├── config.py                  Env-driven Config dataclass
├── models.py                  Shared response schemas (ImageHit, DocHit, PersonSummary, ...)
├── requirements.txt
│
├── routes/                    Blueprints — URL + HTTP method declarations only, no logic
│   ├── status_routes.py         /status /folders /cleanup/stale
│   ├── dataset_routes.py        /datasets /datasets/active /datasets/merge
│   ├── index_routes.py          /index /index/all
│   ├── search_routes.py         /search/text /search/image /search/doc /search/person
│   ├── person_routes.py         /persons /persons/label
│   └── media_routes.py          /thumb /full /face-crop
│
├── controllers/                Thin: parse request -> call a service -> return a dict
│   ├── request_helpers.py       shared dataset_id resolution (json/args/form)
│   ├── status_controller.py
│   ├── dataset_controller.py
│   ├── index_controller.py
│   ├── search_controller.py
│   ├── person_controller.py
│   └── media_controller.py
│
├── services/                   Real domain logic — the actual "clip_search" package
│   ├── vector_store.py            VectorStore / ChromaVectorStore
│   ├── embedding_providers.py     CLIP + Nomic/Ollama embedding providers
│   ├── text_matching.py           EventMatcher, PersonMatcher, extract_year
│   ├── hit_helpers.py             shared ImageHit-building helpers (new — see below)
│   ├── indexing_service.py        IndexingService              (split out of services.py)
│   ├── image_search_service.py    ImageSearchService            (split out of services.py)
│   ├── person_service.py          PersonService                 (split out of services.py)
│   ├── doc_search_service.py      DocSearchService               (split out of services.py)
│   ├── doc_indexing_service.py    DocIndexingService             (NEW — see below)
│   ├── media_service.py           MediaService                  (split out of services.py)
│   ├── face_detection.py          InsightFaceDetector, FaceCropWriter
│   ├── face_index_state.py        FaceIndexStateRepository
│   ├── face_services.py           FaceIndexingService, FaceClusteringService
│   ├── identity_repository.py     PersonIdentityRepository
│   ├── clustering.py              DBSCANClusteringAlgorithm
│   ├── dataset_registry.py        DatasetRegistry, DatasetContext, merge()
│   └── dataset_session.py         DatasetSessionManager (per-dataset service bundle cache)
│
├── middleware/
│   ├── cors.py                    permissive local-dev CORS (extracted from app.py)
│   └── error_handler.py           custom exceptions -> JSON error responses
│
├── utils/
│   └── exceptions.py               ValidationError, NotFoundError, etc.
│
└── scripts/                       Operational CLI entry points — NOT part of the Flask app
    ├── load_dataset.py             one-command: index -> face-index -> cluster
    ├── face_indexer.py             InsightFace face detection + embedding
    ├── doc_indexer.py              PDF/DOCX/TXT/MD extraction + chunk embedding (NEW)
    ├── cluster.py                  DBSCAN face clustering
    └── merge_datasets.py           combine datasets without re-embedding
```

## Doc search was search-only — indexing + viewing were missing (added)

`DocSearchService` only ever _queried_ the `doc_embeddings` collection —
nothing in the original codebase populated it, despite two error messages
telling the caller to "run doc_indexer.py first" (a script that did not
exist). There was also no way to actually _view_ a PDF/DOCX once doc
search found it — `MediaService` only handled images (thumb/full/face-crop).
Both gaps are closed now:

- **`services/doc_indexing_service.py`** — `DocIndexingService.index_folder()`
  / `.index_all_subfolders()`, mirroring `IndexingService`'s shape. Extracts
  text from `.pdf` (pypdf), `.docx` (python-docx, including table cells),
  `.txt`, `.md`; splits it into overlapping word-boundary-safe chunks
  (`SEARCH_DOC_CHUNK_SIZE` / `SEARCH_DOC_CHUNK_OVERLAP`, default
  1200/200 chars); embeds each chunk and writes it to the doc store with
  the same metadata shape `DocSearchService` already reads
  (`file_id`, `filename`, `filepath`, `folder_name`, `year`, `doc_type`,
  `chunk_idx`, `chunk_total`, `chunk_text`). One input file → many chunk
  records; already-indexed files (matched by `file_id`) are skipped.
  Exposed as `POST /index/doc` (single folder) and `POST /index/doc/all`
  (all subfolders of a root), same pattern as `/index` and `/index/all`.
  Also runnable standalone via `scripts/doc_indexer.py --all "..."`.

- **`TextEmbeddingProvider.embed_document()`** (`embedding_providers.py`) —
  Nomic uses different instruction prefixes for queries
  (`"search_query: "`) vs. indexed documents (`"search_document: "`);
  reusing `embed_text` (query-side) for indexing would silently hurt
  retrieval quality. `embed_document` is the document-side counterpart,
  used only by `DocIndexingService`.

- **`MediaService.get_document()`** — new, exposed as `POST /doc/view`.
  Returns a PDF/TXT/MD as a base64 `data:` URI the frontend can drop
  straight into an `<iframe>`/`<embed>` for inline viewing. DOCX has no
  native browser renderer, so it's returned with `viewable_inline: false`
  plus an extracted `text_preview` (the frontend should offer it as a
  download and/or show the preview instead of trying to embed it).

## What changed vs. the original plan

1. **`services.py` was one 430-line file holding five unrelated service
   classes** (`IndexingService`, `ImageSearchService`, `PersonService`,
   `DocSearchService`, `MediaService`). Split each into its own file, one
   class per file, matching the granularity everything else in the
   package already had.

2. **`app.py` had zero controllers or routes — every route handler was
   inline** inside `create_app()`, doing request parsing, dataset
   resolution, and service calls all in the same function. That's now
   genuinely split three ways: `routes/` (Flask wiring), `controllers/`
   (parse -> call service -> return dict), `services/` (the logic).

3. **`/index` and `/index/all` weren't in the original route grouping** —
   added `index_routes.py` / `index_controller.py` for them rather than
   folding indexing into `dataset_routes.py`, since indexing is a
   distinct concern from dataset lifecycle (create/switch/merge).

4. **Media routes (`/thumb /full /face-crop`) were folded into
   `status_routes.py` in the original plan** — split into their own
   `media_routes.py` / `media_controller.py` instead, since they're
   dataset-agnostic (operate on raw filepaths) while status routes are
   dataset-scoped. Keeping them together would have meant a route file
   with two different mental models.

5. **CORS handling and error handlers were both inline in `app.py`.**
   Split into `middleware/cors.py` and `middleware/error_handler.py` —
   the plan only called out the error-handler piece, but CORS is the
   same kind of cross-cutting concern and `app.py` reads much thinner
   with both gone.

6. **Five standalone CLI scripts weren't accounted for at all**:
   `server.py`, `load_dataset.py`, `face_indexer.py`, `cluster.py`, and
   `merge_datasets.py` are all `argparse` + wiring, no route involved.
   `server.py` stays at root since it's the actual app entry point; the
   other four moved into a new `scripts/` folder so it's obvious at a
   glance which files are "run this by hand for a maintenance task" vs.
   "this is the running service." Each one still works exactly as
   before — same flags, same behavior — just repoint imports at the new
   `services.*` / `utils.*` paths.

7. **`request_helpers.py` and `hit_helpers.py` are new, small shared
   modules** — the old `services.py` had three module-level `_`-prefixed
   helper functions used by multiple classes, and `app.py` had two
   `_dataset_id_from_*` helpers used by nearly every route. Both were
   pulled into their own module rather than either duplicated per-file
   or left in a bag with unrelated logic.

## Import convention

Everything imports with the package name as the prefix (e.g.
`from services.vector_store import VectorStore`,
`from utils.exceptions import ValidationError`) rather than relative
imports, so it reads the same whether you're in `routes/`, `services/`,
or `scripts/`. This only works if `backend/` itself is on `sys.path`,
which happens automatically when you run a script directly from that
folder (`python server.py`). The four scripts in `scripts/` insert the
parent directory onto `sys.path` themselves at the top of the file, so
`python scripts/load_dataset.py ...` still works unchanged from
wherever you run it.

## Verified

- Every file syntax-checks (`py_compile`).
- The full import graph resolves cleanly (CLIP/InsightFace/torch were
  stubbed for this check only — they're real, heavy ML deps not needed
  to prove the wiring is correct).
- `create_app()` boots with fake services and all 19 original routes
  respond with identical shapes/status codes to the old `app.py`.
