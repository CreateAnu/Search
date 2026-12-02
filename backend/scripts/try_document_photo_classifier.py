#!/usr/bin/env python3
"""Manual check for services/document_photo_classifier.py against real
photos. Nothing in the running app calls the classifier yet (no upload
endpoint, no ingest-path wiring — see DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md,
still steps 3-4 ahead), so this is the only way to try it before that
exists.

Usage (from backend/, with requirements.txt + requirements-ocr.txt installed):
    python scripts/try_document_photo_classifier.py photo1.jpg photo2.jpg ...

No .env needed — SEARCH_DOC_PHOTO_MIN_WORDS/_MIN_CONFIDENCE both have
working defaults (12 / 60.0). Set them in your environment first (or
edit the constants in config.py) to try different thresholds without
touching this script.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo's backend/ on sys.path

from services.document_photo_classifier import classify_document_photo  # noqa: E402


def main() -> None:
    if len(sys.argv) < 2:
        print(f"usage: {sys.argv[0]} <image path> [image path ...]")
        raise SystemExit(1)

    # Same env vars config.py reads, same defaults — this script doesn't
    # need the full Settings/pydantic machinery just to try two numbers.
    min_words = int(os.environ.get("SEARCH_DOC_PHOTO_MIN_WORDS", "12"))
    min_confidence = float(os.environ.get("SEARCH_DOC_PHOTO_MIN_CONFIDENCE", "60.0"))
    print(f"(thresholds: min_words={min_words}, min_confidence={min_confidence})\n")

    for path in sys.argv[1:]:
        image_bytes = Path(path).read_bytes()
        result = classify_document_photo(
            image_bytes, min_words=min_words, min_confidence=min_confidence,
        )
        verdict = "DOCUMENT" if result.is_document else "photo"
        preview = result.text[:120] + ("…" if len(result.text) > 120 else "")
        print(path)
        print(f"  verdict:        {verdict}")
        print(f"  word_count:     {result.word_count}")
        print(f"  avg_confidence: {result.avg_confidence:.1f}")
        print(f"  text preview:   {preview!r}")
        print()


if __name__ == "__main__":
    main()