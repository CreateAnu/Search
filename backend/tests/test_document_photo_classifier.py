"""Tests for services/document_photo_classifier.py — step 1 of
DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md. Nothing calls this classifier yet
(no ingest path, no reclassify endpoint); these tests validate its
accuracy in isolation, against a handful of synthetic test images, the
same "validate before wiring into anything" step the plan calls for.

Text is rendered with Pillow's own bundled bitmap font
(`ImageFont.load_default(size=...)`, Pillow >=10.1) rather than a system
TTF — keeps these tests portable across dev machines/CI without
depending on a font package being installed. Font size is 44 (not a
smaller size): RapidOCR recognizes per detected text *region* rather
than per word the way tesseract's `image_to_data` did, and at smaller
sizes the bundled bitmap font renders characters tightly enough that
RapidOCR's recognizer merges adjacent words together with no space
(confirmed directly — 28px reliably dropped inter-word spaces, 44px
reliably kept them). Below the classifier's word-count threshold this
would look like "one word" per line instead of several, and this
module's whole signal design (real word count vs. incidental words)
depends on that count being accurate.
"""
from __future__ import annotations

import io
import random

import pytest
from PIL import Image, ImageDraw, ImageFont

from services.document_photo_classifier import classify_document_photo, looks_like_document_photo
from utils.exceptions import OcrError


def _document_photo_bytes(lines: list[str]) -> bytes:
    """A synthetic stand-in for 'a photo of a page of text' — e.g. a
    homework page or printed letter photographed with a phone."""
    font = ImageFont.load_default(size=44)
    img = Image.new("RGB", (1000, 80 * len(lines) + 40), "white")
    draw = ImageDraw.Draw(img)
    y = 20
    for line in lines:
        draw.text((20, y), line, fill="black", font=font)
        y += 80
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _real_photo_bytes() -> bytes:
    """A synthetic stand-in for an actual photo (person/landscape/pet) —
    no text anywhere, just a gradient + noise, so OCR has nothing
    text-like to latch onto."""
    random.seed(42)
    img = Image.new("RGB", (600, 400))
    px = img.load()
    for x in range(600):
        for y in range(400):
            px[x, y] = ((x * 255) // 600, (y * 255) // 400, random.randint(0, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_classifies_a_page_of_text_as_a_document():
    image_bytes = _document_photo_bytes([
        "Board meeting minutes",
        "March fourteen twenty nineteen",
        "Called to order at seven",
        "Motion carried unanimously",
    ])
    result = classify_document_photo(image_bytes)

    assert result.is_document is True
    assert result.word_count >= 12
    assert result.avg_confidence >= 60.0
    assert "Board" in result.text


def test_classifies_a_textless_photo_as_not_a_document():
    result = classify_document_photo(_real_photo_bytes())

    assert result.is_document is False
    assert result.word_count == 0


def test_a_couple_of_incidental_words_does_not_count_as_a_document():
    """A real photo that happens to have a little legible text in it (a
    street sign, a shirt logo) shouldn't be misclassified — word count
    has to clear the threshold too, not just confidence."""
    image_bytes = _document_photo_bytes(["STOP"])
    result = classify_document_photo(image_bytes, min_words=12, min_confidence=60.0)

    assert result.word_count < 12
    assert result.is_document is False


def test_thresholds_are_configurable():
    image_bytes = _document_photo_bytes(["STOP"])
    # With min_words lowered to match, the same image now clears the bar.
    result = classify_document_photo(image_bytes, min_words=1, min_confidence=60.0)
    assert result.is_document is True


def test_looks_like_document_photo_returns_plain_bool():
    image_bytes = _document_photo_bytes([
        "Board meeting minutes",
        "March fourteen twenty nineteen",
        "Called to order at seven",
        "Motion carried unanimously",
    ])
    assert looks_like_document_photo(image_bytes) is True
    assert looks_like_document_photo(_real_photo_bytes()) is False


def test_raises_ocr_error_on_unreadable_image_bytes():
    with pytest.raises(OcrError):
        classify_document_photo(b"not an image")