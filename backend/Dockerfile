# syntax=docker/dockerfile:1
#
# Two stages: `builder` has compilers and downloads/builds everything;
# `runtime` only has what's needed to actually run the app. Nothing in
# the final image can compile anything, which is the point — smaller
# image, smaller attack surface, and no build tools an attacker could
# ever use if they got a shell.
#
# Build:  docker build -t smartpy-backend .
# Run:    see docker-compose.yml — needs PG_DSN (point it at Neon) and
#         a volume for ./datasets at minimum.

# ─────────────────────────────────────────────────────────────────────
# Stage 1: builder
# ─────────────────────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Nothing in requirements.txt/requirements-ocr.txt needs a system
# library or a compiler — psycopg[binary]/pydantic-core/numpy/Pillow/
# onnxruntime/opencv-python-headless all ship prebuilt manylinux wheels.
# (Historically this stage also installed build-essential +
# libgl1/libglib2.0-0/libgomp1 for insightface/onnxruntime/opencv-python/
# torch — all removed; see V1_SCOPE_DECISIONS.md §1. RapidOCR's
# onnxruntime + opencv-python-headless below don't reopen that: the
# headless opencv build needs no libgl1/GUI libs, unlike the
# opencv-python build insightface used to pull in. ca-certificates for
# outbound HTTPS to the Nomic/Drive APIs comes from the base image
# already.)

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt requirements-ocr.txt .
# Two steps, not one `pip install -r requirements.txt -r
# requirements-ocr.txt`: rapidocr_onnxruntime's own setup.py hard-pins
# `opencv-python` (the GUI-linked build), which would get installed
# alongside opencv-python-headless above if pip resolved both files'
# dependencies together — see requirements-ocr.txt's header comment.
# --no-deps on just this second install is what keeps that from
# happening; requirements.txt already lists every other package
# rapidocr_onnxruntime actually needs at runtime.
RUN pip install -r requirements.txt \
    && pip install --no-deps -r requirements-ocr.txt

# Pre-download the local Nomic weights so the running container never
# has to hit the network on first request — only relevant when
# EMBEDDING_BACKEND=local. Only the *mode* string crosses the build
# boundary here, never NOMIC_API_KEY — .env is dockerignored on purpose
# (secrets shouldn't live in an image layer), so scripts/prewarm_models.py
# can't read the real .env at build time regardless.
#   PREWARM_MODELS  - master on/off switch for this whole step.
#   EMBEDDING_BACKEND - "hosted" (default) or "local". "hosted" makes
#     prewarm_models.py a no-op print (HostedNomicEmbeddingProvider calls
#     Nomic's API at request time instead, so there's nothing to
#     download) — this, plus dropping torch/sentence-transformers from
#     requirements.txt above, is what actually shrinks the image. Override
#     at build time with e.g. `docker compose build --build-arg
#     EMBEDDING_BACKEND=local`, or set SEARCH_EMBEDDING_BACKEND in the
#     .env docker-compose.yml already reads (its build.args passes that
#     same value through automatically). Switching back to "local" also
#     means reinstalling torch/sentence-transformers/transformers/einops —
#     see requirements.txt's "NOT installed by default" note.
ARG PREWARM_MODELS=true
ARG EMBEDDING_BACKEND=hosted
ENV HF_HOME=/opt/model-cache/huggingface \
    SEARCH_EMBEDDING_BACKEND=${EMBEDDING_BACKEND}
COPY config.py .
COPY utils/ ./utils/
COPY services/ ./services/
COPY scripts/prewarm_models.py ./scripts/prewarm_models.py
RUN mkdir -p /opt/model-cache/huggingface \
    && if [ "$PREWARM_MODELS" = "true" ]; then python scripts/prewarm_models.py; fi

# ─────────────────────────────────────────────────────────────────────
# Stage 2: runtime
# ─────────────────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

ARG EMBEDDING_BACKEND=hosted
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    HF_HOME=/opt/model-cache/huggingface \
    SEARCH_EMBEDDING_BACKEND=${EMBEDDING_BACKEND}

# RapidOCR's onnxruntime + opencv-python-headless wheels are fully
# self-contained (confirmed via ldd — no missing shared libs), so unlike
# the old tesseract-ocr apt package, SEARCH_OCR_BACKEND=rapidocr (the
# free/offline default — see .env.example's OCR block) needs nothing
# installed at the system level here at all: just CA certs for outbound
# HTTPS (Nomic API, Google Drive API, and Google Cloud Vision if
# SEARCH_OCR_BACKEND=vision) and a non-root user to run as.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 appuser

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/model-cache /opt/model-cache
COPY . .

# datasets/ is where scripts/load_dataset.py expects a --folder to
# import from, and — until the DB-backed raw_bytes columns are also
# wired into the *serving* path, not just ingestion — still where the
# running API reads thumbnails/full images/doc originals from at request
# time. Mount your real dataset folder here at `docker run`/compose
# time; don't bake photos into the image.
RUN mkdir -p datasets && chown -R appuser:appuser /app /opt/model-cache

USER appuser

# GET /status doesn't require auth and touches the DB pool (see
# routes/status_routes.py), so a healthy response means "the process is
# up AND can actually reach Postgres" — not just "the port is open."
# Runs as a plain stdlib urllib call rather than pulling in curl/wget
# just for this (same "don't add a dependency for one small, fixed need"
# posture as the rest of this app — see utils/logging_config.py's
# docstring). start-period gives the pgvector/embedding-provider
# warm-up in app.py's lifespan (and, if PREWARM_MODELS=true, the model
# cache) room to finish before failed checks start counting.
#
# Reads $PORT first, falling back to $SEARCH_PORT then 5050 — same
# order CMD below binds to. $PORT is what a host like Render assigns
# dynamically at container start (it's not known at build time, so this
# can't be hard-coded to 5050 the way docker-compose's fixed-port setup
# could). Plain `docker compose up` never sets $PORT, so this is a
# no-op fallback to the existing SEARCH_PORT/.env behavior there.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request,sys; p=os.environ.get('PORT') or os.environ.get('SEARCH_PORT','5050'); sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{p}/status', timeout=3).status == 200 else 1)" || exit 1

EXPOSE 5050
# Shell form (not exec-form JSON array) so $PORT/$SEARCH_PORT actually
# get expanded at container start — Render (and similar PaaS hosts)
# assign a container's public port via $PORT at *run* time, which can't
# be baked into the image. server.py's --port flag takes precedence
# over the SEARCH_PORT env var it'd otherwise read (see config.py), so
# this preserves the existing docker-compose/.env behavior (no $PORT
# set there → falls through to ${SEARCH_PORT:-5050}, i.e. 5050 as
# before) while also working unmodified on a host that injects $PORT.
CMD python server.py --port ${PORT:-${SEARCH_PORT:-5050}}