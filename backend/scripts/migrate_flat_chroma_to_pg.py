"""migrate_flat_chroma_to_pg.py — one-time bulk copy from an OLD, flat
Chroma store (pre-dates the {dataset_id}__images/__docs naming scheme —
e.g. Smart_PY2.0-era collections like `clip_image_collection` /
`doc_embeddings`) into ONE named dataset in the new Postgres/pgvector
backend.

Why this is a separate script from scripts/migrate_chroma_to_pg.py: that
one discovers datasets by parsing `{dataset_id}__{kind}` suffixes off
collection names — which only works for stores already organized under
the multi-dataset DatasetRegistry scheme. A flat old store was never
split into datasets in the first place (any per-event filtering lived in
each row's `folder_name` metadata, not in separate collections), so
there's no dataset_id to discover — you have to say what to call it.
This script also reads the old store directly via
`chromadb.PersistentClient(path=...)` rather than over HTTP, so you
don't even need `chroma run` running first — just the folder path
`find_chroma_data.py` gave you.

Any old `face_embeddings` collection in the source store is not
migrated — face detection/clustering has been dropped from this app (see
V1_SCOPE_DECISIONS.md), so there's no Postgres table for face vectors to
land in.

Needs the OLD `chromadb` package temporarily, same as the other
migration script:

    pip install chromadb==1.5.9

Defaults to a dry run that only reports counts; pass --live to actually
write. Safe to re-run (upsert, keyed by id) if interrupted partway.

Usage:
  # dry run, using the default old collection names (clip_image_collection /
  # doc_embeddings) -- override with --*-collection if yours differ
  python scripts/migrate_flat_chroma_to_pg.py --chroma-path "C:\\Users\\anura\\OneDrive\\Desktop\\Smart PY-2.0\\embeddings\\chroma_clip_db" --dataset archive

  # actually write
  python scripts/migrate_flat_chroma_to_pg.py --chroma-path "...\\chroma_clip_db" --dataset archive --live

  # a store that only has docs, under a different collection name
  python scripts/migrate_flat_chroma_to_pg.py --chroma-path "...\\chroma_doc_db" --dataset founders-day --images-collection "" --docs-collection founders_day_collection --live
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse

from config import Config
from services.sync_dataset_registry import _validate_dataset_id
from services.sync_pg_vector_store import SyncPGVectorClient


def _dims_for_kind(config: Config, kind: str) -> int:
    return {"images": config.pg_image_dims, "docs": config.pg_doc_dims}[kind]


def _migrate_one(
    chroma_client, pg_client: SyncPGVectorClient,
    old_collection_name: str, new_collection_name: str, dims: int,
    batch_size: int, live: bool,
) -> int:
    try:
        old = chroma_client.get_collection(name=old_collection_name)
    except Exception:
        print(f"  '{old_collection_name}': not found in this store — skipping.")
        return 0

    total = old.count()
    if total == 0:
        print(f"  '{old_collection_name}': 0 rows — skipping.")
        return 0

    new_store = None
    if live:
        new_store = pg_client.get_or_create_collection(name=new_collection_name, dims=dims)

    copied = 0
    offset = 0
    while offset < total:
        batch = old.get(limit=batch_size, offset=offset, include=["embeddings", "metadatas"])
        ids = batch["ids"]
        embeddings = batch["embeddings"]
        metadatas = batch["metadatas"]
        if not ids:
            break

        actual_dims = len(embeddings[0]) if len(embeddings) > 0 else None
        if actual_dims is not None and actual_dims != dims:
            print(
                f"  ⚠ '{old_collection_name}': embeddings are {actual_dims}-dim but the "
                f"configured dims for this kind is {dims} — check PG_IMAGE_DIMS/"
                f"PG_DOC_DIMS in .env before trusting this migration's output."
            )

        if live:
            try:
                new_store.upsert(ids, embeddings, metadatas)
            except Exception as exc:
                print(f"\n[migrate-flat] write failed for '{old_collection_name}': {exc}")
                print("[migrate-flat] stopping here — fix the issue above (often a dims "
                      "mismatch, see the ⚠ warning if one printed) and re-run; already-"
                      "copied rows are safe (upsert), nothing needs cleaning up.")
                raise SystemExit(1) from None

        copied += len(ids)
        offset += batch_size
        print(f"  '{old_collection_name}' -> '{new_collection_name}': "
              f"{min(copied, total)}/{total}" + ("" if live else " (dry run)"))

    return copied


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--chroma-path", required=True, help="Folder containing the old store's chroma.sqlite3")
    parser.add_argument("--dataset", required=True, help="Dataset id to create/use in the new backend")
    parser.add_argument("--images-collection", default="clip_image_collection",
                         help="Old collection name for images (empty string to skip)")
    parser.add_argument("--docs-collection", default="doc_embeddings",
                         help="Old collection name for docs (empty string to skip)")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument(
        "--live", action="store_true",
        help="Actually write to Postgres. Without this flag, only reports what would be copied.",
    )
    args = parser.parse_args()

    try:
        import chromadb
    except ImportError:
        print(
            "[migrate-flat] the `chromadb` package isn't installed. Install it just for "
            "this one-time run:\n\n    pip install chromadb==1.5.9\n"
        )
        raise SystemExit(1)

    try:
        dataset_id = _validate_dataset_id(args.dataset)
    except Exception as exc:
        print(f"[migrate-flat] {exc}")
        raise SystemExit(1)

    chroma_path = Path(args.chroma_path)
    if not (chroma_path / "chroma.sqlite3").exists():
        print(f"[migrate-flat] no chroma.sqlite3 found directly inside '{chroma_path}' — "
              f"double check this is the exact folder find_chroma_data.py printed.")
        raise SystemExit(1)

    # No server needed — reading straight off disk, same as find_chroma_data.py does.
    chroma_client = chromadb.PersistentClient(path=str(chroma_path))

    config = Config.from_env()
    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )

    print(f"[migrate-flat] {'LIVE — writing to Postgres' if args.live else 'dry run — reporting only'}")
    print(f"[migrate-flat] source: {chroma_path}")
    print(f"[migrate-flat] target dataset id: '{dataset_id}'\n")

    grand_total = 0
    for kind, old_name in (
        ("images", args.images_collection),
        ("docs", args.docs_collection),
    ):
        if not old_name:
            continue
        new_name = f"{dataset_id}__{kind}"
        grand_total += _migrate_one(
            chroma_client, pg_client, old_name, new_name,
            dims=_dims_for_kind(config, kind), batch_size=args.batch_size, live=args.live,
        )

    verb = "copied" if args.live else "would copy"
    print(f"\n[migrate-flat] done — {verb} {grand_total} total rows into dataset '{dataset_id}'.")
    if not args.live:
        print("[migrate-flat] re-run with --live to actually write.")


if __name__ == "__main__":
    main()
