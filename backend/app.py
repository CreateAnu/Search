"""FastAPI application factory + lifespan.

Everything route-specific lives in routes/ + controllers/; this file's
job is building the FastAPI app, wiring in middleware/routers, and — via
`lifespan` — constructing the objects that need an active event loop
(the Chroma client chief among them) exactly once at startup.

Why the async wiring lives in `lifespan` and not in a plain function
called before Uvicorn starts: `psycopg_pool.AsyncConnectionPool` (and the
connections it opens) is bound to whichever event loop is running when
it's opened. Uvicorn creates and owns its own loop: opening the pool
*before* calling `uvicorn.run()` (e.g. via a separate `asyncio.run(...)`
in server.py) would bind it to a loop that's already closed by the time a
request actually arrives, and every route would fail. `lifespan` runs
inside Uvicorn's own loop, so this is the one correct place to build it —
see AGENTS.md Sec.4.
"""
from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from fastapi import FastAPI

from config import Settings
from middleware.cors import register_cors
from middleware.error_handler import register_error_handlers, register_unhandled_error_middleware
from middleware.rate_limit import register_rate_limit
from middleware.request_logging import register_request_logging
from middleware.security_headers import register_security_headers
from routes import (
    album_routes,
    dataset_routes,
    document_routes,
    drive_auth_routes,
    description_routes,
    drive_import_routes,
    guest_routes,
    index_routes,
    media_routes,
    search_routes,
    signin_routes,
    status_routes,
    tenancy_routes,
    tenant_storage_routes,
)
from services.dataset_registry import DatasetRegistry
from services.dataset_session import DatasetSessionManager
from services.drive_credentials_store import DriveCredentialsStore
from services.drive_storage import DriveStorage
from services.embedding_providers import create_embedding_provider
from services.ocr_provider import create_ocr_provider
from services.cloudflare_vision import create_vision_client
from services.description_service import DescribeJobStore, DescriptionService
from services.description_store import DescriptionStore
from services.import_jobs import ImportJobStore
from services.media_service import MediaService
from services.relevance import RelevanceCutoff
from services.labels_store import LabelsStore
from services.pg_vector_store import PGVectorClient
from services.tenancy.tenancy_store import TenancyStore

logger = logging.getLogger("startup")


@dataclass
class StartupOptions:
    """CLI-driven startup behavior (see server.py's argparse), read once by
    `lifespan` when the app boots — a brand-new dataset to activate, an
    initial folder/root to auto-index, etc."""

    dataset: Optional[str] = None
    datasets: Optional[str] = None
    folder: str = ""
    all: str = ""


@asynccontextmanager
async def lifespan(app: FastAPI):
    config: Settings = app.state.config
    options: StartupOptions = app.state.startup_options

    try:
        pg_client = await PGVectorClient.connect(
            config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
            max_idle=config.pg_pool_max_idle_seconds,
        )
    except Exception as exc:
        # PG_DSN embeds the password ("never logged" — see config.py's module
        # docstring) — redact it before it ends up in a raised exception /
        # traceback / log line.
        redacted_dsn = re.sub(r"://([^:]+):[^@]+@", r"://\1:***@", config.pg_dsn)
        raise RuntimeError(
            f"Could not reach Postgres at the configured PG_DSN ({redacted_dsn!r}). "
            f"Make sure your local Postgres server is running and that PG_DSN in .env "
            f"points at it (user/db need permission to CREATE EXTENSION and CREATE "
            f"TABLE), then re-run this command. See AGENTS.md Sec.1/Sec.4."
        ) from exc
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims,
    )

    # SEARCH_EMBEDDING_BACKEND decides local (sentence-transformers) vs.
    # hosted (Nomic Atlas Embedding API) — see create_embedding_provider().
    embedding_provider = create_embedding_provider(config)

    # SEARCH_OCR_ENABLED decides whether scanned/image-only PDFs get an
    # OCR fallback during doc indexing — see create_ocr_provider(). None
    # (the default) when it isn't configured; every dataset's
    # DocIndexingService just skips the fallback in that case.
    ocr_provider = create_ocr_provider(config)
    if ocr_provider is not None:
        logger.info("OCR fallback enabled (Google Cloud Vision) for scanned/image-only PDFs")

    # Built *before* `sessions` now (used to be after) — DatasetSessionManager
    # threads this down to each dataset's DocumentPhotoRouter (see
    # services/dataset_session.py's get_or_build) so it can re-fetch a
    # Drive-backed original photo's bytes for revert_to_photo; reordering
    # has no other effect since nothing between here and the old
    # construction point used `sessions` or `drive_storage` yet.
    drive_storage: Optional[DriveStorage] = None
    if config.drive_configured:
        from config import _resolve_path
        drive_storage = DriveStorage(
            token_file=_resolve_path(config.google_oauth_token_file),
            root_folder_id=config.google_drive_root_folder_id,
        )
        logger.info("Google Drive storage configured — new admin uploads will store to Drive")
    else:
        logger.info(
            "GOOGLE_OAUTH_TOKEN_FILE/GOOGLE_DRIVE_ROOT_FOLDER_ID not set — "
            "POST /admin/upload/images will return an error until both are configured "
            "(run scripts/drive_auth_setup.py once to create the token file)"
        )

    if config.doc_photo_classification_enabled:
        logger.info(
            "document-photo auto-classification enabled — an uploaded/imported photo that "
            "looks like a picture of a document is routed into Documents instead "
            "(SEARCH_DOC_PHOTO_MIN_WORDS=%d, SEARCH_DOC_PHOTO_MIN_CONFIDENCE=%.0f)",
            config.doc_photo_min_words, config.doc_photo_min_confidence,
        )
        # No SEARCH_OCR_ENABLED dependency to flag here any more: both
        # classification and conversion run RapidOCR directly on the raw
        # image (services/document_photo_classifier.py) rather than the
        # SEARCH_OCR_ENABLED-gated OCR fallback a real uploaded PDF uses
        # — see DocumentPhotoRouter.convert's docstring
        # (DRIVE_LABELS_SELECTION_PLAN.md Issue 6).

    sessions = DatasetSessionManager(
        registry, embedding_provider,
        config.max_n_results, config.default_doc_similarity_threshold,
        default_dataset_id=config.default_dataset_id,
        default_image_threshold=config.default_image_similarity_threshold,
        image_cutoff=RelevanceCutoff(config.image_relevance_band, config.image_max_distance, config.search_exact_only),
        doc_cutoff=RelevanceCutoff(config.doc_relevance_band, config.doc_max_distance, config.search_exact_only),
        doc_chunk_size=config.doc_chunk_size,
        doc_chunk_overlap=config.doc_chunk_overlap,
        ingest_batch_size=config.ingest_batch_size,
        ocr_provider=ocr_provider,
        ocr_min_chars_per_page=config.ocr_min_chars_per_page,
        drive_storage=drive_storage,
        doc_photo_classification_enabled=config.doc_photo_classification_enabled,
        doc_photo_min_words=config.doc_photo_min_words,
        doc_photo_min_confidence=config.doc_photo_min_confidence,
    )

    # Multi-tenant Drive (routes/drive_auth_routes.py) — independent of
    # the single-tenant drive_configured flag above; the two features
    # can be configured separately, or not at all. See
    # config.Settings.multi_tenant_drive_configured and
    # V1_SCOPE_DECISIONS.md §2 / V2_MULTI_TENANCY_PLAN.md.
    drive_credentials_store: Optional[DriveCredentialsStore] = None
    if config.multi_tenant_drive_configured:
        drive_credentials_store = DriveCredentialsStore(pg_client.pool, config.drive_credentials_encryption_key)
        await drive_credentials_store.ensure_table()
        logger.info("multi-tenant Drive configured — GET /auth/google/login is available")
    else:
        logger.info(
            "GOOGLE_OAUTH_WEB_CLIENT_ID/SECRET/REDIRECT_URI, DRIVE_SESSION_TOKEN_SECRET, "
            "and/or DRIVE_CREDENTIALS_ENCRYPTION_KEY not set — /auth/google/* routes will return 503 "
            "until all are configured"
        )

    # Sign-in / multi-tenancy foundation (routes/signin_routes.py,
    # routes/tenancy_routes.py) — independent of both Drive flags above;
    # a deployment can have any combination of single-tenant Drive,
    # multi-tenant Drive, and sign-in configured or not. See
    # config.Settings.signin_configured and V2_MULTI_TENANCY_PLAN.md.
    tenancy_store: Optional[TenancyStore] = None
    if config.signin_configured:
        # Reuses the same Fernet encryption key as multi-tenant Drive
        # (see services/tenancy/tenancy_store.py's __init__ docstring) —
        # drive_connections (Step 5) is what user_drive_credentials
        # becomes, not a new secret category. Sign-in itself never
        # encrypts anything (users/tenants/tenant_members hold no
        # credentials), but ensure_tables() creates all four tables
        # up front so Step 5 doesn't need its own migration pass later.
        tenancy_store = TenancyStore(pg_client.pool, config.drive_credentials_encryption_key)
        await tenancy_store.ensure_tables()
        logger.info("sign-in configured — GET /auth/signin/login is available")
    else:
        logger.info(
            "GOOGLE_OAUTH_WEB_CLIENT_ID/SECRET, GOOGLE_OAUTH_SIGNIN_REDIRECT_URI, "
            "and/or TENANT_SESSION_TOKEN_SECRET not set — /auth/signin/* and /tenancy/* "
            "routes will return 503 until all are configured"
        )

    # Labels (DRIVE_LABELS_SELECTION_PLAN.md Issue 3) — persists what
    # selection-provider.js's TagStore used to keep only in an in-memory
    # Map. Built right after tenancy_store above and gated on the same
    # config.signin_configured flag: labels.tenant_id references the
    # tenants table tenancy_store.ensure_tables() just created, and
    # labels require sign-in only (not a connected Drive) — see
    # services/labels_store.py's own module docstring for that decision.
    labels_store: Optional[LabelsStore] = None
    if config.signin_configured:
        labels_store = LabelsStore(pg_client.pool)
        await labels_store.ensure_tables()

    # Auto description (services/description_service.py) — a per-tenant
    # on/off switch and a shared daily counter, so it too needs the tenants
    # table and is gated on the same flag. The Cloudflare client is None
    # until CF_ACCOUNT_ID/CF_API_TOKEN are both set; the routes report
    # "not configured" in that case rather than the app failing to start.
    description_service: Optional[DescriptionService] = None
    if config.signin_configured:
        description_store = DescriptionStore(pg_client.pool)
        await description_store.ensure_tables()
        description_service = DescriptionService(
            config, embedding_provider, create_vision_client(config), description_store,
        )
        logger.info(
            "auto description %s", "configured" if config.describe_configured else "not configured (CF_* unset)",
        )

    media_service = MediaService(
        config.thumb_max_px, config.full_image_max_px,
        drive_storage=drive_storage,
        original_max_bytes=config.original_max_mb * 1024 * 1024,
        original_max_px=config.original_max_px,
        thumb_cache_bytes=config.thumb_cache_mb * 1024 * 1024,
    )

    if options.datasets:
        requested_ids = [d.strip() for d in options.datasets.split(",") if d.strip()]
    elif options.dataset:
        requested_ids = [options.dataset]
    else:
        # Default behavior: load every dataset that already exists on disk,
        # so the frontend comes up with all of them active out of the box
        # instead of just the single configured default. Falls back to the
        # configured default only for a brand-new install with no datasets yet.
        existing = await sessions.list_datasets()
        requested_ids = [d.dataset_id for d in existing] or [config.default_dataset_id]

    bundles = await sessions.set_active_datasets(requested_ids)
    active_dataset_id = sessions.active_dataset_id  # first of the active set — used below for indexing
    for bundle in bundles:
        status = await bundle.status()
        logger.info(
            "dataset active", extra={"dataset_id": status["dataset_id"], "image_count": status["count"]},
        )

    bundle = await sessions.get_or_build(active_dataset_id)
    if options.all:
        root = Path(options.all)
        if root.is_dir():
            logger.info("indexing all subfolders on startup", extra={"root": str(root), "dataset_id": active_dataset_id})
            for stats in await bundle.indexing_service.index_all_subfolders(root):
                logger.info(
                    "startup indexing progress",
                    extra={"folder": str(stats.folder), "added": stats.added, "skipped": stats.skipped},
                )
        else:
            logger.warning("--all path is not a directory — nothing indexed", extra={"path": str(root)})
    elif options.folder:
        folder = Path(options.folder)
        if folder.is_dir():
            logger.info("indexing folder on startup", extra={"folder": str(folder), "dataset_id": active_dataset_id})
            stats = await bundle.indexing_service.index_folder(folder)
            logger.info(
                "startup indexing complete",
                extra={"added": stats.added, "total": await bundle.image_store.count()},
            )
        else:
            logger.warning("--folder path is not a directory — nothing indexed", extra={"path": str(folder)})

    app.state.pg_client = pg_client
    app.state.sessions = sessions
    app.state.dataset_registry = registry
    app.state.media_service = media_service
    app.state.drive_storage = drive_storage
    app.state.drive_credentials_store = drive_credentials_store
    app.state.tenancy_store = tenancy_store
    app.state.labels_store = labels_store
    app.state.import_jobs = ImportJobStore()
    app.state.description_service = description_service
    app.state.describe_jobs = DescribeJobStore()
    app.state.device = embedding_provider.device
    app.state.model_name = f"Nomic ({config.nomic_text_model_name}, {config.embedding_backend})"

    yield

    await pg_client.close()


def create_app(*, config: Settings, startup_options: StartupOptions) -> FastAPI:
    app = FastAPI(lifespan=lifespan)
    app.state.config = config
    app.state.startup_options = startup_options

    # Registration order matters here, and is easy to get backwards:
    # Starlette makes the LAST-registered middleware the OUTERMOST one,
    # and a middleware that short-circuits (returns a response without
    # calling call_next — rate_limit's 429, most notably) skips every
    # middleware registered *before* it, since those are inner and only
    # ever run via call_next. Wanted order, outer to inner:
    #
    #   request_logging -> cors -> security_headers -> rate_limit
    #     -> unhandled_error -> [Starlette's own ExceptionMiddleware] -> router
    #
    # request_logging outermost so it assigns the request_id before
    # anything else runs (every inner middleware's log lines can then
    # carry it) and sees the truly final response to log accurate
    # status/duration. cors and security_headers outside rate_limit so a
    # 429 still comes back with CORS/security headers instead of the
    # browser treating a throttled response as an opaque CORS failure —
    # register_rate_limit therefore comes before them here, not after,
    # even though it's conceptually "the thing that should run early."
    # unhandled_error is innermost of all of them, right next to
    # Starlette's own ExceptionMiddleware/the router — see
    # middleware/error_handler.py's module docstring for why: catching a
    # bug there, not further out, is what lets the JSONResponse it builds
    # still flow back out through every layer above and pick up their
    # headers normally, instead of bypassing them the way Starlette's
    # outermost ServerErrorMiddleware would.
    register_unhandled_error_middleware(app)
    register_rate_limit(
        app,
        limit_per_minute=config.rate_limit_per_minute,
        session_check_limit_per_minute=config.rate_limit_session_check_per_minute,
        guest_limit_per_15min=config.rate_limit_guest_per_15min,
        behind_proxy=config.behind_proxy,
    )
    register_security_headers(app)
    register_cors(app, allowed_origins=config.allowed_origins_list)
    register_request_logging(app, behind_proxy=config.behind_proxy)
    register_error_handlers(app)

    app.include_router(status_routes.router)
    # app.include_router(admin_routes.router)
    app.include_router(drive_auth_routes.router)
    app.include_router(drive_import_routes.router)
    app.include_router(description_routes.router)
    app.include_router(tenant_storage_routes.router)
    app.include_router(signin_routes.router)
    app.include_router(guest_routes.router)
    app.include_router(tenancy_routes.router)
    app.include_router(dataset_routes.router)
    app.include_router(index_routes.router)
    app.include_router(search_routes.router)
    app.include_router(media_routes.router)
    app.include_router(album_routes.router)
    app.include_router(document_routes.router)

    return app