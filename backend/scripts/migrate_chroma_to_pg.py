"""migrate_chroma_to_pg.py — one-time bulk copy from the old Chroma server
into the new Postgres (pgvector) tables, without re-running embedding
on the archive.

Reads every `{dataset_id}__images` / `__docs` collection off a
still-running Chroma server (the one this project used before the
Postgres/pgvector migration — see STRUCTURE.md's migration note) via
`get(include=["embeddings", "metadatas"])`, paginated, and `upsert()`s
each batch straight into the matching new Postgres table via
SyncPGVectorClient — same shape DatasetRegistry.merge() already uses
to move data between collections without touching the embedding models.

Any old `__faces` collections on the source Chroma server are skipped —
face detection/clustering has been dropped from this app (see
V1_SCOPE_DECISIONS.md), so there's no Postgres table for face vectors to
land in. Delete the old Chroma data directory once you're done here if
you don't need to keep it around for reference.

This script needs the OLD `chromadb` package, which is no longer in
requirements.txt (the whole point of this migration is dropping it) — the
project's real venv shouldn't carry a permanent dependency on a database
it no longer talks to. Install it into the same venv just to run this
script once, then uninstall it:

    pip install chromadb==1.5.9
    python scripts/migrate_chroma_to_pg.py --live
    pip uninstall chromadb -y

Defaults to a dry run that only reports counts; pass --live to actually
write. Safe to re-run (upsert, keyed by id) if a run gets interrupted
partway through — already-copied rows just get overwritten with the same
values, nothing duplicates.

Usage:
  python scripts/migrate_chroma_to_pg.py                       # dry run, all datasets
  python scripts/migrate_chroma_to_pg.py --dataset family_2010 # dry run, one dataset
  python scripts/migrate_chroma_to_pg.py --live                # actually copy, all datasets
  python scripts/migrate_chroma_to_pg.py --chroma-port 9000 --live
"""
from __future__ import annotations

import sys
from pathlib import Path

# Scripts live one level below the backend root, same as every other
# script here — see e.g. delete_dataset.py's identical header.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
from collections import defaultdict

from config import Config
from services.sync_pg_vector_store import SyncPGVectorClient

_KINDS = ("images", "docs")


def _dims_for_kind(config: Config, kind: str) -> int:
    return {"images": config.pg_image_dims, "docs": config.pg_doc_dims}[kind]


def _discover_datasets(chroma_client, only_dataset: str | None) -> dict[str, dict[str, str]]:
    """Returns {dataset_id: {kind: collection_name}} by parsing every
    collection name on the old server — this is the same
    `{dataset_id}__{kind}` scheme DatasetContext already builds names
    with, so no separate manifest/registry lookup is needed."""
    by_dataset: dict[str, dict[str, str]] = defaultdict(dict)
    for collection in chroma_client.list_collections():
        name = collection.name
        for kind in _KINDS:
            suffix = f"__{kind}"
            if name.endswith(suffix):
                dataset_id = name[: -len(suffix)]
                if only_dataset and dataset_id != only_dataset:
                    break
                by_dataset[dataset_id][kind] = name
                break
    return dict(by_dataset)


def _migrate_collection(
    chroma_client, pg_client: SyncPGVectorClient,
    collection_name: str, dims: int, batch_size: int, live: bool,
) -> int:
    old = chroma_client.get_collection(name=collection_name)
    total = old.count()
    if total == 0:
        return 0

    new_store = None
    if live:
        new_store = pg_client.get_or_create_collection(name=collection_name, dims=dims)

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
                f"  ⚠ '{collection_name}': embeddings are {actual_dims}-dim but the configured "
                f"dims for this kind is {dims} — check PG_IMAGE_DIMS/PG_DOC_DIMS "
                f"in .env before trusting this migration's output."
            )

        if live:
            try:
                new_store.upsert(ids, embeddings, metadatas)
            except Exception as exc:
                print(f"\n[migrate] write failed for '{collection_name}': {exc}")
                print("[migrate] stopping here — fix the issue above (often a dims "
                      "mismatch, see the ⚠ warning if one printed) and re-run; already-"
                      "copied rows are safe (upsert), nothing needs cleaning up.")
                raise SystemExit(1) from None

        copied += len(ids)
        offset += batch_size
        print(f"  {collection_name}: {min(copied, total)}/{total}" + ("" if live else " (dry run)"))

    return copied


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--chroma-host", default="localhost", help="Old Chroma server host")
    parser.add_argument("--chroma-port", type=int, default=8000, help="Old Chroma server port")
    parser.add_argument("--chroma-ssl", action="store_true", help="Old Chroma server uses HTTPS")
    parser.add_argument("--dataset", default=None, help="Migrate only this dataset id (default: all)")
    parser.add_argument("--batch-size", type=int, default=500, help="Rows per get()/upsert() round trip")
    parser.add_argument(
        "--live", action="store_true",
        help="Actually write to Postgres. Without this flag, only reports what would be copied.",
    )
    args = parser.parse_args()

    try:
        import chromadb
    except ImportError:
        print(
            "[migrate] the `chromadb` package isn't installed — it's no longer in "
            "requirements.txt (see this script's own docstring for why). Install it "
            "just for this one-time run:\n\n    pip install chromadb==1.5.9\n"
        )
        raise SystemExit(1)

    config = Config.from_env()
    chroma_client = chromadb.HttpClient(host=args.chroma_host, port=args.chroma_port, ssl=args.chroma_ssl)

    try:
        by_dataset = _discover_datasets(chroma_client, args.dataset)
    except Exception as exc:
        print(
            f"[migrate] could not reach the old Chroma server at "
            f"{args.chroma_host}:{args.chroma_port} — is it still running? Start it "
            f"however you used to before this migration (e.g. `chroma run --path "
            f"<old chroma_data dir>`), then re-run this script."
        )
        raise SystemExit(1) from exc

    if not by_dataset:
        target = f"'{args.dataset}'" if args.dataset else "any dataset"
        print(f"[migrate] found no Chroma collections for {target} on "
              f"{args.chroma_host}:{args.chroma_port} — nothing to migrate.")
        return

    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )

    print(f"[migrate] {'LIVE — writing to Postgres' if args.live else 'dry run — reporting only'}")
    grand_total = 0
    for dataset_id, kinds in sorted(by_dataset.items()):
        print(f"\n[migrate] dataset '{dataset_id}':")
        for kind, collection_name in kinds.items():
            copied = _migrate_collection(
                chroma_client, pg_client, collection_name,
                dims=_dims_for_kind(config, kind), batch_size=args.batch_size, live=args.live,
            )
            grand_total += copied

    verb = "copied" if args.live else "would copy"
    print(f"\n[migrate] done — {verb} {grand_total} total rows across "
          f"{sum(len(k) for k in by_dataset.values())} collections in {len(by_dataset)} dataset(s).")
    if not args.live:
        print("[migrate] re-run with --live to actually write.")


if __name__ == "__main__":
    main()
