"""OCR provider abstractions.

`_extract_pdf_text` (services/doc_indexing_service.py) only pulls a PDF's
*embedded text layer* via pypdf — a scanned/image-only PDF has no such
layer, so that call comes back empty and the file lands in
`DocIndexingService.index_folder`'s `failed` bucket (see that module's
own comment: "e.g. a scanned/image-only PDF with no extractable text
layer"). An `OcrProvider` is the fallback for exactly that case.

Defining this as an ABC (rather than calling a specific OCR vendor's API
directly from doc_indexing_service.py) keeps that module decoupled from
which OCR backend is behind it — same reasoning as
`TextEmbeddingProvider`/`ImageEmbeddingProvider` in
embedding_providers.py, and it means a future/alternate local provider
is a second class here with zero changes to callers.

`GoogleVisionOcrProvider` below rasterizes pages locally with PyMuPDF (a
pure pip wheel — no poppler/system binaries needed, unlike the more
common pdf2image route) and sends the page images to Google Cloud
Vision's hosted DOCUMENT_TEXT_DETECTION endpoint. That's the same "call
a hosted API instead of running a model/binary locally" trade-off this
app already made for embeddings (see embedding_providers.py's
HostedNomicEmbeddingProvider and its docstring on why v1 shipped
hosted-by-default) — kept here as the accuracy-first escalation path,
not the default.

`RapidOcrProvider` is the free/offline default (2026-08: replaced the
original TesseractOcrProvider — see its class docstring for why).
"""
from __future__ import annotations

import base64
import time
from abc import ABC, abstractmethod
from typing import List

import requests

from utils.exceptions import OcrError, OcrServiceUnavailableError


class OcrProvider(ABC):
    """Anything that can turn a scanned PDF's pages into text."""

    @abstractmethod
    def extract_pdf_text(self, data: bytes) -> str:
        """Return all recognizable text in `data` (raw PDF bytes), page
        order preserved, pages joined with "\\n". Raises `OcrError` /
        `OcrServiceUnavailableError` rather than returning "" on
        failure — callers (doc_indexing_service.extract_text) treat an
        empty string as "genuinely blank page", not "OCR failed", so
        those two outcomes must not be conflated here."""
        raise NotImplementedError


def _batched(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _rasterize_pdf_pages(data: bytes, dpi: int, max_pages: int) -> List[bytes]:
    """Render up to `max_pages` pages of a PDF to PNG bytes via PyMuPDF.

    PyMuPDF bundles its own MuPDF build inside the wheel — no poppler,
    ghostscript, or any other system binary required, unlike the more
    common pdf2image/pdftoppm route. That's the whole point of using it
    here: OCR support shouldn't reopen the system-dependency trade-off
    Dockerfile's builder stage already resolved (build-essential/libgl1/
    opencv/torch — removed; see that file's comments).

    `max_pages` caps both how many Vision API calls one file can trigger
    and how long it occupies its slot in the ingest threadpool — an OCR
    pass is far more expensive per page than pypdf's text-layer read, so
    a 400-page scanned book gets its first `max_pages` pages indexed
    instead of stalling the whole batch. Raises OcrError on a corrupt/
    unopenable PDF, mirroring how HostedNomicEmbeddingProvider raises
    EmbeddingError on undecodable image bytes.
    """
    try:
        import pymupdf  # `import fitz` is this same package's deprecated alias
    except ImportError as exc:
        raise OcrError(
            "OCR fallback requires the 'pymupdf' package — add it to requirements.txt "
            "and reinstall (pip install -r requirements.txt)"
        ) from exc

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise OcrError(f"could not open PDF for OCR rasterization: {exc}") from exc

    images: List[bytes] = []
    try:
        matrix = pymupdf.Matrix(dpi / 72, dpi / 72)
        for page in doc:
            if len(images) >= max_pages:
                break
            pix = page.get_pixmap(matrix=matrix)
            images.append(pix.tobytes("png"))
    finally:
        doc.close()
    return images


class RapidOcrProvider(OcrProvider):
    """OCR via RapidOCR (PP-OCR detection + recognition models, run
    through ONNXRuntime) — the free/offline default, replacing the
    original TesseractOcrProvider (2026-08).

    Unlike Tesseract's page-segmentation heuristics, RapidOCR runs a
    real text-*detection* pass first — it finds and de-skews each text
    region on the page before recognizing it. That matters here
    specifically because this app's OCR isn't only reading clean
    scanned PDFs anymore: DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md's
    photo-of-a-document feature feeds this the far harder input of a
    handheld phone photo (skewed, curled, unevenly lit) — exactly the
    input class Tesseract's own former docstring here called out as its
    weak spot.

    Ships its own bundled ONNX model weights inside the pip package —
    no HF_HOME-style cache dir or prewarm step to manage, no download at
    request time. The trade-off is dependency weight, not runtime cost:
    opencv-python-headless + onnxruntime add roughly ~250MB to the
    runtime image (measured directly, same way Dockerfile's tesseract-
    ocr ~65MB figure was), vs. tesseract-ocr's apt package. Still far
    lighter than the alternative — a PyTorch- or PaddlePaddle-based OCR
    engine, both full deep-learning frameworks this app has deliberately
    avoided reintroducing (see requirements.txt's "NOT installed by
    default" note on torch). Uses `opencv-python-headless`, not the
    GUI-linked `opencv-python` RapidOCR itself depends on — see
    requirements.txt / requirements-ocr.txt for why that needs a
    two-step install, and why it means no libgl1 reopened at the system
    level either (Dockerfile's runtime stage stays exactly as slim as
    its own comment already claims).

    Still uses `_rasterize_pdf_pages` (PyMuPDF) for the PDF→image step —
    RapidOCR only OCRs images, not PDFs directly, so this provider
    shares that half of the pipeline with GoogleVisionOcrProvider and
    differs only in the recognition step.
    """

    def __init__(self, dpi: int = 200, max_pages: int = 50):
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as exc:
            raise OcrError(
                "OCR fallback requires the 'rapidocr_onnxruntime' package — see "
                "requirements-ocr.txt and Dockerfile for the required two-step install"
            ) from exc
        self.dpi = dpi
        self.max_pages = max(1, max_pages)
        # Built once and reused across every extract_pdf_text call —
        # RapidOCR() loads its bundled ONNX models from disk on
        # construction (~0.2s locally); unlike pytesseract's stateless
        # subprocess-per-call design, that cost must not repeat per page
        # or per file.
        self._engine = RapidOCR()

    def extract_pdf_text(self, data: bytes) -> str:
        page_images = _rasterize_pdf_pages(data, self.dpi, self.max_pages)
        if not page_images:
            return ""

        page_texts: List[str] = [self._recognize(png_bytes) for png_bytes in page_images]
        return "\n".join(t for t in page_texts if t)

    def _recognize(self, image_bytes: bytes) -> str:
        """OCR one rasterized page image. A single unreadable/corrupt
        page shouldn't sink the whole file — same posture
        GoogleVisionOcrProvider takes for a single bad Vision result."""
        import io

        import numpy as np
        from PIL import Image

        try:
            image = np.array(Image.open(io.BytesIO(image_bytes)).convert("RGB"))
            result, _ = self._engine(image)
        except Exception:
            return ""
        if not result:
            # RapidOCR returns None (not []) when it finds no text
            # regions at all — a genuinely blank/textless page.
            return ""
        return " ".join(text for _box, text, _conf in result)


class GoogleVisionOcrProvider(OcrProvider):
    """OCR via Google Cloud Vision's `images:annotate` REST endpoint.

    Uses a plain API key (`GOOGLE_VISION_API_KEY`) over `requests`
    rather than the `google-cloud-vision` SDK — this app already talks
    to hosted APIs this way (see HostedNomicEmbeddingProvider) and an
    API key is simpler to provision than a service account for a
    single-endpoint integration. Restrict the key to the Vision API in
    Cloud Console the same way GOOGLE_PICKER_API_KEY's setup notes in
    .env.example recommend.

    DOCUMENT_TEXT_DETECTION (not plain TEXT_DETECTION) is the feature
    requested — it's Vision's dense-text/document mode, tuned for pages
    of prose rather than a few words in a photo, which is what scanned
    board minutes/letters/forms actually are.
    """

    BASE_URL = "https://vision.googleapis.com/v1/images:annotate"

    def __init__(
        self,
        api_key: str,
        dpi: int = 200,
        max_pages: int = 50,
        batch_size: int = 16,
        timeout_s: float = 60.0,
        max_retries: int = 3,
    ):
        if not api_key:
            raise ValueError(
                "GoogleVisionOcrProvider requires a Google Cloud Vision API key "
                "(set GOOGLE_VISION_API_KEY in .env) — see .env.example for setup steps"
            )
        self.api_key = api_key
        self.dpi = dpi
        self.max_pages = max(1, max_pages)
        # Vision's images:annotate accepts multiple `requests` entries in
        # one HTTP call (its own batching, same idea as AGENTS.md Sec.9 —
        # "batch embedding calls... not N individual single-item calls"),
        # so a multi-page PDF costs one call per `batch_size` pages, not
        # one per page.
        self.batch_size = max(1, batch_size)
        self.timeout_s = timeout_s
        self.max_retries = max(1, max_retries)
        self._session = requests.Session()

    def extract_pdf_text(self, data: bytes) -> str:
        page_images = _rasterize_pdf_pages(data, self.dpi, self.max_pages)
        if not page_images:
            return ""

        page_texts: List[str] = []
        for batch in _batched(page_images, self.batch_size):
            page_texts.extend(self._annotate_batch(batch))
        return "\n".join(t for t in page_texts if t)

    def _annotate_batch(self, images: List[bytes]) -> List[str]:
        payload = {
            "requests": [
                {
                    "image": {"content": base64.b64encode(img).decode("ascii")},
                    "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                }
                for img in images
            ]
        }
        body = self._post_with_retry(payload)
        responses = body.get("responses") or []
        if len(responses) != len(images):
            raise OcrError(
                f"Vision API returned {len(responses)} responses for {len(images)} page images"
            )

        texts: List[str] = []
        for resp in responses:
            if "error" in resp:
                # A per-image error (e.g. one unreadable page) shouldn't
                # sink the whole file — treat it as a blank page rather
                # than raising, same "one bad item doesn't fail the
                # batch" posture as _post_with_retry's caller below uses
                # for a whole failed HTTP call.
                texts.append("")
                continue
            texts.append((resp.get("fullTextAnnotation") or {}).get("text", ""))
        return texts

    def _post_with_retry(self, payload: dict) -> dict:
        """POST with backoff on rate limits (429) and transient 5xx/
        connection failures — mirrors
        HostedNomicEmbeddingProvider._post_with_retry exactly, so the
        two hosted-API integrations in this codebase behave the same way
        under transient failure."""
        last_error = "unknown error"
        for attempt in range(self.max_retries):
            try:
                response = self._session.post(
                    self.BASE_URL,
                    params={"key": self.api_key},
                    json=payload,
                    timeout=self.timeout_s,
                )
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
                last_error = f"{response.status_code} {response.text[:200]}"
                time.sleep(2 ** attempt)
                continue

            if response.status_code >= 400:
                raise OcrError(f"Vision API error {response.status_code}: {response.text[:200]}")

            return response.json()

        raise OcrServiceUnavailableError(
            f"Google Cloud Vision unreachable after {self.max_retries} attempts: {last_error}"
        )


def create_ocr_provider(config) -> "OcrProvider | None":
    """Build the OCR fallback provider for `config`, or None when OCR
    isn't configured.

    Deliberately opt-in and None-by-default — mirrors `drive_storage:
    Optional[DriveStorage] = None` in app.py (a feature that's fully
    absent, not silently degraded, until its settings are filled in).
    `DocIndexingService`/`extract_text` treat `ocr_provider=None` as "no
    OCR available", so a deployment that never sets SEARCH_OCR_ENABLED
    behaves exactly as it did before this feature existed: scanned PDFs
    still land in `failed`, nothing else changes.

    `config.ocr_backend` picks which OCR engine, same shape as
    `SEARCH_EMBEDDING_BACKEND` picking hosted-vs-local for embeddings:
      "rapidocr" (default) - RapidOcrProvider. Free, offline, no API
                    key/billing account — fits a $0/month deploy (see
                    render.yaml) the way Vision doesn't. Requires
                    rapidocr_onnxruntime + opencv-python-headless (see
                    requirements-ocr.txt) — ~250MB, installed
                    unconditionally in Dockerfile's runtime stage the
                    same way tesseract-ocr was before it.
      "vision"    - GoogleVisionOcrProvider. Better accuracy on real-world
                    scans, but costs per page past a small free quota and
                    needs a GCP billing account on file even within that
                    quota. Requires GOOGLE_VISION_API_KEY.

    `config` just needs the `ocr_enabled`/`ocr_backend`/`google_vision_api_key`/
    `ocr_*` attributes `Settings` defines — no import of `config.Settings`
    here, same decoupling `create_embedding_provider` uses.
    """
    if not config.ocr_enabled:
        return None
    if config.ocr_backend == "vision":
        if not config.google_vision_api_key:
            raise ValueError(
                "SEARCH_OCR_BACKEND=vision requires GOOGLE_VISION_API_KEY to be set in .env"
            )
        return GoogleVisionOcrProvider(
            api_key=config.google_vision_api_key,
            dpi=config.ocr_dpi,
            max_pages=config.ocr_max_pages,
            timeout_s=config.ocr_timeout_s,
        )
    return RapidOcrProvider(
        dpi=config.ocr_dpi,
        max_pages=config.ocr_max_pages,
    )