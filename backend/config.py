"""Centralized configuration loaded from environment variables.

Keeps the application portable across machines and operating systems by
removing every hard-coded path, URL, model name, and magic number from the
business logic. Anyone deploying this service configures it with env vars
instead of editing source files.

Reads a `.env` file sitting next to this module (if present) so you don't
have to `export`/`set` these by hand every session. Path-valued settings
are resolved relative to *this file's location* (the backend root), not
the caller's current working directory — so `python server.py` and
`python scripts/doc_indexer.py --dataset x` agree on where the data lives
no matter where you run them from.

Pydantic v2 / pydantic-settings, per AGENTS.md Sec.7 — PG_DSN and (if ever
added) an LLM/embedding provider API key all live here, never hardcoded,
never logged.
"""
from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent


def _resolve_path(raw: str) -> Path:
    """Relative values resolve against BASE_DIR, not the process cwd."""
    path = Path(raw)
    return path if path.is_absolute() else (BASE_DIR / path).resolve()


class Settings(BaseSettings):
    """Application configuration, loaded once at process startup.

    Anything that is *per-dataset* (collection names, catalog files) is
    deliberately NOT here — it comes from `DatasetRegistry.get_context()`
    instead, so this only holds settings that are the same no matter which
    dataset is active.

    Every field keeps its original `SEARCH_*` env var name (via an
    explicit `validation_alias`, rather than a blanket `env_prefix`) so
    existing `.env` files keep working, while the Chroma connection
    settings stay prefix-free (`CHROMA_HOST` / `CHROMA_PORT` / `CHROMA_SSL`)
    to match AGENTS.md Sec.7's naming exactly.
    """

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── Postgres/pgvector connection ────────────────────────────────────────
    # The API and every scripts/*.py CLI talk to a local Postgres instance
    # (with the `pgvector` extension installed, >= 0.5.0 for HNSW) over a
    # pooled connection — see services/pg_vector_store.py (async, API) and
    # services/sync_pg_vector_store.py (sync, scripts). No Docker involved;
    # PGVectorClient.connect() runs `CREATE EXTENSION IF NOT EXISTS vector`
    # itself, so the only manual step is having Postgres itself running and
    # PG_DSN below pointed at it.
    pg_dsn: str = Field(
        default="postgresql://postgres:password@localhost:5432/postgres",
        validation_alias="PG_DSN",
    )
    pg_pool_min_size: int = Field(default=1, validation_alias="PG_POOL_MIN_SIZE")
    pg_pool_max_size: int = Field(default=10, validation_alias="PG_POOL_MAX_SIZE")
    # A local Postgres never drops idle connections on you, but a hosted
    # pooler (Neon, RDS Proxy, PgBouncer) does — the connection dies
    # server-side while psycopg_pool still thinks it's fine, and the next
    # query on it fails with "SSL connection has been closed unexpectedly".
    # Recycling idle connections here, before the *remote* pooler's own
    # (typically longer, and not something you control) idle timeout hits,
    # avoids the race. See PGVectorClient.connect()'s `check` param for the
    # second line of defense — this alone doesn't catch a connection that
    # dies mid-idle-window before its turn to be recycled.
    pg_pool_max_idle_seconds: float = Field(default=120.0, validation_alias="PG_POOL_MAX_IDLE_SECONDS")

    # Embedding dims per collection kind — fixed by the model, not
    # per-dataset, so they live here (see DatasetRegistry.__init__).
    # Defaults match nomic-embed-vision-v1.5 / nomic-embed-text-v1.5 (768,
    # and aligned to the same space by design). Change these if you swap
    # embedding models — see AGENTS.md's note on the 2026-07 model-swap
    # evaluation.
    pg_image_dims: int = Field(default=768, validation_alias="PG_IMAGE_DIMS")
    pg_doc_dims: int = Field(default=768, validation_alias="PG_DOC_DIMS")

    datasets_dir: Path = Field(default=Path("./datasets"), validation_alias="SEARCH_DATASETS_DIR")
    default_dataset_id: str = Field(default="default", validation_alias="SEARCH_DEFAULT_DATASET")    # ── embedding models (NomicEmbeddingProvider) ────────────────────────
    nomic_text_model_name: str = Field(default="nomic-ai/nomic-embed-text-v1.5", validation_alias="SEARCH_NOMIC_TEXT_MODEL")
    nomic_vision_model_name: str = Field(default="nomic-ai/nomic-embed-vision-v1.5", validation_alias="SEARCH_NOMIC_VISION_MODEL")
    nomic_query_prefix: str = Field(default="search_query: ", validation_alias="SEARCH_NOMIC_QUERY_PREFIX")
    nomic_document_prefix: str = Field(default="search_document: ", validation_alias="SEARCH_NOMIC_DOCUMENT_PREFIX")

    # ── embedding backend toggle (hosted Nomic API vs. local model) ──────
    # "hosted" (default): HostedNomicEmbeddingProvider — Nomic's Atlas
    # Embedding API over HTTPS, no local Nomic weights loaded at all and
    # no torch/sentence-transformers/transformers/einops needed (see
    # requirements.txt and V1_SCOPE_DECISIONS.md §1 — this is what keeps
    # the image small). Requires NOMIC_API_KEY.
    # "local": NomicEmbeddingProvider — sentence-transformers, weights
    # cached from Hugging Face, runs on this machine's CPU/GPU. Opt-in
    # only; `pip install torch sentence-transformers transformers einops`
    # yourself first. See services/embedding_providers.py's
    # create_embedding_provider(), the single place every call site
    # branches on this.
    embedding_backend: str = Field(default="hosted", validation_alias="SEARCH_EMBEDDING_BACKEND")
    # Never hardcoded, never logged — same handling as pg_dsn above.
    nomic_api_key: str = Field(default="", validation_alias="NOMIC_API_KEY")
    # Hosted API has no publicly documented per-request item cap (only a
    # 1200-req/5-min-per-IP rate limit) — this is HostedNomicEmbeddingProvider's
    # own conservative sub-batch size, independent of SEARCH_INGEST_BATCH_SIZE.
    nomic_hosted_batch_size: int = Field(default=32, validation_alias="SEARCH_NOMIC_HOSTED_BATCH_SIZE")
    nomic_hosted_timeout_s: float = Field(default=30.0, validation_alias="SEARCH_NOMIC_HOSTED_TIMEOUT_S")

    max_n_results: int = Field(default=200, validation_alias="SEARCH_MAX_N")
    default_doc_similarity_threshold: float = Field(default=0.35, validation_alias="SEARCH_DOC_THRESHOLD")
    default_image_similarity_threshold: float = Field(default=0.75, validation_alias="SEARCH_IMAGE_THRESHOLD")

    # Relevance cutoff (services/relevance.py): how much weaker than the best
    # result a hit may be and still be shown, plus an absolute ceiling. Lower
    # band = fewer, stricter results. 0 turns a part off. Photos and documents
    # are measured on different scales, so each has its own pair.
    image_relevance_band: float = Field(default=0.08, validation_alias="SEARCH_IMAGE_BAND")
    image_max_distance: float = Field(default=0.95, validation_alias="SEARCH_IMAGE_MAX_DISTANCE")
    doc_relevance_band: float = Field(default=0.10, validation_alias="SEARCH_DOC_BAND")
    doc_max_distance: float = Field(default=0.70, validation_alias="SEARCH_DOC_MAX_DISTANCE")
    # When a typed description word / file name matches something, show only
    # those matches (true), or show them first followed by the meaning-based
    # results that pass the cutoff (false).
    search_exact_only: bool = Field(default=True, validation_alias="SEARCH_EXACT_ONLY")

    # ── document indexing (doc_indexer.py / DocIndexingService) ──────────
    doc_chunk_size: int = Field(default=1200, validation_alias="SEARCH_DOC_CHUNK_SIZE")
    doc_chunk_overlap: int = Field(default=200, validation_alias="SEARCH_DOC_CHUNK_OVERLAP")

    # ── OCR fallback for scanned/image-only PDFs (services/ocr_provider.py) ──
    # Off by default — a scanned PDF fails to index exactly as it did
    # before this feature existed until both of these are set. See
    # ocr_provider.create_ocr_provider() for the None-means-disabled
    # contract every caller (DocIndexingService, doc_indexer.py) relies on.
    ocr_enabled: bool = Field(default=False, validation_alias="SEARCH_OCR_ENABLED")
    # "rapidocr" (default, free/offline) or "vision" (hosted, better
    # accuracy, costs per page) — see ocr_provider.create_ocr_provider().
    ocr_backend: str = Field(default="rapidocr", validation_alias="SEARCH_OCR_BACKEND")
    # Never hardcoded, never logged — same handling as nomic_api_key above.
    # Only required when ocr_backend="vision".
    google_vision_api_key: str = Field(default="", validation_alias="GOOGLE_VISION_API_KEY")
    # A pypdf text-layer read averaging fewer chars/page than this is
    # treated as "no usable text layer" and triggers the OCR fallback —
    # catches a mostly-blank/garbled extraction (e.g. a page number
    # pypdf can read but no body text) as well as a fully empty one, not
    # just the len(text) == 0 case.
    ocr_min_chars_per_page: int = Field(default=20, validation_alias="SEARCH_OCR_MIN_CHARS_PER_PAGE")
    # Bounds both Vision API cost and how long one file can occupy its
    # slot in the ingest threadpool — see _rasterize_pdf_pages's
    # docstring in ocr_provider.py.
    ocr_max_pages: int = Field(default=50, validation_alias="SEARCH_OCR_MAX_PAGES")
    ocr_dpi: int = Field(default=200, validation_alias="SEARCH_OCR_DPI")
    ocr_timeout_s: float = Field(default=60.0, validation_alias="SEARCH_OCR_TIMEOUT_S")

    # ── document-photo classification (services/document_photo_classifier.py,
    # services/document_photo_router.py) ──
    # Detects a photo that's actually a picture of a document (a scanned
    # homework page, a printed letter) rather than a real photo, and
    # routes it into Documents instead of the photo library — see
    # DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md for the full feature.
    # Off by default, unlike doc_photo_min_words/_confidence below: this
    # one actually changes ingest behavior (a photo an upload used to add
    # to the image library can silently become a document instead), so —
    # same posture as SEARCH_OCR_ENABLED — an existing deployment upgrading
    # this code keeps behaving exactly as before until an operator opts in.
    # Independent of SEARCH_OCR_ENABLED: a classified photo's text comes
    # from RapidOCR run directly on the raw image
    # (services/document_photo_classifier.py), not the SEARCH_OCR_ENABLED
    # -gated OCR fallback a real uploaded PDF uses — see
    # DocumentPhotoRouter.convert's docstring.
    doc_photo_classification_enabled: bool = Field(
        default=False, validation_alias="SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED"
    )
    doc_photo_min_words: int = Field(default=12, validation_alias="SEARCH_DOC_PHOTO_MIN_WORDS")
    doc_photo_min_confidence: float = Field(default=60.0, validation_alias="SEARCH_DOC_PHOTO_MIN_CONFIDENCE")

    thumb_max_px: int = Field(default=320, validation_alias="SEARCH_THUMB_PX")
    full_image_max_px: int = Field(default=1600, validation_alias="SEARCH_FULL_IMAGE_PX")
    # "Full quality" copy fetched when a photo is zoomed in (GET /original/…):
    # the untouched file when it is a JPEG/PNG/WebP up to this many MB,
    # otherwise a high-quality re-encode capped at original_max_px.
    original_max_mb: int = Field(default=25, validation_alias="SEARCH_ORIGINAL_MAX_MB")
    original_max_px: int = Field(default=4096, validation_alias="SEARCH_ORIGINAL_PX")
    # Thumbnails processed at the same time (download + resize); full-size
    # copies are limited to 2. A page of 24 thumbnails used to start 24
    # full-size decodes at once - about 1.7 GB for 12 MP photos, far over a
    # 512 MB instance. The rest wait their turn instead.
    image_concurrency: int = Field(default=6, validation_alias="SEARCH_IMAGE_CONCURRENCY")
    # Finished thumbnails kept in memory so a repeat view needs no Drive download.
    thumb_cache_mb: int = Field(default=24, validation_alias="SEARCH_THUMB_CACHE_MB")

    # ── auto description (services/description_service.py) ─────────────────
    # Cloudflare Workers AI vision model that writes each photo's short
    # description. Both of these are secrets-adjacent (the token can spend
    # the account's allowance) — set them on the host only, never in the
    # frontend, never logged. Empty = the feature reports "not configured"
    # and nothing is ever sent to Cloudflare.
    cf_account_id: str = Field(default="", validation_alias="CF_ACCOUNT_ID")
    cf_api_token: str = Field(default="", validation_alias="CF_API_TOKEN")
    describe_model: str = Field(
        default="@cf/meta/llama-4-scout-17b-16e-instruct", validation_alias="DESCRIBE_MODEL",
    )
    # Our own ceiling on photos described per UTC day across the whole
    # deployment, set a little under what Cloudflare's free allowance
    # buys, so the app reports the limit itself before Cloudflare does.
    describe_daily_limit: int = Field(default=1500, validation_alias="DESCRIBE_DAILY_LIMIT")
    describe_max_words: int = Field(default=40, validation_alias="DESCRIBE_MAX_WORDS")
    # How strongly a description pulls a photo's search vector toward the
    # description text (1.0 = as much as the picture itself). Documents
    # use the lower one: their chunk vectors already come from real text.
    describe_image_blend: float = Field(default=0.6, validation_alias="DESCRIBE_IMAGE_BLEND")
    describe_doc_blend: float = Field(default=0.3, validation_alias="DESCRIBE_DOC_BLEND")
    describe_timeout_s: float = Field(default=60.0, validation_alias="DESCRIBE_TIMEOUT_S")
    # Optional path to the app-wide description guide; default is
    # description_context.md next to app.py.
    describe_context_file: str = Field(default="", validation_alias="DESCRIBE_CONTEXT_FILE")

    server_port: int = Field(default=5050, validation_alias="SEARCH_PORT")
    ingest_batch_size: int = Field(default=500, validation_alias="SEARCH_INGEST_BATCH_SIZE")

    # ── observability (utils/logging_config.py) ────────────────────────────
    # LOG_FORMAT=json (default) is what a real deployment wants — one
    # parseable object per line for whatever's collecting stdout (Docker's
    # log driver, systemd, a hosted log platform). "text" is for a local
    # terminal session where a human is reading it live.
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")
    log_format: str = Field(default="json", validation_alias="LOG_FORMAT")

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if v.upper() not in valid:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(valid)}, got {v!r}")
        return v.upper()

    # ── network hardening (middleware/cors.py, middleware/rate_limit.py) ───
    # Comma-separated list of origins allowed to call this API from a
    # browser, e.g. "https://app.example.com,https://admin.example.com".
    # Left blank (the default), CORS falls back to dev-mode "echo any
    # origin back" — see middleware/cors.py's module docstring. Set this
    # before putting this server behind a public URL.
    allowed_origins: str = Field(default="", validation_alias="ALLOWED_ORIGINS")

    @property
    def allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    # Requests per client per rolling 60s window before middleware/rate_limit.py
    # starts returning 429s. 0 disables rate limiting entirely — see that
    # module's "fails open on misconfiguration" note. The default is sized
    # for a real interactive user (search-as-you-type, thumbnail loads,
    # etc.), not a scripted client; raise it if a legitimate bulk-import
    # workflow is tripping it.
    rate_limit_per_minute: int = Field(default=120, validation_alias="RATE_LIMIT_PER_MINUTE")

    # A handful of routes (GET /tenancy/me, GET /auth/signin/session,
    # GET /status) only ever do a cheap in-memory/session check — "is
    # this browser still signed in" — not the real work rate_limit_per_minute
    # above is sized to bound (Postgres/disk work, paid hosted-embedding
    # calls, bulk upload/import). Sharing one budget between those and
    # bulk endpoints meant a large batch upload/import (or its own
    # progress-poll loop — see providers/drive-provider.js's
    # importRootFolder) could burn through the shared budget fast enough
    # that an unrelated /tenancy/me call from the same client (a second
    # tab, a reload mid-batch) got 429'd — and providers/tenancy-provider.js
    # used to treat that identically to "invalid token," visibly bouncing
    # an already-signed-in tenant to the signed-out header. See AGENTS.md.
    # Kept as a generous separate ceiling (not "unlimited") so this bucket
    # still has *a* backstop against a genuinely misbehaving client.
    rate_limit_session_check_per_minute: int = Field(default=600, validation_alias="RATE_LIMIT_SESSION_CHECK_PER_MINUTE")

    # A third, stricter bucket for guest-role requests (see
    # middleware/rate_limit.py's RateLimitMiddleware._bucket_for and
    # GUEST_DEMO_MODE_PLAN.md §3.4) — a rolling 15-minute window, not
    # the 60s one rate_limit_per_minute/rate_limit_session_check_per_minute
    # use, since a demo visitor clicking around is a much burstier,
    # shorter-lived pattern than a real tenant's session. Deliberately
    # separate from rate_limit_per_minute so guest traffic can never
    # crowd out a real signed-in tenant sharing the same NAT/proxy IP.
    #
    # 60 was this field's original guess (§3.4, Phase 1) before Phase 5's
    # "confirm this feels right in practice" pass actually traced what one
    # ordinary guest session costs in requests — it doesn't hold up against
    # this app's own request pattern and would 429 a guest mid-demo.
    # Every thumbnail is its own GET /thumb/{token} — components/grid-view.js's
    # own header comment calls this out as "a per-card thumbnail fetch," not
    # a batched one — and frontend/config/app-config.js's pageSizeImages is
    # 24, so a *single* page of photo results alone is 1 (search/album-list)
    # + 24 (thumbnails) = 25 requests. A guest who runs one search, opens one
    # album, and glances at Documents — nowhere near a full walk through
    # every tour stop in §5.3 — is already past 60:
    #   status (1) + label hydration (~1-2) + albums list+covers (~1+8) +
    #   one album's photos (1+24) + documents list+covers (~1+10) +
    #   one text search (1+24) ≈ 90-100 requests.
    # Raised to a number actually sized against that arithmetic instead —
    # generous enough for a thorough single sitting (several searches, a
    # few albums, a few lightbox opens) while still a hard ceiling far
    # short of rate_limit_per_minute's 120/min (=1800/15min) a real tenant
    # gets, preserving this bucket's actual job (bound a scripted client,
    # never throttle a human clicking around). Still just a config value —
    # tune with RATE_LIMIT_GUEST_PER_15MIN once real usage is seen, same as
    # every other number in this section.
    rate_limit_guest_per_15min: int = Field(default=300, validation_alias="RATE_LIMIT_GUEST_PER_15MIN")

    # Set this to true ONLY when a reverse proxy (Caddy/nginx — see
    # docker-compose.yml/Caddyfile) is the sole way to reach this process
    # and that proxy is configured to set/overwrite X-Forwarded-For itself
    # (never pass through whatever a client sent). With this on,
    # request_logging.py/rate_limit.py trust X-Forwarded-For's leftmost
    # entry as the real client IP — both request logs and per-IP rate
    # limits become trivially bypassable by anyone who can reach this
    # process directly (any client, if it's ever exposed without the
    # proxy in front of it) if that trust is misplaced. Defaults to False
    # (trust request.client.host, i.e. whoever the TCP connection is
    # actually from) precisely because that failure mode is worse than
    # "logs show the proxy's IP instead of the real client's."
    behind_proxy: bool = Field(default=False, validation_alias="BEHIND_PROXY")

    # ── admin auth (routes/admin_routes.py) ────────────────────────────────
    # One shared admin login gating the browser-upload -> index pipeline
    # (POST /admin/upload/images). See utils/admin_auth.py for the token
    # scheme. The server refuses to serve /admin* routes at all (503) while
    # admin_token_secret is still its shipped default, or while no password
    # hash is configured and admin_password is still "changeme" — see
    # routes/admin_routes.py's _secrets_are_default. That's the actual
    # enforcement; the values below are just placeholders to get past
    # import-time validation, not usable secrets.
    admin_username: str = Field(default="admin", validation_alias="ADMIN_USERNAME")
    # Legacy/fallback plaintext password — only consulted when
    # admin_password_hash is empty. Prefer generating a hash with
    # scripts/hash_admin_password.py and setting ADMIN_PASSWORD_HASH instead,
    # so the plaintext password never has to sit in .env.
    admin_password: str = Field(default="changeme", validation_alias="ADMIN_PASSWORD")
    admin_password_hash: str = Field(default="", validation_alias="ADMIN_PASSWORD_HASH")
    admin_token_secret: str = Field(default="dev-only-secret-change-me", validation_alias="ADMIN_TOKEN_SECRET")
    admin_token_ttl_minutes: float = Field(default=60.0, validation_alias="ADMIN_TOKEN_TTL_MINUTES")
    # Login brute-force lockout (utils/login_lockout.py) — this many failed
    # attempts from the same client within the lockout window locks that
    # client out for the same window, extending on each further attempt.
    admin_login_max_attempts: int = Field(default=5, validation_alias="ADMIN_LOGIN_MAX_ATTEMPTS")
    admin_login_lockout_minutes: float = Field(default=15.0, validation_alias="ADMIN_LOGIN_LOCKOUT_MINUTES")
    # Upload limits (controllers/admin_controller.py) — bound how much a
    # single authenticated upload can write to disk before indexing runs,
    # so one request can't fill the disk or hang the embedding step on an
    # unbounded batch. Applies to admin_controller.upload_images.
    admin_upload_max_file_mb: float = Field(default=25.0, validation_alias="ADMIN_UPLOAD_MAX_FILE_MB")
    admin_upload_max_total_mb: float = Field(default=300.0, validation_alias="ADMIN_UPLOAD_MAX_TOTAL_MB")
    # Separate, much larger defaults for admin_controller.upload_documents:
    # a single scanned PDF or a folder's worth of DOCX/TXT/MD routinely
    # runs well past a 25 MB photo-sized cap, so reusing the image limits
    # above would reject perfectly ordinary documents. Still a real,
    # configurable ceiling (not "unlimited") — this server writes uploads
    # to local disk before indexing, so *something* has to bound how much
    # one request can commit it to; these defaults are just sized for
    # real-world documents rather than photos. Raise via env if yours
    # genuinely run larger.
    admin_upload_max_doc_file_mb: float = Field(default=500.0, validation_alias="ADMIN_UPLOAD_MAX_DOC_FILE_MB")
    admin_upload_max_doc_total_mb: float = Field(default=4000.0, validation_alias="ADMIN_UPLOAD_MAX_DOC_TOTAL_MB")
    admin_upload_max_files: int = Field(default=200, validation_alias="ADMIN_UPLOAD_MAX_FILES")

    # ── Google Drive storage (services/drive_storage.py) ───────────────────
    # Browser uploads (POST /admin/upload/images) go to Drive, not local
    # disk — see admin_controller.upload_images. Both fields below must be
    # set for that route to work; it fails closed (503) rather than
    # silently falling back to local-only storage if either is missing,
    # same "fail closed, not onto a quiet default" posture as admin auth.
    #
    # OAuth user-credential flow, not a service account: a service account
    # has no storage quota of its own outside a Shared Drive, so it can't
    # write into a personal "My Drive" folder — see drive_storage.py's
    # module docstring. GOOGLE_OAUTH_TOKEN_FILE is the cached, auto-
    # refreshing credential the *running server* reads; it's produced once,
    # out of band, by `scripts/drive_auth_setup.py` (relative paths resolve
    # against this file's directory, same as SEARCH_DATASETS_DIR). Keep it
    # out of git — it's a live credential, same category as
    # ADMIN_TOKEN_SECRET.
    google_oauth_token_file: str = Field(default="", validation_alias="GOOGLE_OAUTH_TOKEN_FILE")
    # GOOGLE_OAUTH_CLIENT_SECRET_FILE: the OAuth client JSON (Desktop app
    # type) downloaded from Google Cloud Console. Only ever read by
    # scripts/drive_auth_setup.py during the one-time interactive consent
    # that mints GOOGLE_OAUTH_TOKEN_FILE — the running server never touches
    # it. Not required for drive_configured; the server only needs the
    # already-minted token file.
    google_oauth_client_secret_file: str = Field(default="", validation_alias="GOOGLE_OAUTH_CLIENT_SECRET_FILE")
    # GOOGLE_DRIVE_ROOT_FOLDER_ID: the Drive folder (in your personal My
    # Drive — Shared Drive no longer required) that dataset_id/folder_name
    # subfolders get created under. The id is the string after /folders/ in
    # that folder's Drive URL. Must be a folder your own account (the one
    # you authenticated with in drive_auth_setup.py) owns or has Editor on.
    google_drive_root_folder_id: str = Field(default="", validation_alias="GOOGLE_DRIVE_ROOT_FOLDER_ID")

    @property
    def drive_configured(self) -> bool:
        return bool(self.google_oauth_token_file and self.google_drive_root_folder_id)

    # ── multi-tenant Google Drive (routes/drive_auth_routes.py) ────────────
    # A second, separate OAuth client from the single-tenant one above — a
    # "Web application" type with a registered redirect URI, not the
    # "Desktop app" type scripts/drive_auth_setup.py uses (a Desktop
    # client can't do a server-side redirect flow). Requests the narrower
    # drive.file scope (see services/drive_storage.DRIVE_FILE_SCOPES),
    # not the full drive scope the single-tenant client above uses — see
    # that constant's comment for why. See V1_SCOPE_DECISIONS.md §2 /
    # V2_MULTI_TENANCY_PLAN.md.
    google_oauth_web_client_id: str = Field(default="", validation_alias="GOOGLE_OAUTH_WEB_CLIENT_ID")
    google_oauth_web_client_secret: str = Field(default="", validation_alias="GOOGLE_OAUTH_WEB_CLIENT_SECRET")
    google_oauth_web_redirect_uri: str = Field(default="", validation_alias="GOOGLE_OAUTH_WEB_REDIRECT_URI")
    # Deliberately a different secret from admin_token_secret above, even
    # though both use the same HMAC token scheme (utils/admin_auth) — a
    # leaked/forged Drive-session token shouldn't also be a leaked/forged
    # admin token, and rotating one shouldn't force rotating the other.
    drive_session_token_secret: str = Field(default="dev-only-secret-change-me", validation_alias="DRIVE_SESSION_TOKEN_SECRET")
    # 7 days — longer than admin_token_ttl_minutes' 60: this gates a
    # regular end user's own Drive connection, not an operator's admin
    # panel, so forcing a re-login every hour would be actively hostile
    # to the actual use case. Revocation window is this TTL, same
    # no-server-side-session tradeoff as admin auth (see
    # utils/admin_auth.py's module docstring).
    drive_session_token_ttl_minutes: float = Field(default=10080.0, validation_alias="DRIVE_SESSION_TOKEN_TTL_MINUTES")
    # Fernet key (see utils/crypto.py) — encrypts access_token/refresh_token
    # at rest in the new user_drive_credentials table. Unlike the two
    # HMAC secrets above (any string is a valid HMAC key), this MUST be
    # exactly what Fernet.generate_key() produces — validated lazily in
    # utils/crypto.py on first actual use, not here, so a missing/invalid
    # key only breaks the multi-tenant Drive feature, not server startup.
    drive_credentials_encryption_key: str = Field(default="", validation_alias="DRIVE_CREDENTIALS_ENCRYPTION_KEY")
    # Where GET /auth/google/callback redirects the OAuth popup once the
    # exchange is done — a page served by the frontend (e.g.
    # https://app.example.com/drive-callback.html) that reads the token
    # back out of the URL *fragment* (never the query string — see
    # routes/drive_auth_routes.py) and hands it to window.opener via
    # postMessage. Optional and off by default: with it unset, /callback
    # falls back to returning the session token as JSON directly, which is
    # what makes this base testable/curl-able without a frontend at all
    # (see routes/drive_auth_routes.py's callback docstring).
    drive_frontend_callback_url: str = Field(default="", validation_alias="DRIVE_FRONTEND_CALLBACK_URL")
    # A plain Google API key (Cloud Console -> APIs & Services ->
    # Credentials -> Create Credentials -> API key), NOT an OAuth client
    # secret — Google's Picker JS widget expects this as its
    # developer_key, paired with a live access token from GET
    # /auth/google/picker-token (see routes/drive_auth_routes.py).
    # Deliberately excluded from multi_tenant_drive_configured below: a
    # user can fully connect their Drive account (and e.g. a future
    # upload path could write to it) without ever touching the Picker
    # import feature specifically, so a missing key here 503s only
    # GET /picker-token and POST /drive/import, not the whole feature.
    # Safe to hand to the frontend as-is — an API key alone grants no
    # access to anything without a valid OAuth token alongside it, same
    # as any public Google Maps/Places-style key; restrict it to the
    # Picker API + your domain's HTTP referrers in Cloud Console anyway,
    # as defense in depth against it being scraped off a page and reused
    # for some other Google API this project never intended to expose.
    google_picker_api_key: str = Field(default="", validation_alias="GOOGLE_PICKER_API_KEY")

    # GOOGLE_PICKER_APP_ID — the Google Cloud *project number* (not the
    # OAuth client id string, though it's almost always that string's
    # numeric prefix — see google_picker_app_id_resolved below). Without
    # this passed to Picker's PickerBuilder.setAppId() client-side, the
    # drive.file scope's per-file access grant never actually registers
    # when a user picks a file — Picker's UI still shows their real
    # Drive contents and lets them click "Select" normally, so nothing
    # *looks* broken client-side, but the app was never actually granted
    # access to that file. The failure only surfaces later, as a Drive
    # API 404 on GET /drive/import (or the periodic sync loop,
    # services/drive_sync_worker.py) — indistinguishable, from that error
    # alone, from the file having been genuinely deleted. Left blank
    # here (the default), google_picker_app_id_resolved falls back to
    # extracting it from google_oauth_web_client_id automatically, since
    # every client id Google issues is "{project_number}-{random
    # string}.apps.googleusercontent.com" — the project number IS
    # already sitting in a value you've already set. Set this
    # explicitly only if that derivation is ever wrong for your project.
    google_picker_app_id: str = Field(default="", validation_alias="GOOGLE_PICKER_APP_ID")

    @property
    def google_picker_app_id_resolved(self) -> str:
        if self.google_picker_app_id:
            return self.google_picker_app_id
        prefix = self.google_oauth_web_client_id.split("-", 1)[0]
        return prefix if prefix.isdigit() else ""

    # ── sign-in (controllers/signin_controller.py, /auth/signin/*) ─────────
    # Narrow-scope ("openid email" only) Google OAuth used purely to create/
    # authenticate an account — deliberately separate from the drive.file
    # flow above. See V2_MULTI_TENANCY_PLAN.md's "Why this shape": identity
    # and permission are two different OAuth flows, not one, even though
    # both reuse the *same* GCP Web client (google_oauth_web_client_id/
    # secret above) — Google allows multiple registered redirect URIs per
    # client and a different scope request per authorization call, so this
    # only needs a second redirect URI, not a third OAuth client.
    google_oauth_signin_redirect_uri: str = Field(default="", validation_alias="GOOGLE_OAUTH_SIGNIN_REDIRECT_URI")
    # A third distinct HMAC secret (utils/admin_auth token scheme) —
    # never admin_token_secret, never drive_session_token_secret. A
    # leaked/forged sign-in session shouldn't also be a leaked/forged
    # Drive session or admin token, and rotating one shouldn't force
    # rotating the others.
    tenant_session_token_secret: str = Field(default="dev-only-secret-change-me", validation_alias="TENANT_SESSION_TOKEN_SECRET")
    # Same reasoning as drive_session_token_ttl_minutes: this gates a
    # regular end user's own account, not an operator's admin panel, so a
    # week-long session is appropriate — forcing an hourly re-login would
    # be actively hostile to the actual use case.
    tenant_session_token_ttl_minutes: float = Field(default=10080.0, validation_alias="TENANT_SESSION_TOKEN_TTL_MINUTES")
    # Where GET /auth/signin/callback redirects once the exchange is done —
    # same fragment-not-query-string handoff pattern as
    # drive_frontend_callback_url above (see routes/drive_auth_routes.py's
    # docstring for why: the query string ends up in server logs/Referer
    # headers, the fragment never leaves the browser). Optional and off by
    # default: with it unset, /callback falls back to returning the session
    # token as JSON directly, so this base stays curl-able without a
    # frontend running at all.
    signin_frontend_callback_url: str = Field(default="", validation_alias="SIGNIN_FRONTEND_CALLBACK_URL")

    # ── guest / demo mode (routes/guest_routes.py, /auth/guest/session) ────
    # See GUEST_DEMO_MODE_PLAN.md §3.2. A visitor who taps "Continue as
    # guest" never goes through Google OAuth at all — this mints a
    # third utils/admin_auth token role ("guest") against a synthetic,
    # DB-free TenantContext (dependencies.build_guest_tenant_context)
    # scoped to demo_dataset_id below. Off by default, same kill-switch
    # posture as every other optional flow in this file.
    guest_mode_enabled: bool = Field(default=False, validation_alias="GUEST_MODE_ENABLED")
    # A fourth distinct HMAC secret — never tenant_session_token_secret,
    # never drive_session_token_secret, never admin_token_secret. Same
    # reasoning as tenant_session_token_secret's own comment above: a
    # leaked/forged guest token should never be usable as, or confusable
    # with, a real tenant session, and rotating one shouldn't force
    # rotating the others.
    guest_session_token_secret: str = Field(default="dev-only-secret-change-me", validation_alias="GUEST_SESSION_TOKEN_SECRET")
    # Short and non-sliding by design — see GUEST_DEMO_MODE_PLAN.md §3.4:
    # a guest who wants longer just requests a fresh token, which is
    # simpler than building refresh logic for a session that holds no
    # state worth preserving.
    guest_session_token_ttl_minutes: float = Field(default=30.0, validation_alias="GUEST_SESSION_TOKEN_TTL_MINUTES")
    # The one fixed dataset_id every guest session resolves to
    # (dependencies.build_guest_tenant_context) — seeded once, ahead of
    # time, with load_dataset.py/doc_indexer.py exactly like any other
    # dataset (see GUEST_DEMO_MODE_PLAN.md §3.1). Never created or
    # written to by a guest request itself.
    demo_dataset_id: str = Field(default="demo", validation_alias="DEMO_DATASET_ID")

    @property
    def guest_mode_configured(self) -> bool:
        """False (and POST /auth/guest/session 503s) until the secret
        has actually been changed from its dev default — same
        fail-closed posture as signin_configured/multi_tenant_drive_configured
        below: guest_mode_enabled alone flips the feature on, but a
        forgeable default secret would make every "guest" token
        trivially mintable by anyone, for any role, without ever
        calling this route."""
        return bool(
            self.guest_mode_enabled
            and self.guest_session_token_secret != "dev-only-secret-change-me"
        )

    @property
    def signin_configured(self) -> bool:
        """False (and every /auth/signin/* route 503s) until every piece
        is actually set — same fail-closed posture as
        multi_tenant_drive_configured below. Deliberately does NOT
        require signin_frontend_callback_url — see that field's comment,
        it's an optional convenience, not a correctness requirement."""
        return bool(
            self.google_oauth_web_client_id
            and self.google_oauth_web_client_secret
            and self.google_oauth_signin_redirect_uri
            and self.tenant_session_token_secret != "dev-only-secret-change-me"
        )

    @property
    def describe_configured(self) -> bool:
        """True only when both Cloudflare values are set — until then
        every /descriptions route that would call Cloudflare 503s with a
        plain "not configured" message instead of failing mid-batch."""
        return bool(self.cf_account_id.strip() and self.cf_api_token.strip())

    @property
    def multi_tenant_drive_configured(self) -> bool:
        """False (and every /auth/google/* route 503s — see
        routes/drive_auth_routes.py's _require_multi_tenant_configured)
        until every piece is actually set, same fail-closed posture as
        drive_configured/admin auth above — no silent partial mode
        where, say, the OAuth client works but credentials can't be
        encrypted."""
        return bool(
            self.google_oauth_web_client_id
            and self.google_oauth_web_client_secret
            and self.google_oauth_web_redirect_uri
            and self.drive_credentials_encryption_key
            and self.drive_session_token_secret != "dev-only-secret-change-me"
        )

    @field_validator("datasets_dir", mode="before")
    @classmethod
    def _resolve_relative_paths(cls, v):
        if isinstance(v, Path):
            v = str(v)
        return _resolve_path(v) if isinstance(v, str) else v

    @field_validator("embedding_backend")
    @classmethod
    def _validate_embedding_backend(cls, v: str) -> str:
        if v not in ("local", "hosted"):
            raise ValueError(f"SEARCH_EMBEDDING_BACKEND must be 'local' or 'hosted', got {v!r}")
        return v

    @field_validator("ocr_backend")
    @classmethod
    def _validate_ocr_backend(cls, v: str) -> str:
        if v not in ("rapidocr", "vision"):
            raise ValueError(f"SEARCH_OCR_BACKEND must be 'rapidocr' or 'vision', got {v!r}")
        return v

    @field_validator("google_oauth_web_redirect_uri")
    @classmethod
    def _validate_google_oauth_web_redirect_uri(cls, v: str) -> str:
        # Same failure mode as drive_frontend_callback_url's validator
        # further down, but this one is worse to debug blind: a
        # scheme-less value here isn't caught client-side at all — it's
        # sent straight to Google as the `redirect_uri` OAuth parameter,
        # and Google rejects it with a generic "Error 400: invalid_request"
        # / "doesn't comply with OAuth 2.0 policy" page that gives no hint
        # the actual problem is a missing `http://`. Catching it here, at
        # server startup, instead of letting it reach Google is a lot
        # easier to debug.
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(
                f"GOOGLE_OAUTH_WEB_REDIRECT_URI must start with http:// or https://, got {v!r} "
                "— Google will reject a scheme-less redirect_uri with a generic invalid_request error"
            )
        return v

    @field_validator("google_oauth_signin_redirect_uri")
    @classmethod
    def _validate_google_oauth_signin_redirect_uri(cls, v: str) -> str:
        # Same reasoning as _validate_google_oauth_web_redirect_uri above —
        # this is sent straight to Google as the `redirect_uri` OAuth
        # parameter, and a scheme-less value gets a generic, hard-to-debug
        # rejection from Google rather than a clear error here.
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(
                f"GOOGLE_OAUTH_SIGNIN_REDIRECT_URI must start with http:// or https://, got {v!r} "
                "— Google will reject a scheme-less redirect_uri with a generic invalid_request error"
            )
        return v

    @field_validator("signin_frontend_callback_url")
    @classmethod
    def _validate_signin_frontend_callback_url(cls, v: str) -> str:
        # Same reasoning as _validate_drive_frontend_callback_url below —
        # a missing scheme is valid Python but makes Chrome/Chromium treat
        # this as an unsafe-redirect URI scheme, not a host.
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(
                f"SIGNIN_FRONTEND_CALLBACK_URL must start with http:// or https://, got {v!r} "
                "— a missing scheme makes Chrome/Chromium treat this as an unsafe redirect"
            )
        return v

    @field_validator("drive_frontend_callback_url")
    @classmethod
    def _validate_drive_frontend_callback_url(cls, v: str) -> str:
        # A bare "localhost:8080/..." (missing the scheme) is valid Python
        # and gets set here just fine — but RedirectResponse then sends a
        # Location header Chrome parses as a redirect to an unrecognized
        # "localhost:" URI *scheme* (same shape as "mailto:"), not a host,
        # and refuses to follow it: the browser shows ERR_UNSAFE_REDIRECT
        # with no indication it was ever a config problem. Catching the
        # missing scheme here instead — at server startup, with a message
        # that says exactly what's wrong — is a lot easier to debug than
        # that browser-side dead end.
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(
                f"DRIVE_FRONTEND_CALLBACK_URL must start with http:// or https://, got {v!r} "
                "— a missing scheme makes Chrome/Chromium treat this as an unsafe redirect"
            )
        return v


def load_settings() -> Settings:
    return Settings()


# Backward-compatible spelling: the rest of the codebase (and scripts/) was
# written against `Config.from_env()` — keep that call working so the
# migration doesn't require touching every call site's import.
class Config:
    @staticmethod
    def from_env() -> Settings:
        return load_settings()