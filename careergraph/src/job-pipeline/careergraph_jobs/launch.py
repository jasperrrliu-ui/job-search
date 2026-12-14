"""Cloud Run Job entry point: submit today's Vertex pipeline (one run per day).

Cloud Scheduler starts this job once a day. The pipeline it submits does all of the
work (collect -> state -> parse -> publish), so this launcher only picks the run ID,
makes the submit idempotent, and records which Vertex job belongs to the run.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from hashlib import sha256

from .storage import ObjectStore


def default_run_id(now: datetime | None = None) -> str:
    return "run_" + (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def launch(store: ObjectStore, *, project: str, region: str, model: str,
           template_path: str, pipeline_root: str, service_account: str,
           classifier_url: str, run_id: str | None = None,
           classifier_backup_url: str | None = None, attempt: int = 1,
           accept_degraded: bool = False, providers: str = "") -> dict:
    """Submit run ``run_id`` once. ``attempt`` 2, 3 ... submits it again (e.g. with
    ``accept_degraded`` after a red state step was reviewed); finished steps are reused."""
    if not model or not classifier_url:
        raise ValueError("The daily pipeline needs a parser model and a classifier URL")
    run_id = run_id or default_run_id()
    suffix = "" if attempt == 1 else f"-a{attempt}"
    marker = f"runs/{run_id}/pipeline_job{suffix}.json"
    if store.exists(marker):
        return store.read_json(marker)
    from google.cloud import aiplatform

    aiplatform.init(project=project, location=region, staging_bucket=pipeline_root)
    parameters = {"store": store.root, "run_id": run_id, "model": model, "project": project,
                  "classifier_url": classifier_url,
                  "classifier_backup_url": classifier_backup_url or "",
                  "accept_degraded": "true" if accept_degraded else "", "providers": providers}
    # A stable Vertex ID closes the gap between submit() and the GCS marker:
    # a retried launcher finds the already-created pipeline job.
    slug = re.sub(r"[^a-z0-9-]+", "-", run_id.lower()).strip("-")
    digest = sha256(run_id.encode()).hexdigest()[:12]
    prefix = "careergraph-daily-"
    job_id = prefix + slug[:min(90, 128 - len(prefix) - 13 - len(suffix))].rstrip("-") + "-" + digest + suffix
    job = aiplatform.PipelineJob(
        display_name=f"careergraph-{run_id}", template_path=template_path,
        job_id=job_id, pipeline_root=pipeline_root,
        parameter_values=parameters, enable_caching=False,
    )
    from google.api_core.exceptions import AlreadyExists

    try:
        job.submit(service_account=service_account)
    except AlreadyExists:
        job = aiplatform.PipelineJob.get(job_id, project=project, location=region)
    result = {"run_id": run_id, "attempt": attempt, "pipeline_job": job.resource_name}
    store.write_json(marker, result, create_only=False)
    return result
