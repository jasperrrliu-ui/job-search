"""Source-preserving JD chunks in pgvector, alongside existing job retrieval."""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Callable

VERSION = "jd-chunks-1500-overlap-200-gemini-v1"
MODEL = "gemini-embedding-001"
REGION = "us-central1"
DIMENSIONS = 768
COLUMNS = ("snapshot_id", "job_id", "chunk_index", "start_char", "end_char", "text",
           "content_hash", "embedding_title", "embedding_model", "embedding_region",
           "dimensions", "chunk_version")


def corpus_chunks(jobs: list[dict]) -> list[dict]:
    """Slice one validated snapshot into 1500-character windows, overlapping 200."""
    if not jobs or any(not isinstance(job.get("snapshot_id"), str)
                       or not job["snapshot_id"].strip() for job in jobs) \
            or len({job["snapshot_id"] for job in jobs}) != 1:
        raise ValueError("Supply one nonempty snapshot")
    if any(not isinstance(job.get("job_id"), str) or not job["job_id"].strip() for job in jobs):
        raise ValueError("Supply a nonempty job_id for every job")
    if len({job["job_id"] for job in jobs}) != len(jobs):
        raise ValueError("Duplicate job_id")
    chunks = []
    for job in sorted(jobs, key=lambda row: row["job_id"]):
        text = job.get("description_text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"Empty description for {job['job_id']}")
        if not isinstance(job.get("title"), str) or not job["title"].strip():
            raise ValueError(f"Empty title for {job['job_id']}")
        digest = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
        if job.get("content_hash") != digest:
            raise ValueError(f"Incorrect content_hash for {job['job_id']}")
        start, index = 0, 0
        while start < len(text):
            end = min(start + 1500, len(text))
            chunks.append({"snapshot_id": job["snapshot_id"], "job_id": job["job_id"],
                           "chunk_index": index, "start_char": start, "end_char": end,
                           "text": text[start:end], "content_hash": digest,
                           "embedding_title": job["title"], "embedding_model": MODEL,
                           "embedding_region": REGION, "dimensions": DIMENSIONS,
                           "chunk_version": VERSION})
            if end == len(text):
                break
            start, index = end - 200, index + 1
    return chunks


def vector_literal(values: list[float]) -> str:
    if len(values) != DIMENSIONS or not all(type(value) in (int, float) and math.isfinite(value)
                                          for value in values):
        raise ValueError(f"Embedding must contain {DIMENSIONS} finite numbers")
    if not any(values):
        raise ValueError("Zero embedding has no cosine similarity")
    return "[" + ",".join(str(float(value)) for value in values) + "]"


def _connect(database_url: str):
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(database_url, row_factory=dict_row, autocommit=True)


def prepare(database_url: str, jobs: list[dict],
            embed_document: Callable[[str, str], list[float]]) -> dict:
    """Reuse current jobs; finish embeddings before atomically replacing each job."""
    expected = corpus_chunks(jobs)
    grouped = defaultdict(list)
    for chunk in expected:
        grouped[chunk["job_id"]].append(chunk)
    snapshot = jobs[0]["snapshot_id"]
    columns = ", ".join(COLUMNS)
    embedded = reused = 0
    with _connect(database_url) as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        db.execute("""
            CREATE TABLE IF NOT EXISTS careergraph_jd_chunks (
                snapshot_id text NOT NULL, job_id text NOT NULL, chunk_index integer NOT NULL,
                start_char integer NOT NULL, end_char integer NOT NULL, text text NOT NULL,
                content_hash text NOT NULL, embedding_title text NOT NULL,
                embedding_model text NOT NULL, embedding_region text NOT NULL,
                dimensions integer NOT NULL, chunk_version text NOT NULL,
                embedding public.vector(768) NOT NULL,
                PRIMARY KEY (snapshot_id, job_id, chunk_index)
            )
        """)
        existing = defaultdict(list)
        for row in db.execute(f"SELECT {columns} FROM careergraph_jd_chunks "
                              "WHERE snapshot_id = %s AND job_id = ANY(%s) "
                              "ORDER BY job_id, chunk_index", (snapshot, list(grouped))):
            existing[row["job_id"]].append(row)
        placeholders = ", ".join(f"%({column})s" for column in COLUMNS)
        for job_id, chunks in grouped.items():
            if existing[job_id] == chunks:
                reused += len(chunks)
                continue
            rows = [{**chunk, "embedding": vector_literal(
                embed_document(chunk["text"], chunk["embedding_title"]))} for chunk in chunks]
            # Provider failures must leave the previous complete job available.
            with db.transaction():
                db.execute("DELETE FROM careergraph_jd_chunks WHERE snapshot_id = %s AND job_id = %s",
                           (snapshot, job_id))
                with db.cursor() as cursor:
                    cursor.executemany(f"INSERT INTO careergraph_jd_chunks ({columns}, embedding) "
                                       f"VALUES ({placeholders}, %(embedding)s::public.vector)", rows)
            embedded += len(rows)
            print(f"Indexed {job_id}: {len(rows)} source chunks", flush=True)
    return {"jobs": len(jobs), "chunks": len(expected), "embedded": embedded, "reused": reused}


def retrieve(database_url: str, jobs: list[dict], job_ids: list[str], query_vector: list[float]) -> dict:
    """Return two best chunks per selected job, without changing shortlist order."""
    query = vector_literal(query_vector)
    expected = corpus_chunks(jobs)
    if len(set(job_ids)) != len(job_ids) or set(job_ids) - {job["job_id"] for job in jobs}:
        raise ValueError("Selected job IDs must be unique and belong to the current snapshot")
    result = {"version": VERSION, "model": MODEL, "region": REGION,
              "dimensions": DIMENSIONS, "chunks": []}
    if not job_ids:
        return result
    expected = [chunk for chunk in expected if chunk["job_id"] in set(job_ids)]
    snapshot = jobs[0]["snapshot_id"]
    with _connect(database_url) as db, db.transaction():
        # Validate and retrieve from the same snapshot if indexing runs concurrently.
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if db.execute("SELECT to_regclass('careergraph_jd_chunks') AS name").fetchone()["name"] is None:
            raise ValueError("Chunk index is missing; run retrieve.py prepare-rag")
        stored = db.execute(f"SELECT {', '.join(COLUMNS)} FROM careergraph_jd_chunks "
                            "WHERE snapshot_id = %s AND job_id = ANY(%s) "
                            "ORDER BY job_id, chunk_index", (snapshot, job_ids)).fetchall()
        if stored != expected:
            raise ValueError("Chunk index is missing, stale, or incomplete; run retrieve.py prepare-rag")
        result["chunks"] = db.execute("""
            WITH distances AS (
                SELECT job_id, snapshot_id, chunk_index, start_char, end_char, text, content_hash,
                       embedding <=> %s::public.vector AS distance
                FROM careergraph_jd_chunks WHERE snapshot_id = %s AND job_id = ANY(%s)
            ), ranked AS (
                SELECT *, row_number() OVER (PARTITION BY job_id ORDER BY distance, chunk_index) AS rn
                FROM distances
            )
            SELECT job_id, snapshot_id, chunk_index, start_char, end_char, text, content_hash,
                   1 - distance AS similarity
            FROM ranked WHERE rn <= 2 ORDER BY array_position(%s::text[], job_id), distance, chunk_index
        """, (query, snapshot, job_ids, job_ids)).fetchall()
    return result
