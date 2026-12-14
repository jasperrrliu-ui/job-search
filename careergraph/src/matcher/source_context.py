"""Validate retrieved employer text before it reaches the resume judge."""

from __future__ import annotations

import hashlib
import math

from models import Job


CONTEXT_METADATA = {
    "version": "jd-chunks-1500-overlap-200-gemini-v1",
    "model": "gemini-embedding-001",
    "region": "us-central1",
    "dimensions": 768,
}
CHUNK_FIELDS = {"job_id", "snapshot_id", "chunk_index", "start_char", "end_char", "text",
                "content_hash", "similarity"}


def validate_source_context(payload: dict, jobs: dict[str, Job], jds: list[dict]) -> dict[str, list[dict]]:
    """Require 1-2 genuine source chunks for every preference-filtered shortlisted job."""
    if not isinstance(payload, dict) or any(payload.get(k) != v for k, v in CONTEXT_METADATA.items()):
        raise ValueError("Retrieved JD context has incompatible embedding/chunk metadata")
    chunks = payload.get("chunks")
    if not isinstance(chunks, list):
        raise ValueError("Retrieved JD context must contain a chunks list")
    shortlisted = {jd["job_id"]: jd["snapshot_id"] for jd in jds}
    if len(shortlisted) != len(jds):
        raise ValueError("Duplicate shortlisted job_id")
    grouped = {job_id: [] for job_id in shortlisted}
    seen_indices, seen_offsets = set(), set()
    for chunk in chunks:
        if not isinstance(chunk, dict) or set(chunk) != CHUNK_FIELDS or not isinstance(chunk.get("job_id"), str):
            raise ValueError("Retrieved JD chunk must contain exactly the documented provenance fields")
        job_id = chunk["job_id"]
        if job_id not in shortlisted or job_id not in jobs:
            raise ValueError(f"Retrieved JD context contains an unknown or unshortlisted job: {job_id}")
        job = jobs[job_id]
        if chunk.get("snapshot_id") != job.snapshot_id or shortlisted[job_id] != job.snapshot_id:
            raise ValueError(f"Retrieved JD context snapshot differs for {job_id}")
        source_hash = "sha256:" + hashlib.sha256(job.description_text.encode("utf-8")).hexdigest()
        if chunk.get("content_hash") != source_hash or job.content_hash != source_hash:
            raise ValueError(f"Retrieved JD context content_hash differs for {job_id}")
        index, start, end = (chunk.get(k) for k in ("chunk_index", "start_char", "end_char"))
        if (any(type(n) is not int for n in (index, start, end)) or index < 0
                or not 0 <= start < end <= len(job.description_text) or end - start > 1500):
            raise ValueError(f"Retrieved JD context has invalid chunk offsets/index for {job_id}")
        if chunk.get("text") != job.description_text[start:end]:
            raise ValueError(f"Retrieved JD context text differs from source for {job_id}")
        similarity = chunk.get("similarity")
        if type(similarity) not in (int, float) or not math.isfinite(similarity):
            raise ValueError(f"Retrieved JD context has invalid similarity for {job_id}")
        key, offsets = (job_id, index), (job_id, start, end)
        if key in seen_indices or offsets in seen_offsets:
            raise ValueError(f"Duplicate retrieved JD chunk for {job_id}")
        seen_indices.add(key)
        seen_offsets.add(offsets)
        grouped[job_id].append(chunk)
        if len(grouped[job_id]) > 2:
            raise ValueError(f"Retrieved JD context exceeds two chunks for {job_id}")
    missing = [job_id for job_id, found in grouped.items() if not found]
    if missing:
        raise ValueError(f"Retrieved JD context is missing shortlisted jobs: {missing}")
    return grouped
