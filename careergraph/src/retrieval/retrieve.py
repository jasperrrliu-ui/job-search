"""Versioned job vectors and per-request embedding + lexical retrieval.

Job embeddings are prepared offline. A request embeds only the new resume. Within each chosen
role family and level, every hard-filtered job is ranked twice and the two ranks are fused (RRF, k=60):
  * embedding: cosine between the resume (education, bullets, skills section; not the job title
    lines, whose words such as "Intern" say nothing about fit) and the job vector;
  * BM25 on skills: the resume's skills against each job's skills (named in a requirement or
    written in its text; required lines count twice), with canonical names from data/aliases.json.
A role's slots (30% of its pool, at most 20) are shared between the chosen levels in proportion
to their jobs in the pool, so retrieval does not favour interns or new grads; each level fills its
slots from its own ranking. A posting repeated by the same company under the same title (often
one per city) takes one slot. Retrieval only decides which jobs the matcher reads; the final
order comes from the matcher.
Raw JD quotes and resume evidence are preserved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "shared"))
import llm_client  # noqa: E402,F401  loads repo .env

MODEL = "gemini-embedding-001"
REGION = "us-central1"
DIMENSIONS = 768
TEXT_VERSION = "raw-requirement-text-v1"
RERANK_VERSION = "embedding-skillbm25-rrf-v3-k60-levelshare-dedupe"
RRF_K = 60
INDEX = REPO / "data" / "processed" / "job_embeddings.jsonl"
JOBS = REPO / "data" / "jobs" / "job.json"
JDS = REPO / "data" / "processed" / "jd_requirements.jsonl"


def project_id() -> str:
    explicit = os.environ.get("GCP_PROJECT_ID", "")
    if explicit:
        return explicit
    match = re.search(r"/projects/([^/]+)/", os.environ.get("OPENAI_BASE_URL", ""))
    if match:
        return match.group(1)
    raise ValueError("Set GCP_PROJECT_ID for Vertex embeddings")


def load_catalog(jobs_path: Path | None = None, jds_path: Path | None = None) -> tuple[list[dict], dict[str, dict]]:
    jobs_path = jobs_path or JOBS
    jds_path = jds_path or JDS
    jobs = json.loads(jobs_path.read_text(encoding="utf-8-sig"))
    jds = {j["job_id"]: j for line in jds_path.read_text(encoding="utf-8-sig").split("\n")
           if line.strip() for j in [json.loads(line)]}
    if len(jobs) != len(jds) or len({j["job_id"] for j in jobs}) != len(jobs):
        raise ValueError("Job and parsed-JD snapshots have different or duplicate IDs")
    for job in jobs:
        if jds[job["job_id"]]["snapshot_id"] != job["snapshot_id"]:
            raise ValueError(f"Snapshot mismatch: {job['job_id']}")
    return jobs, jds


def job_text(job: dict, jd: dict) -> str:
    quotes, seen = [], set()
    for priority in ("required", "eligibility", "preferred"):
        for req in jd["requirements"]:
            quote = req["source_quote"].strip()
            if req["priority"] == priority and quote and quote not in seen:
                seen.add(quote)
                quotes.append(f"{priority}: {quote}")
    return "\n".join([f"Job title: {job['title']}"] + quotes)[:6000]


def resume_text(resume: dict) -> str:
    return "\n".join(x["source_text"] for section in ("education", "experience", "projects", "evidence")
                     for x in resume.get(section, []) if x.get("source_text"))[:6000]


def query_text(resume: dict) -> str:
    """What the resume embedding reads: education, bullets, then the skills section.
    Experience header lines (company, title, dates) are left out: "Data Science Intern" three times
    made every internship look closer. A resume with no bullets falls back to resume_text."""
    body = "\n".join(x["source_text"] for section in ("education", "evidence")
                     for x in resume.get(section, []) if x.get("source_text"))
    if not resume.get("evidence"):
        body = resume_text(resume)
    listed = [s["raw"] for s in resume.get("skills_listed", []) if s.get("raw")]
    return (body + ("\nSkills: " + ", ".join(listed) if listed else ""))[:6000]


_SKILLS: tuple | None = None


def _skills():
    """(normalizer, spelling -> canonical, one regex for every spelling safe to look for in text)."""
    global _SKILLS
    if _SKILLS is None:
        from normalize import Normalizer
        sys.path.insert(0, str(REPO / "src" / "matcher"))
        from rules import NO_TEXT_SEARCH   # the matcher's list of names too ambiguous to find in text

        norm = Normalizer()
        names = {k: c for k, c in norm._lookup.items() if k not in NO_TEXT_SEARCH and len(k) > 2}
        alternatives = "|".join(re.escape(k).replace(r"\ ", r"\s+") for k in sorted(names, key=len, reverse=True))
        _SKILLS = (norm, names, re.compile(r"(?<![\w+#])(" + alternatives + r")(?![\w+#])", re.I))
    return _SKILLS


def skills_in_text(text: str) -> set[str]:
    _, names, pattern = _skills()
    return {names[re.sub(r"\s+", " ", m.group(1).lower())] for m in pattern.finditer(text or "")}


def _canonical(raw: str) -> str:
    return _skills()[0].canonical(raw)


def resume_skills(resume: dict) -> set[str]:
    """Canonical skills: the skills section, skills the extractor tagged on bullets, names in bullet text."""
    found = {_canonical(s["raw"]) for s in resume.get("skills_listed", []) if s.get("raw", "").strip()}
    for ev in resume.get("evidence", []):
        found |= {_canonical(s["raw"]) for s in ev.get("skills", []) if s.get("raw", "").strip()}
        found |= skills_in_text(ev.get("source_text", ""))
    return found


def job_skill_terms(jd: dict) -> list[str]:
    """BM25 terms of one job: each skill of each requirement, twice for a required line."""
    out = []
    for req in jd.get("requirements", []):
        found = {_canonical(s["raw"]) for s in req.get("skills_any_of") or [] if s.get("raw", "").strip()}
        found |= skills_in_text(req.get("source_quote", ""))
        out += sorted(found) * (2 if req.get("priority") == "required" else 1)
    return out


def text_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def embed(value: str, task: str, project: str, title: str | None = None) -> tuple[list[float], dict]:
    import google.auth
    import google.auth.transport.requests
    import requests

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    credentials.refresh(google.auth.transport.requests.Request())
    url = (f"https://{REGION}-aiplatform.googleapis.com/v1/projects/{project}/locations/{REGION}"
           f"/publishers/google/models/{MODEL}:predict")
    instance = {"content": value, "task_type": task}
    if title:
        instance["title"] = title
    body = {"instances": [instance], "parameters": {"outputDimensionality": DIMENSIONS}}
    started = time.monotonic()
    for attempt in range(5):
        response = requests.post(url, headers={"Authorization": f"Bearer {credentials.token}",
                                               "Content-Type": "application/json",
                                               "x-goog-user-project": project}, json=body, timeout=120)
        if response.status_code in (429, 500, 502, 503, 504) and attempt < 4:
            time.sleep(min(30, 2 ** (attempt + 1)))
            continue
        response.raise_for_status()
        payload = response.json()["predictions"][0]["embeddings"]
        stats = payload.get("statistics", {})
        if stats.get("truncated"):
            raise ValueError("Embedding input was truncated")
        vector = payload["values"]
        if len(vector) != DIMENSIONS:
            raise ValueError(f"Expected {DIMENSIONS} dimensions, got {len(vector)}")
        return vector, {"seconds": round(time.monotonic() - started, 3),
                        "token_count": stats.get("token_count"), "retries": attempt}
    raise AssertionError("Unreachable")


def load_index(path: Path = INDEX) -> dict[str, dict]:
    if not path.exists():
        raise FileNotFoundError(f"No job vectors at {path}; run retrieve.py prepare first")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").split("\n") if line.strip()]
    index = {row["job_id"]: row for row in rows}
    if len(index) != len(rows):
        raise ValueError("Duplicate job vector IDs")
    return index


def prepare_index(path: Path = INDEX, *, jobs_path: Path | None = None, jds_path: Path | None = None) -> dict:
    """Reuse unchanged vectors; embed only new/changed JD text after a job update."""
    project = project_id()
    jobs, jds = load_catalog(jobs_path, jds_path) if jobs_path or jds_path else load_catalog()
    old = load_index(path) if path.exists() else {}
    rows, created = [], 0
    for job in jobs:
        jd = jds[job["job_id"]]
        value = job_text(job, jd)
        digest = text_hash(value)
        cached = old.get(job["job_id"])
        if cached and cached.get("text_sha256") == digest \
                and cached.get("model") == MODEL and cached.get("dimensions") == DIMENSIONS \
                and cached.get("text_version") == TEXT_VERSION:
            rows.append({**cached, "snapshot_id": job["snapshot_id"],
                         "content_hash": job.get("content_hash")})
            continue
        vector, _ = embed(value, "RETRIEVAL_DOCUMENT", project, job["title"])
        rows.append({"job_id": job["job_id"], "snapshot_id": job["snapshot_id"],
                     "content_hash": job.get("content_hash"), "text_sha256": digest,
                     "model": MODEL, "region": REGION, "dimensions": DIMENSIONS,
                     "text_version": TEXT_VERSION, "vector": vector})
        created += 1
        print(f"Embedded {created} changed job(s): {job['job_id']}", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".jsonl.tmp")
    temp.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    temp.replace(path)
    return {"jobs": len(rows), "embedded": created, "reused": len(rows) - created}


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    aa = math.sqrt(sum(x * x for x in a))
    bb = math.sqrt(sum(y * y for y in b))
    return dot / (aa * bb) if aa and bb else 0.0


def terms(value: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9+#.-]*", value.casefold())


def bm25(query: str, documents: list[str]) -> list[float]:
    return bm25_terms(set(terms(query)), [terms(value) for value in documents])


def bm25_terms(words: set[str], tokens: list[list[str]]) -> list[float]:
    """BM25 (k1=1.2, b=0.75) of each tokenized document for the query terms; IDF over these documents."""
    lengths = [len(value) for value in tokens]
    average = (sum(lengths) / len(lengths) if lengths else 1) or 1
    df = Counter(word for value in tokens for word in set(value) & words)
    count = len(tokens)
    scores = []
    for value in tokens:
        frequencies = Counter(value)
        score = 0.0
        for word in words:
            frequency = frequencies[word]
            if frequency:
                idf = math.log(1 + (count - df[word] + .5) / (df[word] + .5))
                score += idf * (frequency * 2.2) / (frequency + 1.2 * (.25 + .75 * len(value) / average))
        scores.append(score)
    return scores


def ranks(scores: list[float]) -> list[int]:
    """1 = best; equal scores share a rank (so jobs with no shared skill are not ordered at random)."""
    order = sorted(range(len(scores)), key=lambda i: -scores[i])
    out, prev, rank = [0] * len(scores), None, 0
    for position, i in enumerate(order, 1):
        if scores[i] != prev:
            rank, prev = position, scores[i]
        out[i] = rank
    return out


def posting_key(job: dict) -> tuple[str, str]:
    """Same company + same title (case, punctuation and spacing ignored) = the same opening."""
    def norm(value):
        return " ".join(re.findall(r"[a-z0-9]+", (value or "").casefold()))
    return norm(job.get("company")), norm(job.get("title"))


def level_slots(counts: dict[str, int], k: int) -> dict[str, int]:
    """Share k slots between levels in proportion to their jobs (largest remainder), at least one each."""
    levels = [lv for lv, n in counts.items() if n]
    if len(levels) <= 1:
        return {lv: k for lv in levels}
    total = sum(counts[lv] for lv in levels)
    raw = {lv: k * counts[lv] / total for lv in levels}
    slots = {lv: max(1, math.floor(raw[lv])) for lv in levels}
    for lv in sorted(levels, key=lambda lv: -(raw[lv] - math.floor(raw[lv]))):
        if sum(slots.values()) >= k:
            break
        slots[lv] += 1
    while sum(slots.values()) > k:                       # the "at least one" floor overshot
        slots[max(levels, key=lambda lv: slots[lv])] -= 1
    return slots


def shortlist(resume: dict, preferences: dict, *, index_path: Path = INDEX,
              jobs_path: Path | None = None, jds_path: Path | None = None,
              database_url: str | None = None, offline: bool = False) -> dict:
    """Return candidate IDs and trace. Each selected role gets its own 30%/20 cap.

    offline=True ranks each role's pool with BM25 alone (no embedding call), for the
    credential-free demo mode and tests; the per-role caps are the same."""
    if offline:
        return _shortlist_offline(resume, preferences, jobs_path=jobs_path, jds_path=jds_path)
    project = project_id()
    jobs, jds = load_catalog(jobs_path, jds_path) if jobs_path or jds_path else load_catalog()
    index = load_index(index_path)
    chosen = [job for job in jobs if job["role_family"] in preferences["role_families"]
              and job["level"] in preferences["levels"]]
    if not chosen:
        return {"job_ids": [], "pool_count": 0, "groups": [], "embedding": None}
    for job in chosen:
        row = index.get(job["job_id"])
        expected = text_hash(job_text(job, jds[job["job_id"]]))
        if not row or row.get("snapshot_id") != job["snapshot_id"] or row.get("text_sha256") != expected \
                or row.get("model") != MODEL or row.get("dimensions") != DIMENSIONS \
                or row.get("text_version") != TEXT_VERSION or len(row.get("vector", [])) != DIMENSIONS:
            raise ValueError(f"Missing or stale job vector for {job['job_id']}; run retrieve.py prepare")
    if not resume_text(resume).strip():
        raise ValueError("Resume profile has no evidence text to embed")
    query = query_text(resume)
    vector, stats = embed(query, "RETRIEVAL_QUERY", project)
    skills = resume_skills(resume)
    groups, selected = [], []
    for role in preferences["role_families"]:
        pool = [job for job in chosen if job["role_family"] == role]
        if not pool:
            continue
        k = min(20, max(1, math.ceil(len(pool) * .30)))
        similarity = [cosine(vector, index[job["job_id"]]["vector"]) for job in pool]
        job_terms = [job_skill_terms(jds[job["job_id"]]) for job in pool]
        lexical = bm25_terms(skills, job_terms) if skills else [0.0] * len(pool)   # IDF over the whole role pool
        counts = {lv: sum(job["level"] == lv for job in pool) for lv in preferences["levels"]}
        slots = level_slots(counts, k)
        ranked = {}
        for lv in slots:
            members = [i for i, job in enumerate(pool) if job["level"] == lv]
            by_embedding = ranks([similarity[i] for i in members])
            # A job sharing no skill with the resume ranks last on skills, not tied near the top.
            by_skills = [r if lexical[i] > 0 else len(members)
                         for i, r in zip(members, ranks([lexical[i] for i in members]))]
            rows = []
            for position, i in enumerate(members):
                score = 1 / (RRF_K + by_embedding[position]) + (1 / (RRF_K + by_skills[position]) if skills else 0.0)
                rows.append({"job_id": pool[i]["job_id"], "level": lv, "similarity": similarity[i],
                             "embedding_rank": by_embedding[position],
                             "bm25_rank": by_skills[position] if skills else None, "bm25_score": round(lexical[i], 6),
                             "rrf_score": score, "shared_skills": sorted(skills & set(job_terms[i]))[:10],
                             "_key": posting_key(pool[i])})
            ranked[lv] = sorted(rows, key=lambda row: (-row["rrf_score"], row["job_id"]))
        winners, seen, repeats, spare = [], set(), [], 0
        # Fill the larger level last, so slots a small level cannot fill (too few distinct postings) move to it.
        for lv in sorted(slots, key=lambda lv: counts[lv]):
            want, taken = slots[lv] + spare, 0
            for row in ranked[lv]:
                if taken == want:
                    break
                if row["_key"] in seen:
                    repeats.append(row["job_id"])
                    continue
                seen.add(row["_key"])
                winners.append(row)
                taken += 1
            spare = want - taken
        for row in winners:
            del row["_key"]
        winners.sort(key=lambda row: (-row["rrf_score"], row["job_id"]))
        selected.extend(row["job_id"] for row in winners)
        groups.append({"role_family": role, "pool_count": len(pool), "rerank_count": len(pool),
                       "candidate_count": len(winners), "level_pool": counts, "level_slots": slots,
                       "repeated_postings_skipped": repeats, "candidates": winners})
    result = {"job_ids": selected, "pool_count": len(chosen), "groups": groups, "rerank_version": RERANK_VERSION,
              "query_skills": sorted(skills),
              "embedding": {"model": MODEL, "region": REGION, "dimensions": DIMENSIONS,
                            "text_version": TEXT_VERSION, "query_sha256": text_hash(query), **stats}}
    database_url = database_url or os.environ.get("RETRIEVAL_DATABASE_URL")
    if database_url:
        import chunk_store

        # Add original-JD context after ranking; reuse this request's one query embedding.
        result["context"] = chunk_store.retrieve(database_url, jobs, selected, vector)
    return result


def _shortlist_offline(resume: dict, preferences: dict, *, jobs_path: Path | None = None,
                       jds_path: Path | None = None) -> dict:
    jobs, jds = load_catalog(jobs_path, jds_path) if jobs_path or jds_path else load_catalog()
    chosen = [job for job in jobs if job["role_family"] in preferences["role_families"]
              and job["level"] in preferences["levels"]]
    if not chosen:
        return {"job_ids": [], "pool_count": 0, "groups": [], "embedding": None, "mode": "offline-bm25"}
    query = resume_text(resume)
    if not query.strip():
        raise ValueError("Resume profile has no evidence text to rank jobs with")
    groups, selected = [], []
    for role in preferences["role_families"]:
        pool = [job for job in chosen if job["role_family"] == role]
        if not pool:
            continue
        k = min(20, max(1, math.ceil(len(pool) * .30)))
        scores = bm25(query, [job_text(job, jds[job["job_id"]]) for job in pool])
        ranked = sorted(({"job_id": job["job_id"], "bm25_score": round(score, 6)}
                         for job, score in zip(pool, scores)),
                        key=lambda row: (-row["bm25_score"], row["job_id"]))
        winners = [{**row, "bm25_rank": rank} for rank, row in enumerate(ranked[:k], 1)]
        selected.extend(row["job_id"] for row in winners)
        groups.append({"role_family": role, "pool_count": len(pool), "rerank_count": len(pool),
                       "candidate_count": k, "candidates": winners})
    return {"job_ids": selected, "pool_count": len(chosen), "groups": groups,
            "embedding": None, "mode": "offline-bm25"}


def prepare_rag() -> dict:
    """Prepare the separate chunk index without rewriting existing job vectors."""
    import chunk_store

    database_url = os.environ.get("RETRIEVAL_DATABASE_URL")
    if not database_url:
        raise ValueError("Set RETRIEVAL_DATABASE_URL to prepare the pgvector chunk index")
    jobs, _ = load_catalog()
    return chunk_store.prepare(database_url, jobs, lambda text, title:
                               embed(text, "RETRIEVAL_DOCUMENT", project_id(), title)[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "prepare-rag"])
    args = parser.parse_args()
    print(json.dumps(prepare_rag() if args.command == "prepare-rag" else prepare_index(), indent=2))
