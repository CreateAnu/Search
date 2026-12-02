"""Document-photo classifier — detects a photo that's actually a picture
of a document (a scanned homework page, a printed letter, a form) rather
than a real photo (a person, a landscape, a pet), so it can eventually be
routed into Documents instead of the photo library.

See DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md for the full feature this is
the first slice of. Wired into every ingest path (upload, Drive import,
bulk local-folder indexing) via IndexingService.index_folder — see that
method — and callable directly for the manual reclassify routes too.
Whether it actually *runs* is gated by config.doc_photo_classification_enabled
(SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED, default on as of
DRIVE_LABELS_SELECTION_PLAN.md Issue 5 — see services/dataset_session.py's
get_or_build, which only passes a DocumentPhotoRouter through when that
flag is set). This docstring used to say "no callers yet... wiring
those up is a later step" — stale as of the wiring above landing; left
uncorrected for a while, it read as though the feature had never been
connected to anything, which sent at least one investigation into a
classified-photo bug down the wrong path before the real (config-flag)
cause was found.

Reuses RapidOCR (already a dependency, via services/ocr_provider.py's
RapidOcrProvider — see that class's docstring for why it replaced
pytesseract/Tesseract, 2026-08) directly on the raw uploaded image — no
new ML model, no new API, no new cost. This module builds its own
RapidOCR() engine instance rather than going through RapidOcrProvider
itself, since that class's public interface (`extract_pdf_text`) is
PDF-shaped — rasterize pages, OCR each, join the text — and has no
per-region confidence in its return value. Same underlying model/
library either way, just called directly here for the raw signal this
module actually needs.

The signal: RapidOCR's detection pass returns each recognized text
*region* (a line or a few adjacent words, not a fixed unit) together
with a confidence score for that region. This module splits each
region's text into words and treats the region's confidence as applying
to each of its words — the closest analogue to the old pytesseract-based
version's true per-word confidence, without needing a second
recognition pass. A real document photo returns many words at high
confidence; a photo of a person, pet, or landscape returns little or no
recognizable text. Two thresholds decide the cutoff — both real word
count *and* average confidence need to clear their bar, so a photo with
one or two incidentally-legible words (a sign in the background)
doesn't get misclassified as a document.
"""
from __future__ import annotations

import io
from dataclasses import dataclass

from utils.exceptions import OcrError

DEFAULT_MIN_WORDS = 12
DEFAULT_MIN_CONFIDENCE = 60.0

# Built once and reused across every classify_document_photo call —
# RapidOCR() loads its bundled ONNX models from disk on construction
# (~0.2s locally), the same "construct once, not per call" reasoning as
# RapidOcrProvider.__init__ in services/ocr_provider.py. Module-level
# rather than a class attribute since this module exposes plain
# functions, not a class, to match the plan doc's originally sketched
# `looks_like_document_photo(image_bytes) -> bool` shape.
_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as exc:
            raise OcrError(
                "document-photo classification requires the 'rapidocr_onnxruntime' "
                "package — see requirements-ocr.txt and Dockerfile for the required "
                "two-step install"
            ) from exc
        _engine = RapidOCR()
    return _engine


@dataclass(frozen=True)
class DocumentPhotoResult:
    """Full classifier output — not just the yes/no answer, so a caller
    (or a human tuning SEARCH_DOC_PHOTO_MIN_WORDS/_CONFIDENCE against
    real photos) can see *why* something was or wasn't classified as a
    document, not just the final bool."""

    is_document: bool
    word_count: int
    avg_confidence: float
    text: str  # recognized text, space-joined — cheap to keep around;
    # DocumentPhotoRouter.convert reuses this instead of re-running OCR
    # on the same image a second time (DRIVE_LABELS_SELECTION_PLAN.md
    # Issue 6).


def classify_document_photo(
    image_bytes: bytes,
    min_words: int = DEFAULT_MIN_WORDS,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> DocumentPhotoResult:
    """Run OCR on `image_bytes` and decide whether it looks like a photo
    of a document. Raises `OcrError` on unreadable image bytes or a
    missing rapidocr_onnxruntime install — a setup/input problem, not a
    "this photo isn't a document" answer, so it must not be silently
    folded into `is_document=False` here. Callers decide how to handle
    that (e.g. an ingest path might choose to treat a classification
    failure as "leave it as a photo" — that's a decision for whoever
    wires this in, not this function).

    A recognition-time failure on an image RapidOCR itself can't handle
    (as opposed to one PIL couldn't even open) is treated as "no text
    found" rather than raised — same posture RapidOcrProvider._recognize
    takes for a single bad page, since that's a property of this
    particular image, not a broken setup."""
    import numpy as np
    from PIL import Image, UnidentifiedImageError

    try:
        image = np.array(Image.open(io.BytesIO(image_bytes)).convert("RGB"))
    except (UnidentifiedImageError, OSError) as exc:
        raise OcrError(f"could not open image for document-photo classification: {exc}") from exc

    engine = _get_engine()
    try:
        result, _elapse = engine(image)
    except Exception:
        result = None

    words: list[str] = []
    confidences: list[float] = []
    if result:
        # RapidOCR returns None (not []) when it finds no text regions
        # at all — a genuinely blank/textless page. `result` is a list
        # of (box, text, confidence) per detected region here.
        for _box, region_text, region_conf in result:
            # RapidOCR's confidence is 0-1; SEARCH_DOC_PHOTO_MIN_CONFIDENCE
            # and this module's own DEFAULT_MIN_CONFIDENCE are documented
            # on tesseract's old 0-100 scale, so scale up rather than
            # changing that convention for every existing/configured
            # threshold.
            confidence_pct = float(region_conf) * 100
            for word in region_text.split():
                words.append(word)
                confidences.append(confidence_pct)

    word_count = len(words)
    avg_confidence = (sum(confidences) / word_count) if word_count else 0.0

    return DocumentPhotoResult(
        is_document=(word_count >= min_words and avg_confidence >= min_confidence),
        word_count=word_count,
        avg_confidence=avg_confidence,
        text=" ".join(words),
    )


def looks_like_document_photo(
    image_bytes: bytes,
    min_words: int = DEFAULT_MIN_WORDS,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> bool:
    """Convenience wrapper around classify_document_photo for callers
    that only need the yes/no answer, matching the plan doc's originally
    sketched `looks_like_document_photo(image_bytes) -> bool` signature."""
    return classify_document_photo(image_bytes, min_words, min_confidence).is_document
