"""Vector store abstraction over plain PostgreSQL + pgvector (sync, pipeline-side).

Identical shape to `services/pg_vector_store.py` — see that module's
docstring for why this runs against plain `pgvector` (HNSW index) rather
than the pgvectorscale extension (DiskANN). This file is synchronous —
backed by `psycopg_pool.ConnectionPool` instead of `AsyncConnectionPool`.
Used only by the CLI pipeline scripts under `scripts/` — same rationale
as `services/sync_vector_store.py`: one-shot/batch processes, not
concurrent request handlers, so there's no benefit to making this async.
See `pg_vector_store.py` for the design notes on the vector-literal
approach (no `register_vector`) and the where-clause translator — both
are duplicated here rather than shared, matching how this codebase
already keeps the sync/async pairs as separate modules so neither has to
guess which mode it's in.
"""
from __future__ import annotations

import re
from typing import Optional

from psycopg.types.json import Json
from psycopg_pool import ConnectionPool

from services.sync_vector_store import VectorStore  # same ABC as the Chroma adapter

_IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def _quote_identifier(name: str) -> str:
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
    """See pg_vector_store.py's _translate_condition — identical logic,
    same rationale for @> containment over ->> extraction."""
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
    """See pg_vector_store.py's _extract_contents — same non-destructive
    chunk_text -> contents extraction."""
    value = meta.get("chunk_text")
    return value if isinstance(value, str) else None


class _Collection:
    def __init__(self, name: str):
        self.name = name


class SyncPGVectorClient:
    """Sync equivalent of `chromadb.HttpClient` — owns the connection pool
    and the collection-lifecycle operations `DatasetRegistry` needs.
    Construct via `connect()`, not `__init__` directly, so the extensions
    get created before anything tries to use them.
    """

    def __init__(self, pool: ConnectionPool):
        self._pool = pool

    @classmethod
    def connect(cls, dsn: str, min_size: int = 1, max_size: int = 10, max_idle: float = 120.0) -> "SyncPGVectorClient":
        # See pg_vector_store.py's PGVectorClient.connect() for why
        # max_idle/check exist — a hosted pooler (Neon etc.) can drop an
        # idle connection server-side without this pool knowing, which
        # otherwise surfaces mid-batch as "SSL connection has been closed
        # unexpectedly" partway through a long CLI indexing run.
        pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size,
            max_idle=max_idle, check=ConnectionPool.check_connection,
        )
        with pool.connection() as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        return cls(pool)

    def close(self) -> None:
        self._pool.close()

    def get_or_create_collection(self, name: str, dims: int) -> "SyncPGVectorStore":
        table = _quote_identifier(name)
        with self._pool.connection() as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                f"id TEXT PRIMARY KEY, "
                f"metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb, "
                f"contents TEXT, "
                f"raw_bytes BYTEA, "
                f"content_type TEXT, "
                f"embedding VECTOR({int(dims)}) NOT NULL)"
            )
            # Idempotent backfill for tables that already existed before
            # `contents` was added — see pg_vector_store.py's identical line.
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS contents TEXT")
            # Same idempotent backfill for raw_bytes/content_type — see
            # pg_vector_store.py's identical lines for why.
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS raw_bytes BYTEA")
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS content_type TEXT")
            conn.execute(
                f'CREATE INDEX IF NOT EXISTS {_quote_identifier(name + "_metadata_gin")} '
                f"ON {table} USING GIN (metadata)"
            )
            conn.execute(
                f'CREATE INDEX IF NOT EXISTS {_quote_identifier(name + "_hnsw")} '
                f"ON {table} USING hnsw (embedding vector_cosine_ops)"
            )
        return SyncPGVectorStore(self._pool, name)

    def list_collections(self) -> list:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            ).fetchall()
        return [_Collection(r[0]) for r in rows]

    def delete_collection(self, name: str) -> None:
        table = _quote_identifier(name)
        with self._pool.connection() as conn:
            conn.execute(f"DROP TABLE IF EXISTS {table}")


class SyncPGVectorStore(VectorStore):
    def __init__(self, pool: ConnectionPool, table_name: str):
        self._pool = pool
        self._table = _quote_identifier(table_name)

    def count(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT COUNT(*) FROM {self._table}").fetchone()
        return row[0]

    def get(self, ids=None, where=None, include=None) -> dict:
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

        with self._pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        result: dict = {"ids": [r[0] for r in rows]}
        idx = 1
        if "embeddings" in include:
            result["embeddings"] = [_parse_vector(r[idx]) for r in rows]
            idx += 1
        if "metadatas" in include:
            result["metadatas"] = [r[idx] for r in rows]
        return result

    def query(self, embeddings, n_results, where=None, include=None) -> dict:
        include = include or ["metadatas", "distances"]
        select_cols = ["id", "embedding <=> %s::vector AS distance"]
        if "metadatas" in include:
            select_cols.append("metadata")
        if "embeddings" in include:
            select_cols.append("embedding")

        out_ids, out_dists, out_metas, out_embs = [], [], [], []
        with self._pool.connection() as conn:
            for query_embedding in embeddings:
                params: list = [_vec_literal(query_embedding)]
                sql = f"SELECT {', '.join(select_cols)} FROM {self._table}"
                if where:
                    sql += " WHERE " + _translate_condition(where, params)
                sql += " ORDER BY distance LIMIT %s"
                params.append(max(1, n_results))

                rows = conn.execute(sql, params).fetchall()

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

    def add(self, ids, embeddings, metadatas, raw_bytes: Optional[list] = None) -> None:
        """See pg_vector_store.py's `add()` for the `raw_bytes` shape —
        same `(bytes, content_type)`-per-id list, same rationale."""
        raw_bytes = raw_bytes or [None] * len(ids)
        with self._pool.connection() as conn, conn.pipeline():
            with conn.cursor() as cur:
                for _id, emb, meta, rb in zip(ids, embeddings, metadatas, raw_bytes):
                    file_bytes, content_type = rb if rb else (None, None)
                    cur.execute(
                        f"INSERT INTO {self._table} "
                        f"(id, metadata, contents, embedding, raw_bytes, content_type) "
                        f"VALUES (%s, %s, %s, %s::vector, %s, %s)",
                        (_id, Json(meta), _extract_contents(meta), _vec_literal(emb),
                         file_bytes, content_type),
                    )

    def upsert(self, ids, embeddings, metadatas, raw_bytes: Optional[list] = None) -> None:
        """See `add()` for the `raw_bytes` shape."""
        raw_bytes = raw_bytes or [None] * len(ids)
        with self._pool.connection() as conn, conn.pipeline():
            with conn.cursor() as cur:
                for _id, emb, meta, rb in zip(ids, embeddings, metadatas, raw_bytes):
                    file_bytes, content_type = rb if rb else (None, None)
                    cur.execute(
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

    def update(self, ids, metadatas) -> None:
        with self._pool.connection() as conn, conn.pipeline():
            with conn.cursor() as cur:
                for _id, meta in zip(ids, metadatas):
                    cur.execute(
                        f"UPDATE {self._table} SET metadata = %s WHERE id = %s",
                        (Json(meta), _id),
                    )

    def delete(self, ids) -> None:
        with self._pool.connection() as conn:
            conn.execute(f"DELETE FROM {self._table} WHERE id = ANY(%s)", (list(ids),))

    def get_all_with_embeddings(self) -> dict:
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT id, embedding, metadata FROM {self._table}").fetchall()
        return {
            "ids": [r[0] for r in rows],
            "embeddings": [_parse_vector(r[1]) for r in rows],
            "metadatas": [r[2] for r in rows],
        }
