"""Embedding provider abstractions.

Defining abstract interfaces — rather than calling `torch`/`sentence_transformers`
directly throughout the codebase — means the rest of the application
depends only on the *contract* "give me a vector for this text/image," not
on any specific model. Swapping in a new model later (or a fake, for
tests) means writing one new class, with zero changes to callers.
"""
from __future__ import annotations

import io
import os
import time
from abc import ABC, abstractmethod
from typing import List

import requests

from utils.exceptions import EmbeddingError, EmbeddingServiceUnavailableError

# This environment may have TensorFlow (with Keras 3) installed for
# unrelated packages. `transformers` auto-detects every available
# backend and wires up TF integrations on import — which then breaks
# because Keras 3 needs the `tf-keras` compat shim. We only ever use
# the torch backend here, so tell transformers not to bother with
# TF/Flax at all. Must be set before sentence_transformers/transformers
# are imported anywhere (including by other modules in this process).
os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("USE_FLAX", "0")


class TextEmbeddingProvider(ABC):
    """Anything that can turn a text query into a fixed-length vector."""

    @abstractmethod
    def embed_text(self, text: str) -> List[float]:
        raise NotImplementedError

    def embed_document(self, text: str) -> List[float]:
        """Embed a chunk of a document being *indexed*, as opposed to a
        search query. Defaults to `embed_text` for providers with a single
        symmetric embedding space. Nomic (and other asymmetric-retrieval
        models) override this to use a different instruction prefix —
        mixing the query prefix into indexed documents measurably hurts
        retrieval quality, so doc indexing always calls this method rather
        than `embed_text`."""
        return self.embed_text(text)

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        """Batch counterpart to `embed_document` — encode N chunks in one
        model call (AGENTS.md Sec.9: "batch embedding calls ... not N
        individual single-item calls"). Default loops one at a time for a
        provider with no real batching to offer; NomicEmbeddingProvider
        overrides this with an actual batched `model.encode([...])` call."""
        return [self.embed_document(text) for text in texts]


class ImageEmbeddingProvider(ABC):
    """Anything that can turn image bytes into a fixed-length vector."""

    @abstractmethod
    def embed_image_bytes(self, data: bytes) -> List[float]:
        raise NotImplementedError

    def embed_image_file(self, path: str) -> List[float]:
        """Default implementation built on top of embed_image_bytes."""
        with open(path, "rb") as f:
            return self.embed_image_bytes(f.read())

    def embed_image_files(self, paths: List[str]) -> List[List[float]]:
        """Batch counterpart to `embed_image_file` — encode N images in one
        model call (AGENTS.md Sec.9)."""
        return [self.embed_image_file(path) for path in paths]

    def embed_images_bytes(self, images: List[bytes]) -> List[List[float]]:
        """Batch counterpart to `embed_image_bytes` — encode N *in-memory*
        images in one model call, without ever touching disk (unlike
        `embed_image_files`, which reads from paths). Used by the admin
        browser-upload path (controllers/admin_controller.py via
        IndexingService.index_uploaded_batch) where the images only ever
        exist as bytes in the request. Default loops one at a time;
        NomicEmbeddingProvider/HostedNomicEmbeddingProvider override this
        with their already-batched `_embed_images`."""
        return [self.embed_image_bytes(data) for data in images]


class NomicEmbeddingProvider(TextEmbeddingProvider, ImageEmbeddingProvider):
    """Nomic-backed provider for both text and image embeddings.

    nomic-embed-vision-v1.5 is trained to share the same latent space as
    nomic-embed-text-v1.5 (unlike Ollama's nomic-embed-text, which is
    text-only) — so one class can handle photo search, text-to-photo
    search, and doc search all through the same local model, with no
    server dependency.

    Weights download from Hugging Face to the local cache on first use;
    after that it's fully offline.
    """

    def __init__(
        self,
        text_model_name: str = "nomic-ai/nomic-embed-text-v1.5",
        vision_model_name: str = "nomic-ai/nomic-embed-vision-v1.5",
        query_prefix: str = "search_query: ",
        document_prefix: str = "search_document: ",
        device: str | None = None,
    ):
        import torch
        from sentence_transformers import SentenceTransformer

        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.query_prefix = query_prefix
        self.document_prefix = document_prefix
        self.text_model = SentenceTransformer(
            text_model_name, trust_remote_code=True, device=self.device
        )
        self.vision_model = SentenceTransformer(
            vision_model_name, trust_remote_code=True, device=self.device
        )

    def embed_text(self, text: str) -> List[float]:
        if not text:
            raise EmbeddingError("cannot embed empty text")
        embedding = self.text_model.encode(
            [f"{self.query_prefix}{text}"], normalize_embeddings=True
        )
        return embedding[0].tolist()

    def embed_document(self, text: str) -> List[float]:
        return self.embed_documents([text])[0]

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if not texts or any(not t for t in texts):
            raise EmbeddingError("cannot embed empty text")
        embeddings = self.text_model.encode(
            [f"{self.document_prefix}{t}" for t in texts], normalize_embeddings=True
        )
        return [row.tolist() for row in embeddings]

    def embed_image_bytes(self, data: bytes) -> List[float]:
        return self._embed_images([data])[0]

    def embed_images_bytes(self, images: List[bytes]) -> List[List[float]]:
        return self._embed_images(images)

    def embed_image_files(self, paths: List[str]) -> List[List[float]]:
        images_bytes = []
        for path in paths:
            with open(path, "rb") as f:
                images_bytes.append(f.read())
        return self._embed_images(images_bytes)

    def _embed_images(self, images_bytes: List[bytes]) -> List[List[float]]:
        from PIL import Image

        images = []
        for data in images_bytes:
            try:
                images.append(Image.open(io.BytesIO(data)).convert("RGB"))
            except Exception as exc:
                raise EmbeddingError(f"could not decode image: {exc}") from exc

        embeddings = self.vision_model.encode(images, normalize_embeddings=True)
        return [row.tolist() for row in embeddings]


def _batched(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


class HostedNomicEmbeddingProvider(TextEmbeddingProvider, ImageEmbeddingProvider):
    """Text/image embeddings via Nomic's hosted Atlas Embedding API,
    instead of a local sentence-transformers model.

    Implements the *same* `TextEmbeddingProvider` / `ImageEmbeddingProvider`
    ABCs `NomicEmbeddingProvider` does — every caller (`IndexingService`,
    `DocIndexingService`, `ImageSearchService`, `DocSearchService`, ...)
    only ever depends on those interfaces, so nothing above this class
    changes to use it. `create_embedding_provider()` below is where the
    `SEARCH_EMBEDDING_BACKEND` toggle decides which one gets built.

    Key difference from the local provider: the hosted API takes an
    explicit `task_type` ("search_query" / "search_document") and applies
    the matching instruction prefix itself server-side — confirmed against
    Nomic's current docs (docs.nomic.ai/atlas/embeddings-and-retrieval/
    generate-embeddings). This class must NOT also prepend
    `"search_query: "` / `"search_document: "` the way `NomicEmbeddingProvider`
    does — doing both would silently double the prefix and quietly degrade
    every embedding without ever raising an error.

    No local Nomic weights are downloaded or loaded here — that's the
    point of the hosted path (removing the ~870MB of cached weights from
    the deployment).
    """

    BASE_URL = "https://api-atlas.nomic.ai"

    def __init__(
        self,
        api_key: str,
        text_model_name: str = "nomic-embed-text-v1.5",
        vision_model_name: str = "nomic-embed-vision-v1.5",
        batch_size: int = 32,
        timeout_s: float = 30.0,
        max_retries: int = 3,
    ):
        if not api_key:
            raise ValueError(
                "HostedNomicEmbeddingProvider requires a Nomic API key "
                "(set NOMIC_API_KEY in .env) — get one at https://atlas.nomic.ai"
            )
        # NomicEmbeddingProvider's model-name settings are Hugging Face repo
        # ids ("nomic-ai/nomic-embed-text-v1.5"); the hosted API expects the
        # bare model name without the org prefix. Stripping it here means
        # SEARCH_NOMIC_TEXT_MODEL / SEARCH_NOMIC_VISION_MODEL stay a single
        # pair of settings shared by both backends, instead of one value per
        # backend that could drift out of sync.
        self.text_model_name = text_model_name.rsplit("/", 1)[-1]
        self.vision_model_name = vision_model_name.rsplit("/", 1)[-1]
        # No publicly documented per-request item cap for these endpoints
        # (only a 1200-requests-per-5-minutes-per-IP rate limit) — this
        # sub-batch size is a conservative default so no single HTTP call
        # is huge/slow and a mid-batch failure is cheap to retry. Purely
        # this provider's own implementation detail: callers still pass
        # whatever list size AGENTS.md Sec.9's batching already builds
        # (e.g. SEARCH_INGEST_BATCH_SIZE images/chunks at a time) — this
        # class chunks that further before it ever hits the network.
        self.batch_size = max(1, batch_size)
        self.timeout_s = timeout_s
        self.max_retries = max(1, max_retries)
        # Surfaced by GET /status (app.py sets app.state.device from
        # embedding_provider.device) — "api" makes it obvious at a glance
        # which backend is actually serving requests.
        self.device = "api"
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {api_key}"})

    # ── text ──────────────────────────────────────────────────────────
    def embed_text(self, text: str) -> List[float]:
        if not text:
            raise EmbeddingError("cannot embed empty text")
        return self._embed_texts([text], task_type="search_query")[0]

    def embed_document(self, text: str) -> List[float]:
        return self.embed_documents([text])[0]

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if not texts or any(not t for t in texts):
            raise EmbeddingError("cannot embed empty text")
        return self._embed_texts(texts, task_type="search_document")

    def _embed_texts(self, texts: List[str], task_type: str) -> List[List[float]]:
        results: List[List[float]] = []
        for chunk in _batched(texts, self.batch_size):
            payload = {"model": self.text_model_name, "texts": chunk, "task_type": task_type}
            body = self._post_with_retry(f"{self.BASE_URL}/v1/embedding/text", json=payload)
            embeddings = body.get("embeddings") or []
            if len(embeddings) != len(chunk):
                raise EmbeddingError(
                    f"hosted Nomic text API returned {len(embeddings)} embeddings for "
                    f"{len(chunk)} inputs"
                )
            results.extend(embeddings)
        return results

    # ── images ────────────────────────────────────────────────────────
    def embed_image_bytes(self, data: bytes) -> List[float]:
        return self._embed_images([data])[0]

    def embed_images_bytes(self, images: List[bytes]) -> List[List[float]]:
        return self._embed_images(images)

    def embed_image_files(self, paths: List[str]) -> List[List[float]]:
        images_bytes = []
        for path in paths:
            with open(path, "rb") as f:
                images_bytes.append(f.read())
        return self._embed_images(images_bytes)

    def _embed_images(self, images_bytes: List[bytes]) -> List[List[float]]:
        results: List[List[float]] = []
        for chunk in _batched(images_bytes, self.batch_size):
            files = [("images", self._as_multipart_file(i, data)) for i, data in enumerate(chunk)]
            body = self._post_with_retry(
                f"{self.BASE_URL}/v1/embedding/image",
                data={"model": self.vision_model_name},
                files=files,
            )
            embeddings = body.get("embeddings") or []
            if len(embeddings) != len(chunk):
                raise EmbeddingError(
                    f"hosted Nomic image API returned {len(embeddings)} embeddings for "
                    f"{len(chunk)} inputs"
                )
            results.extend(embeddings)
        return results

    @staticmethod
    def _as_multipart_file(index: int, data: bytes):
        """(filename, bytes, content_type) for one multipart part.

        The caller only ever has raw bytes, not a filename or a trusted
        extension, so the actual image format is sniffed via PIL — the
        hosted API needs a real extension/content-type to decode the
        upload, and this also rejects corrupt image bytes before they're
        sent over the network (mirrors the decode check
        `NomicEmbeddingProvider._embed_images` already does locally).
        """
        from PIL import Image

        try:
            fmt = (Image.open(io.BytesIO(data)).format or "JPEG").upper()
        except Exception as exc:
            raise EmbeddingError(f"could not decode image: {exc}") from exc
        ext = "jpg" if fmt == "JPEG" else fmt.lower()
        return (f"image_{index}.{ext}", data, f"image/{ext}")

    # ── HTTP plumbing ─────────────────────────────────────────────────
    def _post_with_retry(self, url: str, **kwargs) -> dict:
        """POST with backoff on rate limits (429, honoring Retry-After)
        and transient 5xx/connection failures. Raises
        `EmbeddingServiceUnavailableError` once retries are exhausted —
        distinct from `EmbeddingError`, which means the *service answered*
        but the response didn't make sense (bad payload, wrong count)."""
        last_error: str = "unknown error"
        for attempt in range(self.max_retries):
            try:
                response = self._session.post(url, timeout=self.timeout_s, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = str(exc)
                time.sleep(2 ** attempt)
                continue

            if response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After", 2 ** attempt))
                last_error = f"429 rate limited (retry-after {retry_after}s)"
                time.sleep(retry_after)
                continue

            if response.status_code >= 500:
                last_error = f"{response.status_code}: {response.text[:300]}"
                time.sleep(2 ** attempt)
                continue

            if not response.ok:
                raise EmbeddingError(
                    f"hosted Nomic API returned {response.status_code}: {response.text[:300]}"
                )

            return response.json()

        raise EmbeddingServiceUnavailableError(
            f"hosted Nomic API unreachable after {self.max_retries} attempts: {last_error}"
        )


def create_embedding_provider(config) -> "NomicEmbeddingProvider | HostedNomicEmbeddingProvider":
    """Build the embedding provider for `config.embedding_backend`.

    Every direct `NomicEmbeddingProvider(...)` call site (`app.py`'s
    lifespan, `scripts/load_dataset.py`, `scripts/doc_indexer.py`,
    `scripts/calibrate_threshold.py`) goes through this instead, so the
    local/hosted branch lives in exactly one place rather than being
    copy-pasted at every construction site. `config` just needs the
    `embedding_backend` / `nomic_*` attributes `Settings` defines — no
    import of `config.Settings` here, to keep this module decoupled from
    the rest of the app's config shape.
    """
    if config.embedding_backend == "hosted":
        if not config.nomic_api_key:
            raise ValueError(
                "SEARCH_EMBEDDING_BACKEND=hosted requires NOMIC_API_KEY to be set in .env"
            )
        return HostedNomicEmbeddingProvider(
            api_key=config.nomic_api_key,
            text_model_name=config.nomic_text_model_name,
            vision_model_name=config.nomic_vision_model_name,
            batch_size=config.nomic_hosted_batch_size,
            timeout_s=config.nomic_hosted_timeout_s,
        )
    return NomicEmbeddingProvider(
        config.nomic_text_model_name, config.nomic_vision_model_name,
        config.nomic_query_prefix, config.nomic_document_prefix,
    )
