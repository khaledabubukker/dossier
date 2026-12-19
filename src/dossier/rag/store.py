"""Pluggable vector store.

  sqlite     -> local and demo. Vectors in SQLite, cosine in numpy. No server.
  oracle26ai -> production. Oracle AI Database 26ai native VECTOR type and
                VECTOR_DISTANCE. Vector search is included at no extra charge.
                (Oracle renamed 23ai to 26ai; the DDL below targets 26ai.)
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from ..config import Settings
from ..config import settings as default_settings


@dataclass
class Document:
    doc_id: str
    source: str          # the citation key the agent must quote, e.g. "runbook-db-pool"
    title: str
    text: str
    metadata: dict[str, Any]


@dataclass
class Hit:
    document: Document
    score: float


class VectorStore(Protocol):
    def upsert(self, docs: list[Document], vectors: np.ndarray) -> None: ...
    def search(self, vector: np.ndarray, top_k: int, min_score: float) -> list[Hit]: ...
    def lexical_search(self, query: str, top_k: int) -> list[Hit]: ...
    def count(self) -> int: ...
    def clear(self) -> None: ...


class SqliteVectorStore:
    def __init__(self, path: Path, dimensions: int) -> None:
        self.path = path
        self.dimensions = dimensions
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        c.row_factory = sqlite3.Row
        # WAL lets readers and a writer work at once; busy_timeout makes a
        # contended write wait instead of raising "database is locked".
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def _init_db(self) -> None:
        with self._conn() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id   TEXT PRIMARY KEY,
                    source   TEXT NOT NULL,
                    title    TEXT NOT NULL,
                    text     TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    vector   BLOB NOT NULL
                )
            """)
            c.execute("CREATE INDEX IF NOT EXISTS idx_documents_source ON documents(source)")

    def upsert(self, docs: list[Document], vectors: np.ndarray) -> None:
        if not docs:
            return
        if vectors.shape[0] != len(docs):
            raise ValueError("vector count does not match document count")
        rows = [
            (d.doc_id, d.source, d.title, d.text, json.dumps(d.metadata),
             vectors[i].astype(np.float32).tobytes())
            for i, d in enumerate(docs)
        ]
        with self._conn() as c:
            c.executemany(
                "INSERT INTO documents (doc_id, source, title, text, metadata, vector) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(doc_id) DO UPDATE SET "
                "source=excluded.source, title=excluded.title, text=excluded.text, "
                "metadata=excluded.metadata, vector=excluded.vector",
                rows,
            )

    def search(self, vector: np.ndarray, top_k: int, min_score: float) -> list[Hit]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM documents").fetchall()
        if not rows:
            return []
        matrix = np.vstack([np.frombuffer(r["vector"], dtype=np.float32) for r in rows])
        query = vector.astype(np.float32).reshape(-1)
        qn = np.linalg.norm(query)
        if qn:
            query = query / qn
        scores = matrix @ query            # rows are stored already normalised
        order = np.argsort(-scores)[:top_k]
        hits: list[Hit] = []
        for i in order:
            score = float(scores[i])
            if score < min_score:
                continue
            r = rows[int(i)]
            hits.append(Hit(
                document=Document(r["doc_id"], r["source"], r["title"], r["text"],
                                  json.loads(r["metadata"])),
                score=round(score, 4),
            ))
        return hits

    def lexical_search(self, query: str, top_k: int) -> list[Hit]:
        """BM25 over stored text. Small-corpus implementation: scores in process."""
        from .lexical import BM25Index

        with self._conn() as c:
            rows = c.execute("SELECT * FROM documents").fetchall()
        if not rows:
            return []
        by_id = {r["doc_id"]: r for r in rows}
        index = BM25Index([r["doc_id"] for r in rows], [r["text"] for r in rows])
        scored = sorted(index.score(query).items(), key=lambda kv: -kv[1])[:top_k]
        hits = []
        for doc_id, score in scored:
            r = by_id[doc_id]
            hits.append(Hit(
                document=Document(r["doc_id"], r["source"], r["title"], r["text"],
                                  json.loads(r["metadata"])),
                score=round(float(score), 4),
            ))
        return hits

    def count(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM documents").fetchone()[0])

    def clear(self) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM documents")


class Oracle26aiVectorStore:
    """Oracle AI Database 26ai native vector search.

    Requires `pip install oracledb` and a reachable database. Kept out of the
    default requirements so the local build and the free demo stay lightweight.
    """

    DDL = """
        CREATE TABLE IF NOT EXISTS {table} (
            doc_id   VARCHAR2(200) PRIMARY KEY,
            source   VARCHAR2(400) NOT NULL,
            title    VARCHAR2(1000),
            text     CLOB,
            metadata CLOB CHECK (metadata IS JSON),
            embedding VECTOR({dims}, FLOAT32)
        )
    """

    def __init__(self, dsn: str, user: str, password: str, table: str, dimensions: int) -> None:
        try:
            import oracledb  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - prod-only path
            raise RuntimeError(
                "rag.store is 'oracle26ai' but the oracledb driver is not installed. "
                "Run: pip install oracledb"
            ) from exc
        self._oracledb = oracledb
        self.table = table
        self.dimensions = dimensions
        self.pool = oracledb.create_pool(user=user, password=password, dsn=dsn, min=1, max=4)
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(self.DDL.format(table=table, dims=dimensions))
            conn.commit()

    def upsert(self, docs: list[Document], vectors: np.ndarray) -> None:  # pragma: no cover
        if not docs:
            return
        sql = f"""
            MERGE INTO {self.table} t
            USING (SELECT :doc_id AS doc_id FROM dual) s ON (t.doc_id = s.doc_id)
            WHEN MATCHED THEN UPDATE SET
                source = :source, title = :title, text = :text,
                metadata = :metadata, embedding = :embedding
            WHEN NOT MATCHED THEN INSERT (doc_id, source, title, text, metadata, embedding)
                VALUES (:doc_id, :source, :title, :text, :metadata, :embedding)
        """
        rows = [
            {"doc_id": d.doc_id, "source": d.source, "title": d.title, "text": d.text,
             "metadata": json.dumps(d.metadata),
             "embedding": array_to_vector(vectors[i])}
            for i, d in enumerate(docs)
        ]
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.executemany(sql, rows)
            conn.commit()

    def search(self, vector: np.ndarray, top_k: int, min_score: float) -> list[Hit]:  # pragma: no cover
        sql = f"""
            SELECT doc_id, source, title, text, metadata,
                   1 - VECTOR_DISTANCE(embedding, :qv, COSINE) AS score
            FROM {self.table}
            ORDER BY VECTOR_DISTANCE(embedding, :qv, COSINE)
            FETCH APPROXIMATE FIRST :k ROWS ONLY
        """
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(sql, qv=array_to_vector(vector), k=top_k)
            rows = cur.fetchall()
        hits = []
        for doc_id, source, title, text, metadata, score in rows:
            if float(score) < min_score:
                continue
            hits.append(Hit(
                Document(doc_id, source, title, _read_lob(text), json.loads(_read_lob(metadata) or "{}")),
                round(float(score), 4),
            ))
        return hits

    def lexical_search(self, query: str, top_k: int) -> list[Hit]:  # pragma: no cover
        """Oracle Text CONTAINS scoring. Requires a CTXSYS text index on `text`.

        Oracle AI Database 26ai also offers unified hybrid vector search, which
        combines this with VECTOR_DISTANCE in one query; prefer that once the
        hybrid index is created.
        """
        sql = f"""
            SELECT doc_id, source, title, text, metadata, SCORE(1) AS score
            FROM {self.table}
            WHERE CONTAINS(text, :q, 1) > 0
            ORDER BY SCORE(1) DESC
            FETCH FIRST :k ROWS ONLY
        """
        terms = " OR ".join(t for t in query.split() if t.isalnum()) or query
        with self.pool.acquire() as conn, conn.cursor() as cur:
            try:
                cur.execute(sql, q=terms, k=top_k)
                rows = cur.fetchall()
            except self._oracledb.DatabaseError:
                return []   # no text index configured; vector-only retrieval
        return [
            Hit(Document(d, s, t, _read_lob(x), json.loads(_read_lob(m) or "{}")), round(float(sc), 4))
            for d, s, t, x, m, sc in rows
        ]

    def count(self) -> int:  # pragma: no cover
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM {self.table}")
            return int(cur.fetchone()[0])

    def clear(self) -> None:  # pragma: no cover
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self.table}")
            conn.commit()


def array_to_vector(vec: np.ndarray) -> Any:
    import array as _array
    return _array.array("f", vec.astype(np.float32).tolist())


def _read_lob(value: Any) -> str:  # pragma: no cover
    return value.read() if hasattr(value, "read") else (value or "")


def build_store(settings: Settings | None = None, dimensions: int | None = None) -> VectorStore:
    s = settings or default_settings()
    dims = dimensions or int(s.get("embeddings.dimensions", 384))
    kind = str(s.get("rag.store", "sqlite"))
    if kind == "oracle26ai":
        return Oracle26aiVectorStore(
            dsn=s.secret(s.get("rag.oracle.dsn_env")) or "",
            user=s.secret(s.get("rag.oracle.user_env")) or "",
            password=s.secret(s.get("rag.oracle.password_env")) or "",
            table=str(s.get("rag.oracle.table", "incident_knowledge")),
            dimensions=dims,
        )
    return SqliteVectorStore(s.writable_path("rag.sqlite_path", "./data/vectors.db"), dims)
