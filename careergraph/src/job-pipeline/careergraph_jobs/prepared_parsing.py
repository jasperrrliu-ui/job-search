"""Consume an immutable prepared queue, isolate failures, and resume completed jobs."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
import multiprocessing
from pathlib import Path
import re
import time
import uuid

from google.api_core.exceptions import PreconditionFailed

from .classifier import ClassifierClient, ClassifierUnavailable
from .contract import sha256
from .storage import read_jsonl
from .parse_contract import NO_CLASSIFIER, ParseConfig, validate_result
from .parse_level import LEVEL_VERSION
from .parse_storage import ParseStore, canonical, optional_json, put_once
from .parse_worker import Attempt, carry_forward, materialize, worker_entry


_CATEGORIES = [("TimeoutError", "", "timeout"), ("", "terminated at its total deadline", "timeout"),
               ("", "LLM omitted candidate IDs", "llm_schema"), ("", "Root must be an object", "llm_schema"),
               ("", "candidate_id", "llm_schema"), ("JSONDecodeError", "", "llm_json"),
               ("", "token limit", "llm_token_limit"), ("APIStatusError", "", "llm_api"),
               ("APIConnectionError", "", "llm_api"), ("APITimeoutError", "", "llm_api"),
               ("ClassifierUnavailable", "", "classifier"), ("", "classifier", "classifier"),
               ("", "Cached", "cache"), ("WorkerExited", "", "worker")]


def failure_category(row) -> str:
    """A stable bucket for the run summary; the full error stays in the job status."""
    error_type, error = row.get("error_type", ""), row.get("error", "")
    for want_type, want_text, name in _CATEGORIES:
        if (not want_type or error_type == want_type) and (not want_text or want_text.lower() in error.lower()):
            return name
    return f"{row.get('stage', 'unknown')}:{error_type or 'unknown'}"


# Run this many jobs first; stop the batch if at least SMOKE_ABORT_FAILURES of them fail.
SMOKE_JOBS = 8
SMOKE_ABORT_FAILURES = 4


class ParsingDegraded(RuntimeError):
    def __init__(self, summary):
        self.summary = summary
        super().__init__("Parsing batch is degraded: " + summary["summary_key"])


def _safe_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", value):
        raise ValueError("Invalid preprocessing/parsing run ID")
    return value


def prepare(store, config, run_id=None, parse_run_id=None):
    config.validate()
    identity = config.identity()
    if run_id is None:
        run_id = store.read_json("prepared/current.json")["run_id"]
    _safe_id(run_id)
    summary = store.read_json(f"runs/{run_id}/summary.json")
    if summary.get("run_id") != run_id:
        raise ValueError("Preprocessing summary run ID mismatch")
    queue_key = summary["parse_queue_key"]
    if not queue_key.startswith(f"runs/{run_id}/"):
        raise ValueError("Parsing queue references a different preprocessing run")
    raw = store.read_bytes(queue_key)
    queue_hash = sha256(raw)
    expected_hash = summary.get("artifact_sha256", {}).get("parse_queue")
    if expected_hash is not None and expected_hash != queue_hash:
        raise ValueError("Prepared parsing queue checksum mismatch")
    jobs = read_jsonl(raw)
    expected_count = summary.get("lifecycle", {}).get("parse_queue_count", summary.get("decision_counts", {}).get("parse"))
    if expected_count is not None and len(jobs) != expected_count:
        raise ValueError("Prepared parsing queue count mismatch")
    seen = set()
    for job in jobs:
        for field in ["job_id", "snapshot_id", "description_text", "title", "content_hash"]:
            if not isinstance(job.get(field), str):
                raise ValueError("Malformed parsing queue field: " + field)
        if job["job_id"] in seen:
            raise ValueError("Duplicate job ID in parsing queue")
        seen.add(job["job_id"])
        if job["content_hash"] != "sha256:" + sha256(job["description_text"]):
            raise ValueError("Prepared JD content hash mismatch")
    existing = None
    if parse_run_id is not None:
        _safe_id(parse_run_id)
        existing = optional_json(store, f"parsing/{parse_run_id}/manifest.json")
    discovery_failures = []
    if existing is not None:
        models = existing["classifier_models"]
        discovery_failures = existing.get("classifier_discovery_failures", [])
    elif jobs and not config.uses_classifier:
        models = {"": NO_CLASSIFIER}  # MS2 baseline: rules only, no endpoint to resolve
    elif jobs:
        try:
            models = ClassifierClient(store, config.classifier_url, backup_url=config.backup_url,
                timeout=config.classifier_timeout, max_attempts=config.max_attempts).model_versions()
        except ClassifierUnavailable as exc:
            models, discovery_failures = {}, exc.failures
    else:
        models = {}
    manifest = {"schema_version": 1, "preprocessing_run_id": run_id, "queue_key": queue_key,
                "queue_sha256": queue_hash, "job_count": len(jobs), "identity": identity,
                "classifier_models": models,
                "classifier_discovery_failures": discovery_failures,
                "classifier_urls": [config.classifier_url.rstrip("/"), config.backup_url.rstrip("/") if config.backup_url else None],
                "level_version": LEVEL_VERSION,
                "level_code_sha256": sha256(Path(__file__).with_name("parse_level.py").read_bytes())}
    parse_run_id = parse_run_id or "parse_" + sha256(canonical(manifest))[:24]
    manifest["parse_run_id"] = parse_run_id
    put_once(store, f"parsing/{parse_run_id}/manifest.json", manifest)
    return manifest, jobs


def _validate_completion(store, job, identity, models, value):
    if (value.get("content_hash") != job["content_hash"] or value.get("identity") != identity
            or value.get("classifier_model") not in models.values()
            or value.get("status") not in {"parsed", "reused"}):
        raise ValueError("Completed parsing record does not match this run")
    validate_result(job, store.read_json(value["result_key"]))
    if store.read_json(value["level_key"])["version"] != LEVEL_VERSION:
        raise ValueError("Completed level record has another rule version")


def _run_child(root, job, config, manifest, prefix, started, target):
    if not manifest["classifier_models"]:
        return {"status": "failed", "stage": "classifier_version", "llm_calls": 0,
                "error_type": "ClassifierUnavailable", "error": "No classifier version could be resolved; see run manifest"}
    return _spawn_job(root, job, config, manifest, prefix, started, target)


def _one_job(root, job, config, manifest, *, target=worker_entry):
    store = ParseStore(root)
    job_key = sha256(job["job_id"])[:16]
    base = f"parsing/{manifest['parse_run_id']}/jobs/{job_key}"
    completion_key = base + "/completed.json"
    completed = optional_json(store, completion_key)
    if completed is not None:
        _validate_completion(store, job, manifest["identity"], manifest["classifier_models"], completed)
        return dict(completed, status="reused", resumed=True, llm_calls=0, duration_seconds=0)
    prefix = base + "/attempts/" + uuid.uuid4().hex
    started = time.monotonic()
    put_once(store, prefix + "/started.json", {"job_id": job["job_id"], "settings": asdict(config),
                                            "started_at": datetime.now(timezone.utc).isoformat()})
    output = _run_child(root, job, config, manifest, prefix, started, target)
    return _finish_job(store, job, config, manifest, base, prefix, started, output)


def _spawn_job(root, job, config, manifest, prefix, started, target):
    context = multiprocessing.get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=target,
        args=(root, job, asdict(config), manifest["identity"], manifest["classifier_models"], prefix, writer))
    process.start()
    writer.close()
    try:
        process.join(max(0, config.job_timeout - (time.monotonic() - started)))
        if process.is_alive():
            process.terminate()
            process.join(2)
            if process.is_alive():
                process.kill()
                process.join(2)
            output = {"status": "failed", "error_type": "JobDeadlineExceeded",
                      "error": "Per-job worker was terminated at its total deadline"}
        else:
            try:
                if not reader.poll():
                    raise EOFError
                output = reader.recv()
            except (EOFError, BrokenPipeError):
                output = {"status": "failed", "error_type": "WorkerExited", "error": "Worker sent no result"}
    finally:
        if process.is_alive():
            process.terminate()
            process.join(2)
        reader.close()
        process.close()
    return output


def _finish_job(store, job, config, manifest, base, prefix, started, output):
    completion_key = base + "/completed.json"
    if output["status"] == "failed":
        events = [key for key in store.list_keys(prefix + "/events") if key.endswith(".json")]
        last = store.read_json(events[-1]) if events else {"stage": "starting", "llm_calls": 0}
        output.setdefault("stage", last["stage"])
        output.setdefault("llm_calls", last["llm_calls"])
        previous = carry_forward(store, job, config.output_format)
        if previous is not None:
            key, record = previous
            recovered = materialize(Attempt(store, prefix + "/recovery"), job, record,
                                    status="carried_forward", key=key)
            output.update(recovered)
    output.update(job_id=job["job_id"], snapshot_id=job["snapshot_id"], content_hash=job["content_hash"],
                  identity=manifest["identity"], attempt_key=prefix,
                  duration_seconds=round(time.monotonic() - started, 3))
    put_once(store, prefix + "/status.json", output)
    if output["status"] in {"parsed", "reused"}:
        try:
            store.write_json(completion_key, output)
        except (FileExistsError, PreconditionFailed):
            winner = store.read_json(completion_key)
            _validate_completion(store, job, manifest["identity"], manifest["classifier_models"], winner)
    return output


def parse_prepared_run(store, config: ParseConfig, *, run_id=None, parse_run_id=None, worker_target=worker_entry):
    """No source-status filter; the preprocessing queue is the authoritative input."""
    store = ParseStore(store.root)
    manifest, jobs = prepare(store, config, run_id, parse_run_id)
    execution = f"parsing/{manifest['parse_run_id']}/executions/{uuid.uuid4().hex}"
    put_once(store, execution + "/settings.json", asdict(config))
    start = time.monotonic()
    def run(job):
        return _one_job(store.root, job, config, manifest, target=worker_target)

    smoke_aborted = False
    with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
        if len(jobs) > SMOKE_JOBS:
            # Fail fast: a systematic problem (bad endpoint, permissions, a parser bug hit by
            # most JDs) shows up in the first few jobs, not after hours of parsing.
            statuses = list(pool.map(run, jobs[:SMOKE_JOBS]))
            smoke_aborted = sum(row["status"] == "failed" for row in statuses) >= SMOKE_ABORT_FAILURES
            if not smoke_aborted:
                statuses += list(pool.map(run, jobs[SMOKE_JOBS:]))
        else:
            statuses = list(pool.map(run, jobs))
    counts = Counter(row["status"] for row in statuses)
    total = len(statuses)
    failed_rate = counts["failed"] / total if total else 0
    carry_rate = counts["carried_forward"] / total if total else 0
    no_usable_results = bool(total) and counts["failed"] == total
    degraded = (smoke_aborted or no_usable_results or failed_rate > config.max_failure_rate
                or carry_rate > config.max_carry_rate)
    summary = {"schema_version": 1, "parse_run_id": manifest["parse_run_id"],
               "preprocessing_run_id": manifest["preprocessing_run_id"], "job_count": len(jobs),
               "processed_count": total, "smoke_aborted": smoke_aborted,
               "counts": {name: counts[name] for name in ["parsed", "reused", "carried_forward", "failed"]},
               "failure_reasons": dict(Counter(row.get("stage", "") + ":" + row["error_type"]
                                                for row in statuses if "error_type" in row)),
               "failure_categories": dict(Counter(failure_category(row) for row in statuses
                                                  if row["status"] in {"failed", "carried_forward"} and "error_type" in row)),
               "review_counts": dict(Counter(reason for row in statuses for reason in row.get("review_reasons", []))),
               "rejected_part_codes": dict(sum((Counter(row.get("rejected_part_codes", {})) for row in statuses),
                                               Counter())),
               "needs_review_rows": sum(row.get("needs_review_rows", 0) for row in statuses),
               "record_count": sum(row.get("record_count", 0) for row in statuses),
               "llm_calls": sum(row["llm_calls"] for row in statuses),
               "duration_seconds": round(time.monotonic() - start, 3),
               "quality": {"status": "degraded" if degraded else "healthy", "failure_rate": failed_rate,
                           "carry_rate": carry_rate, "max_failure_rate": config.max_failure_rate,
                           "max_carry_rate": config.max_carry_rate, "no_usable_results": no_usable_results},
               "completed_at": datetime.now(timezone.utc).isoformat(),
               "summary_key": execution + "/summary.json", "statuses_key": execution + "/statuses.json"}
    put_once(store, summary["statuses_key"], statuses)
    put_once(store, summary["summary_key"], summary)
    if degraded:
        raise ParsingDegraded(summary)
    return summary
