"""Pre-download the local Nomic model weights, if the local embedding
backend is in use.

Without this, the *first* image/text search after a fresh deploy would
silently pause for a minute or two while Hugging Face Hub gets hit for
the first time — annoying locally, and a real risk in a container that
might have restricted egress at runtime. Run this once, up front, and
the model is already sitting in the model cache before the app ever
starts.

Only relevant for SEARCH_EMBEDDING_BACKEND=local. The default,
"hosted", calls Nomic's Atlas Embedding API at request time instead —
nothing to pre-download, so this becomes a no-op print.

Reads model names from Config/.env, same as the app itself — so if you
override SEARCH_NOMIC_TEXT_MODEL etc., this fetches the *right* models,
not just the defaults.

Idempotent: every download here is itself cache-checked, so running this
twice (e.g. once in the Docker build, once manually later) is a fast
no-op the second time.

Used by the Dockerfile's build stage. Can also be run standalone:
    python scripts/prewarm_models.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config


def main() -> None:
    config = Config.from_env()

    if config.embedding_backend == "hosted":
        # SEARCH_EMBEDDING_BACKEND=hosted -> HostedNomicEmbeddingProvider
        # calls Nomic's Atlas Embedding API at request time and never
        # loads a local Nomic model at all, so there is nothing to
        # pre-download here. This is what actually shrinks the image —
        # skipping this download means the ~870MB of Nomic weights never
        # land in a layer in the first place.
        print(
            "[prewarm] SEARCH_EMBEDDING_BACKEND=hosted — skipping local Nomic "
            "weights download (embeddings are fetched from Nomic's hosted "
            "API at request time instead).",
            flush=True,
        )
    else:
        print(f"[prewarm] {config.nomic_text_model_name} + {config.nomic_vision_model_name} ...", flush=True)
        from services.embedding_providers import NomicEmbeddingProvider

        # device="cpu" here is build-time only, just to load the weights —
        # the real device selection happens again at app startup (see
        # NomicEmbeddingProvider.__init__), so this doesn't lock the running
        # app to CPU if a GPU is actually available at runtime.
        NomicEmbeddingProvider(
            text_model_name=config.nomic_text_model_name,
            vision_model_name=config.nomic_vision_model_name,
            device="cpu",
        )
        print("[prewarm] nomic models cached.", flush=True)


if __name__ == "__main__":
    main()
