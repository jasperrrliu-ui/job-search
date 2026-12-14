"""Publish an app release from a prepared parsing run (parser v6).

The app reads ``live/current.json`` -> ``releases/<id>/manifest.json`` -> jobs.json,
jd_requirements.jsonl and job_embeddings.jsonl. This module writes exactly those
files from a parsing run, so the app's reader does not change.

Per queue job:
  * parse status parsed / reused / carried_forward with a JDRequirements result -> candidate
  * level.json recommendation_eligible=false (over two years required) -> excluded
  * level.json level=None (no explicit seniority) -> published as ``new_grad`` because the
    app's Job.level only allows intern / campus / new_grad; the original basis is kept in
    job_levels.jsonl ("level_basis": "unspecified") for the UI to show if it wants
  * one document embedding per job, cached under derived/vectors exactly like indexing.py

The pointer moves only when the release is complete and the parsing run was healthy.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from .contract import sha256
from .dedupe import DEDUPE_VERSION, dedupe_skills
from .storage import jsonl, read_jsonl
from .storage import ObjectStore

ROOT = Path(__file__).resolve().parents[3]
for extra in (ROOT / "schemas", ROOT / "src" / "retrieval"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))
from models import JDRequirements, Job  # noqa: E402
from retrieve import DIMENSIONS, MODEL, REGION, TEXT_VERSION, embed, job_text, project_id  # noqa: E402

RELEASE_VERSION = "parsed-release-v1"
USABLE = {"parsed", "reused", "carried_forward"}
JOB_FIELDS = tuple(Job.model_fields)
POINTER = "live/current.json"
MIN_KEEP_RATIO = 0.5   # decision E3


def latest_summary_key(store: ObjectStore, parse_run_id: str) -> str:
    keys = [k for k in store.list_keys(f"parsing/{parse_run_id}/executions/") if k.endswith("/summary.json")]
    if not keys:
        raise ValueError(f"No finished execution for parsing run {parse_run_id}")
    return max(keys, key=lambda k: store.read_json(k)["completed_at"])


def _vector(store, job, parsed, embedder, project):
    value = job_text(job, parsed)
    digest = sha256(value)
    vector_key = sha256("|".join((digest, MODEL, str(DIMENSIONS), TEXT_VERSION)))
    cache_key = f"derived/vectors/{job['job_id']}/{vector_key[:32]}.json"
    if store.exists(cache_key):
        row = store.read_json(cache_key)
        reused = True
    else:
        vector, _ = embedder(value, "RETRIEVAL_DOCUMENT", project, job["title"])
        if len(vector) != DIMENSIONS:
            raise ValueError(f"Embedding dimension mismatch for {job['job_id']}")
        row = {"job_id": job["job_id"], "text_sha256": digest, "model": MODEL, "region": REGION,
               "dimensions": DIMENSIONS, "text_version": TEXT_VERSION, "vector": vector}
        store.write_json(cache_key, row, create_only=not store.exists(cache_key))
        reused = False
    if row["text_sha256"] != digest or len(row["vector"]) != DIMENSIONS:
        raise ValueError("Cached vector is stale or incomplete")
    return row, reused


def _one(store, job, status, embedder, project):
    """(outcome, payload|None) for one queued job; payload = (job entry, parse, vector row, level row)."""
    job_id = job["job_id"]
    outcome = {"job_id": job_id, "jd_hash": job["content_hash"],
               "parse_status": status["status"] if status else "missing"}
    if status is None or status["status"] not in USABLE or "result_key" not in status:
        return {**outcome, "status": "parse_unusable"}, None
    if status.get("format", "jd_requirements") != "jd_requirements":
        return {**outcome, "status": "not_jd_requirements"}, None
    try:
        parsed = JDRequirements.model_validate(store.read_json(status["result_key"]))
        if parsed.job_id != job_id or parsed.snapshot_id != job["snapshot_id"]:
            raise ValueError("Parse identity mismatch")
        if parsed.check_quotes(job["description_text"]):
            raise ValueError("Parse quotes absent from the queued JD")
        level = store.read_json(status["level_key"])
        entry = {field: job.get(field) for field in JOB_FIELDS}
        entry["level"] = level["level"] or "new_grad"
        entry = Job.model_validate(entry).model_dump()
    except Exception as exc:
        return {**outcome, "status": "invalid", "error_type": type(exc).__name__, "error": str(exc)[:500]}, None
    outcome.update(level_reason=level["reason"], required_min_years=level["required_min_years"])
    if not level["recommendation_eligible"]:
        return {**outcome, "status": "excluded_experience"}, None
    parsed_dict, merged = dedupe_skills(parsed.model_dump())
    outcome["skills_merged"] = merged
    try:
        row, reused = _vector(store, entry, parsed_dict, embedder, project)
    except Exception as exc:
        return {**outcome, "status": "embed_failed", "error_type": type(exc).__name__, "error": str(exc)[:500]}, None
    facts = store.read_json(status["facts_key"]) if status.get("facts_key") else {}
    facts_row = {"job_id": job_id, "job_facts": facts.get("job_facts", [])}
    level_row = {"job_id": job_id, "level": entry["level"],
                 "level_basis": "unspecified" if level["level"] is None else level["reason"],
                 "required_min_years": level["required_min_years"]}
    return {**outcome, "status": "published", "vector_reused": reused}, (entry, parsed_dict, row, level_row, facts_row)


def _move_pointer(store, release_id, generation):
    if store.exists(POINTER) and store.read_json(POINTER).get("release_id") == release_id:
        return
    store.compare_and_swap_json(POINTER, {"release_id": release_id}, generation)


def publish_parsed(store: ObjectStore, *, parse_run_id: str | None = None, summary_key: str | None = None,
                   embedder=None, project: str | None = None, allow_degraded: bool = False,
                   max_embed_failure_rate: float = 0.05, move_pointer: bool = True) -> dict:
    if summary_key is None:
        if parse_run_id is None:
            raise ValueError("Give parse_run_id or summary_key")
        summary_key = latest_summary_key(store, parse_run_id)
    summary = store.read_json(summary_key)
    parse_run_id = summary["parse_run_id"]
    if summary["quality"]["status"] != "healthy" and not allow_degraded:
        raise ValueError(f"Parsing run {parse_run_id} is {summary['quality']['status']}; refusing to publish")

    execution = summary_key.rstrip("/").split("/")[-2]
    release_id = f"{summary['preprocessing_run_id']}_{execution[:8]}"
    if not release_id.replace("_", "").replace("-", "").isalnum():
        raise ValueError(f"Unsafe release ID: {release_id}")
    prefix = f"releases/{release_id}"
    manifest_key = f"{prefix}/manifest.json"
    generation = store.generation(POINTER)
    if store.exists(manifest_key):  # resume: files are immutable, only the pointer may be missing
        manifest = store.read_json(manifest_key)
        if move_pointer:
            _move_pointer(store, release_id, generation)
        return manifest

    run_manifest = store.read_json(f"parsing/{parse_run_id}/manifest.json")
    raw = store.read_bytes(run_manifest["queue_key"])
    if sha256(raw) != run_manifest["queue_sha256"]:
        raise ValueError("Parsing queue changed since the parsing run")
    jobs = read_jsonl(raw)
    statuses = {row["job_id"]: row for row in store.read_json(summary["statuses_key"])}
    embedder = embedder or embed
    project = project or (None if embedder is not embed else project_id())

    catalog, parses, vectors, levels, facts, outcomes = [], [], [], [], [], []
    for job in jobs:
        outcome, payload = _one(store, job, statuses.get(job["job_id"]), embedder, project)
        outcomes.append(outcome)
        if payload is None:
            continue
        entry, parsed, row, level_row, facts_row = payload
        facts.append(facts_row)
        catalog.append(entry)
        parses.append(parsed)
        vectors.append({**row, "snapshot_id": job["snapshot_id"], "content_hash": job["content_hash"]})
        levels.append(level_row)
    counts = Counter(o["status"] for o in outcomes)

    candidates = counts["published"] + counts["embed_failed"]
    if candidates and counts["embed_failed"] / candidates > max_embed_failure_rate:
        raise ValueError(f"Too many embedding failures: {counts['embed_failed']} of {candidates}")
    if not catalog:
        raise ValueError("Refusing to publish a release without jobs")
    if len({job["job_id"] for job in catalog}) != len(catalog):
        raise ValueError("Duplicate job ID in release")
    previous = _live_job_count(store)
    if previous and len(catalog) < previous * MIN_KEEP_RATIO and not allow_degraded:
        # A broken poll or parse, not a real market change: keep serving yesterday's release.
        raise ValueError(f"Release would drop from {previous} to {len(catalog)} jobs; refusing to publish")

    files = {"jobs": (f"{prefix}/jobs.json",
                      (json.dumps(catalog, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()),
             "parses": (f"{prefix}/jd_requirements.jsonl", jsonl(parses)),
             "vectors": (f"{prefix}/job_embeddings.jsonl", jsonl(vectors)),
             "levels": (f"{prefix}/job_levels.jsonl", jsonl(levels)),
             "facts": (f"{prefix}/job_facts.jsonl", jsonl(facts)),
             "status": (f"{prefix}/status.jsonl", jsonl(outcomes))}
    for key, data in files.values():
        store.write_bytes(key, data)
    manifest = {"release_id": release_id, "release_version": RELEASE_VERSION,
                "parse_run_id": parse_run_id, "parse_summary_key": summary_key,
                "preprocessing_run_id": summary["preprocessing_run_id"],
                "snapshot_id": jobs[0]["snapshot_id"] if jobs else None,
                "jobs_key": files["jobs"][0], "parses_key": files["parses"][0],
                "vectors_key": files["vectors"][0], "levels_key": files["levels"][0],
                "facts_key": files["facts"][0],
                "status_key": files["status"][0],
                "artifact_sha256": {name: sha256(data) for name, (_, data) in files.items()},
                "queue_job_count": len(jobs), "indexed_job_count": len(catalog),
                "status_counts": dict(counts),
                "level_basis_counts": dict(Counter(row["level_basis"] for row in levels)),
                "dedupe_version": DEDUPE_VERSION,
                "skills_merged": sum(o.get("skills_merged", 0) for o in outcomes),
                "vectors_reused": sum(o.get("vector_reused", False) for o in outcomes)}
    store.write_json(manifest_key, manifest)
    if move_pointer:
        _move_pointer(store, release_id, generation)
    write_report(store, summary["preprocessing_run_id"], summary, manifest)
    return manifest


def _live_job_count(store) -> int | None:
    if not store.exists(POINTER):
        return None
    manifest_key = f"releases/{store.read_json(POINTER)['release_id']}/manifest.json"
    return store.read_json(manifest_key).get("indexed_job_count") if store.exists(manifest_key) else None


def write_report(store, run_id: str, parse_summary: dict, manifest: dict) -> dict:
    """One line a person can read every morning: level, companies OK, live jobs, changes, failures."""
    state_key = f"runs/{run_id}/summary.json"
    state = store.read_json(state_key) if store.exists(state_key) else {}
    polls = state.get("polls", {}).get("core", {})
    changes = state.get("change_counts", {})
    quality = state.get("quality", {"status": "ok", "level": "green", "checks": []})
    report = {"run_id": run_id, "release_id": manifest["release_id"], "level": quality["level"],
              "companies_ok": polls.get("ok", 0), "companies": polls.get("companies", 0),
              "live_jobs": manifest["indexed_job_count"], "new": changes.get("new", 0),
              "changed": changes.get("changed", 0), "closed": changes.get("closed", 0),
              "stale": changes.get("stale", 0),
              "parse_failures": parse_summary.get("counts", {}).get("failed", 0),
              "excluded_experience": manifest["status_counts"].get("excluded_experience", 0),
              "reasons": [c["message"] for c in quality["checks"] if c["level"] != "ok"]}
    report["line"] = (f"{quality['level'].upper()} {run_id}: companies OK {report['companies_ok']}/"
                      f"{report['companies']}, live jobs {report['live_jobs']}, new {report['new']}, "
                      f"changed {report['changed']}, closed {report['closed']}, stale {report['stale']}, "
                      f"parse failures {report['parse_failures']}"
                      + (" | " + "; ".join(report["reasons"]) if report["reasons"] else ""))
    store.write_json(f"runs/{run_id}/report.json", report, create_only=False)
    print(report["line"], file=sys.stderr)
    return report
