"""Vector store abstraction over plain PostgreSQL + pgvector (async, API-side).

Drop-in replacement for `services/vector_store.py`'s `ChromaVectorStore`,
behind the *same* `VectorStore` ABC imported from that module —
`DatasetRegistry`, `DatasetSessionManager`, and every service/route above
them are unchanged by this swap, per that module's own docstring: "the
storage backend (e.g. Chroma, Qdrant, pgvector) can be swapped by writing
one new adapter, with zero changes to the services or routes that use it."

Runs against a plain local Postgres + the `pgvector` extension — NOT
pgvectorscale. pgvectorscale's DiskANN index is a separate Rust/pgrx
extension that isn't apt-installable and isn't in this deployment (no
Docker here, per the actual local setup this was built against); DiskANN
mainly earns its keep on datasets too big to fit in RAM anyway, which
this archive (well under 100GB) isn't close to. ANN search instead uses
pgvector's own built-in `hnsw` index type — same `<=>` cosine-distance
operator, same query shape, just a different index under the hood.
Requires pgvector >= 0.5.0 (when `hnsw` was added); `ivfflat` is the
fallback on older pgvector but isn't used here.

One Postgres table per Chroma "collection" (dataset_id + kind, e.g.
`family_2010__images`), created lazily the first time it's opened —
mirrors `get_or_create_collection()` exactly, including the fact that a
`dims` value has to be supplied at creation time (Chroma inferred this
from the first `add()` call; Postgres needs it in the column type up
front, so the caller — `DatasetRegistry` — passes it in; see
`config.py`'s `pg_image_dims` / `pg_doc_dims`).

Deliberately does NOT use `register_vector`/`register_vector_async` from
the `pgvector` package: those register a global type dumper for the plain
Python `list` on the connection, which would also intercept the ordinary
Python lists this module already sends for `$in` where-clause arrays
(e.g. folder_name IN (...)) — silently trying to serialize them as
`vector` literals instead of Postgres arrays. Vectors are instead
sent/received as plain `vector` text literals (`'[0.1,0.2,...]'`, which
is valid pgvector input syntax) and cast explicitly with `::vector` in
SQL — no extra runtime dependency (`pip install pgvector` not needed,
only the Postgres extension), no ambient adapter surprises.
"""
from __future__ import annotations

import re
from typing import Optional

from psycopg.types.json import Json
from psycopg_pool import AsyncConnectionPool

from services.vector_store import VectorStore  # same ABC as the Chroma adapter

_IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def _quote_identifier(name: str) -> str:
    """Table/index names can't be bound as query params — validate against
    an allowlist pattern (alnum/underscore/hyphen only — no quotes,
    semicolons, or spaces) and quote, rather than string-format untrusted
    input straight into SQL. `name` here is always a collection name built
    by DatasetRegistry from a validated dataset_id (see
    `_DATASET_ID_PATTERN` there), never raw user input, but this is the
    cheap belt-and-suspenders check for it."""
    if not _IDENTIFIER_PATTERN.match(name):
        raise ValueError(f"unsafe table/index identifier: {name!r}")
    return f'"{name}"'


def _vec_literal(embedding) -> str:
    return "[" + ",".join(repr(float(x)) for x in embedding) + "]"


def _parse_vector(raw) -> Optional[list]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        return list(raw)
    raw = raw.strip("[]")
    return [float(x) for x in raw.split(",")] if raw else []


def _translate_condition(cond: dict, params: list) -> str:
    """Translate a Chroma-style where-dict into a SQL fragment over the
    JSONB `metadata` column, appending bind params (in left-to-right
    textual order) to `params`. Supports exactly the operators this
    codebase actually uses (grep confirms no others appear anywhere):
    bare equality, `$eq`, `$in`, and `$and`.

    Uses `@>` containment (`metadata @> '{"field": "value"}'`) rather than
    `->> ... =` extraction — not just style: a GIN index on a jsonb column
    (see `_metadata_gin` below) actually accelerates `@>` containment
    queries; it does nothing for `->>` extraction-then-compare, which
    always falls back to a full scan regardless of the index. Values are
    passed through as their native Python type (not stringified) since
    containment match requires the same JSON type that was stored —
    every metadata value in this codebase is a plain string in practice,
    but forcing str() here would silently break matching for any future
    field stored as a number or bool.
    """
    if "$and" in cond:
        return "(" + " AND ".join(_translate_condition(c, params) for c in cond["$and"]) + ")"
    if "$or" in cond:
        return "(" + " OR ".join(_translate_condition(c, params) for c in cond["$or"]) + ")"
    (field, spec), = cond.items()
    if isinstance(spec, dict):
        if "$eq" in spec:
            params.append(Json({field: spec["$eq"]}))
            return "metadata @> %s::jsonb"
        if "$in" in spec:
            sub_clauses = []
            for v in spec["$in"]:
                params.append(Json({field: v}))
                sub_clauses.append("metadata @> %s::jsonb")
            return "(" + " OR ".join(sub_clauses) + ")"
        raise ValueError(f"unsupported where operator(s): {list(spec)}")
    params.append(Json({field: spec}))
    return "metadata @> %s::jsonb"


def _extract_contents(meta: dict) -> Optional[str]:
    """Pulls doc-chunk text into the dedicated `contents` column for direct
    SQL readability (`SELECT id, contents FROM ...` instead of digging
    through `metadata->>'chunk_text'`) — see DocIndexingService, the only
    writer that sets this key. Non-destructive: `chunk_text` stays in
    `metadata` too, so nothing that already reads it needs to change.
    Images have no equivalent text and just get `contents = NULL`,
    which is normal for an optional column, not an error.
    """
    value = meta.get("chunk_text")
    return value if isinstance(value, str) else None


class _Collection:
    """Minimal stand-in for chromadb's collection-listing entries — only
    `.name` is read, by `DatasetRegistry.dataset_exists()`."""

    def __init__(self, name: str):
        self.name = name


class PGVectorClient:
    """Async equivalent of `chromadb.AsyncHttpClient` — owns the connection
    pool and the handful of collection-lifecycle operations
    `DatasetRegistry` needs: `get_or_create_collection` /
    `list_collections` / `delete_collection`. Construct via `connect()`,
    not `__init__` directly, so the extensions get created and the pool
    gets opened before anything tries to use it.
    """

    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    @property
    def pool(self) -> AsyncConnectionPool:
        """The shared connection pool, for callers that need a table
        outside the vector-collection pattern above — e.g.
        services/drive_credentials_store.py's plain (non-vector)
        user_drive_credentials table, and services/tenancy/tenancy_store.py's
        users/tenants/tenant_members/drive_connections tables. Same
        pool, same lifecycle (opened/closed by app.py's lifespan), just
        not routed through get_or_create_collection since none of
        those are a `VectorStore`."""
        return self._pool

    @classmethod
    async def connect(cls, dsn: str, min_size: int = 1, max_size: int = 10, max_idle: float = 120.0) -> "PGVectorClient":
        pool = AsyncConnectionPool(
            dsn, min_size=min_size, max_size=max_size, open=False,
            # `max_idle`: recycle a connection that's sat idle this long,
            # rather than waiting to discover — mid-query — that a remote
            # pooler (Neon etc.) already dropped it server-side. `check`:
            # belt-and-suspenders for the connection that goes bad *before*
            # its turn to be recycled — psycopg_pool runs this against every
            # connection right before handing it out, and transparently
            # swaps in a fresh one if it fails, instead of letting the
            # caller hit "SSL connection has been closed unexpectedly".
            # See config.py's pg_pool_max_idle_seconds for why 120s.
            max_idle=max_idle,
            check=AsyncConnectionPool.check_connection,
        )
        await pool.open()
        async with pool.connection() as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def get_or_create_collection(self, name: str, dims: int) -> "PGVectorStore":
        table = _quote_identifier(name)
        async with self._pool.connection() as conn:
            await conn.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                f"id TEXT PRIMARY KEY, "
                f"metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb, "
                f"contents TEXT, "
                f"raw_bytes BYTEA, "
                f"content_type TEXT, "
                f"embedding VECTOR({int(dims)}) NOT NULL)"
            )
            # Idempotent — for a table that already existed before `contents`
            # was added, this backfills the column (NULL on old rows) rather
            # than requiring a separate manual migration step. A no-op on a
            # table CREATE TABLE just made, which already has the column.
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS contents TEXT")
            # Same idempotent backfill for raw_bytes/content_type — added
            # later so the original file (image or document) lives in the
            # same row as its embedding/metadata, instead of only on disk.
            # NULL on rows written before this existed; those get
            # backfilled the next time that record is re-indexed.
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS raw_bytes BYTEA")
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS content_type TEXT")
            await conn.execute(
                f'CREATE INDEX IF NOT EXISTS {_quote_identifier(name + "_metadata_gin")} '
                f"ON {table} USING GIN (metadata)"
            )
            await conn.execute(
                f'CREATE INDEX IF NOT EXISTS {_quote_identifier(name + "_hnsw")} '
                f"ON {table} USING hnsw (embedding vector_cosine_ops)"
            )
        return PGVectorStore(self._pool, name)

    async def list_collections(self) -> list:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
            rows = await cur.fetchall()
        return [_Collection(r[0]) for r in rows]

    async def delete_collection(self, name: str) -> None:
        table = _quote_identifier(name)
        async with self._pool.connection() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {table}")


class PGVectorStore(VectorStore):
    """Adapter around one Postgres table, implementing the same
    `VectorStore` interface `ChromaVectorStore` does."""

    def __init__(self, pool: AsyncConnectionPool, table_name: str):
        self._pool = pool
        self._table = _quote_identifier(table_name)

    async def count(self) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT COUNT(*) FROM {self._table}")
            row = await cur.fetchone()
        return row[0]

    async def get(self, ids=None, where=None, include=None) -> dict:
        include = include or []
        cols = ["id"]
        if "embeddings" in include:
            cols.append("embedding")
        if "metadatas" in include:
            cols.append("metadata")

        clauses: list[str] = []
        params: list = []
        if ids is not None:
            clauses.append("id = ANY(%s)")
            params.append(list(ids))
        if where:
            clauses.append(_translate_condition(where, params))

        sql = f"SELECT {', '.join(cols)} FROM {self._table}"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)

        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()

        result: dict = {"ids": [r[0] for r in rows]}
        idx = 1
        if "embeddings" in include:
            result["embeddings"] = [_parse_vector(r[idx]) for r in rows]
            idx += 1
        if "metadatas" in include:
            result["metadatas"] = [r[idx] for r in rows]
        return result

    async def match_descriptions(self, terms: list, limit: int = 100) -> dict:
        """Rows whose `description` contains every term, case-insensitive
        (see services/description_search.py for why this exists)."""
        from services.description_search import like_patterns
        if not terms:
            return {"ids": [], "metadatas": []}
        sql = (
            f"SELECT id, metadata FROM {self._table} "
            "WHERE metadata->>'description' ILIKE ALL (%s::text[]) "
            "ORDER BY id LIMIT %s"
        )
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (like_patterns(terms), int(limit)))
            rows = await cur.fetchall()
        return {"ids": [r[0] for r in rows], "metadatas": [r[1] for r in rows]}

    async def query(self, embeddings, n_results, where=None, include=None) -> dict:
        include = include or ["metadatas", "distances"]
        select_cols = ["id", "embedding <=> %s::vector AS distance"]
        if "metadatas" in include:
            select_cols.append("metadata")
        if "embeddings" in include:
            select_cols.append("embedding")

        out_ids, out_dists, out_metas, out_embs = [], [], [], []
        async with self._pool.connection() as conn:
            for query_embedding in embeddings:
                params: list = [_vec_literal(query_embedding)]
                sql = f"SELECT {', '.join(select_cols)} FROM {self._table}"
                if where:
                    sql += " WHERE " + _translate_condition(where, params)
                sql += " ORDER BY distance LIMIT %s"
                params.append(max(1, n_results))

                cur = await conn.execute(sql, params)
                rows = await cur.fetchall()

                out_ids.append([r[0] for r in rows])
                out_dists.append([r[1] for r in rows])
                idx = 2
                if "metadatas" in include:
                    out_metas.append([r[idx] for r in rows])
                    idx += 1
                if "embeddings" in include:
                    out_embs.append([_parse_vector(r[idx]) for r in rows])

        result: dict = {"ids": out_ids}
        if "distances" in include:
            result["distances"] = out_dists
        if "metadatas" in include:
            result["metadatas"] = out_metas
        if "embeddings" in include:
            result["embeddings"] = out_embs
        return result

    async def add(self, ids, embeddings, metadatas, raw_bytes: Optional[list] = None) -> None:
        # Pipeline mode batches these into far fewer network round trips
        # than one `execute()` + `await` per row — matters here since
        # callers already hand this method whole `ingest_batch_size`
        # (default 500) batches at a time.
        #
        # `raw_bytes`, if given, must be the same length as `ids` — each
        # element either `None` (no file bytes for that record, e.g. a doc
        # chunk after the first) or a `(bytes, content_type)` pair holding
        # the original file's bytes, so the record's row is self-contained
        # (embedding + metadata + the actual file) without depending on
        # anything still being on disk at `metadata["filepath"]`.
        raw_bytes = raw_bytes or [None] * len(ids)
        async with self._pool.connection() as conn, conn.pipeline():
            async with conn.cursor() as cur:
                for _id, emb, meta, rb in zip(ids, embeddings, metadatas, raw_bytes):
                    file_bytes, content_type = rb if rb else (None, None)
                    await cur.execute(
                        f"INSERT INTO {self._table} "
                        f"(id, metadata, contents, embedding, raw_bytes, content_type) "
                        f"VALUES (%s, %s, %s, %s::vector, %s, %s)",
                        (_id, Json(meta), _extract_contents(meta), _vec_literal(emb),
                         file_bytes, content_type),
                    )

    async def upsert(self, ids, embeddings, metadatas, raw_bytes: Optional[list] = None) -> None:
        """See `add()` for the `raw_bytes` shape."""
        raw_bytes = raw_bytes or [None] * len(ids)
        async with self._pool.connection() as conn, conn.pipeline():
            async with conn.cursor() as cur:
                for _id, emb, meta, rb in zip(ids, embeddings, metadatas, raw_bytes):
                    file_bytes, content_type = rb if rb else (None, None)
                    await cur.execute(
                        f"INSERT INTO {self._table} "
                        f"(id, metadata, contents, embedding, raw_bytes, content_type) "
                        f"VALUES (%s, %s, %s, %s::vector, %s, %s) "
                        f"ON CONFLICT (id) DO UPDATE SET "
                        f"metadata = EXCLUDED.metadata, contents = EXCLUDED.contents, "
                        f"embedding = EXCLUDED.embedding, raw_bytes = EXCLUDED.raw_bytes, "
                        f"content_type = EXCLUDED.content_type",
                        (_id, Json(meta), _extract_contents(meta), _vec_literal(emb),
                         file_bytes, content_type),
                    )

    async def update(self, ids, metadatas) -> None:
        async with self._pool.connection() as conn, conn.pipeline():
            async with conn.cursor() as cur:
                for _id, meta in zip(ids, metadatas):
                    await cur.execute(
                        f"UPDATE {self._table} SET metadata = %s WHERE id = %s",
                        (Json(meta), _id),
                    )

    async def update_embeddings(self, ids, embeddings, metadatas) -> None:
        """New vector + new metadata for rows that already exist; the
        file bytes (raw_bytes/content_type) are deliberately left alone —
        see VectorStore.update_embeddings for why this isn't `upsert`."""
        async with self._pool.connection() as conn, conn.pipeline():
            async with conn.cursor() as cur:
                for _id, emb, meta in zip(ids, embeddings, metadatas):
                    await cur.execute(
                        f"UPDATE {self._table} SET embedding = %s::vector, metadata = %s, contents = %s "
                        f"WHERE id = %s",
                        (_vec_literal(emb), Json(meta), _extract_contents(meta), _id),
                    )

    async def delete(self, ids) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(f"DELETE FROM {self._table} WHERE id = ANY(%s)", (list(ids),))

    async def get_all_with_embeddings(self) -> dict:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT id, embedding, metadata FROM {self._table}")
            rows = await cur.fetchall()
        return {
            "ids": [r[0] for r in rows],
            "embeddings": [_parse_vector(r[1]) for r in rows],
            "metadatas": [r[2] for r in rows],
        }
