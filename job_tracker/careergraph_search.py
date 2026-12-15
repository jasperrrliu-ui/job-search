"""Personal CareerGraph job search: new entry-level DS / MLE jobs matched against one resume.

Runs the vendored CareerGraph daily pipeline (careergraph/) on a private store, then matches
the jobs that are new in this run and emails the results.

    python -m job_tracker.careergraph_search daily --slot morning
    python -m job_tracker.careergraph_search setup              # once: top 16 of today's open jobs

Pipeline per run (careergraph/src/job-pipeline/DAILY.md):
    collect -> state -> parse -> publish-parsed      (only new or changed JDs are parsed)
then:
    daily: jobs whose ledger change is "new" (or "changed" and never sent), role DS / MLE,
           level new_grad / campus (no level stated and at most 2 years required counts as new_grad)
    setup: every open job that passes the same filter, ranked by embedding + BM25 (RRF),
           top 16
    -> resume extractor -> matcher -> recommender -> email

The resume is never in the repository: it is read from CG_RESUME_URI (a gs:// path). Its
structured profile is cached in the store by the PDF's SHA-256, so replacing the file is enough.

Environment:
    CG_STORE                    gs://bucket/prefix of this search's private pipeline store
    CG_RESUME_URI               gs://bucket/path/resume.pdf (or .docx)
    CAREERGRAPH_CLASSIFIER_URL  line classifier service (Cloud Run)
    OPENAI_BASE_URL, OPENAI_MODEL, GCP_PROJECT_ID   Vertex AI (gpt-oss + gemini-embedding)
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, MAIL_FROM   email (see mailer.py)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
CG = REPO / "careergraph"
PIPELINE = CG / "src" / "job-pipeline"
for extra in (PIPELINE, CG / "schemas", CG / "shared", CG / "src" / "retrieval"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

ROLE_FAMILIES = ("DS", "MLE")
LEVELS = ("new_grad", "campus")
SETUP_TOP = 16
TIMEZONE = ZoneInfo("America/New_York")
SLOTS = {"morning": "am", "afternoon": "pm"}
SENT_KEY = "notify/sent.json"
DELIVERY_KEY = "notify/deliveries/{date}_{slot}.json"
ACTION_ORDER = ("apply", "reframe", "build", "needs_review")
ACTION_TITLE = {"apply": "Apply", "reframe": "Reframe your resume, then apply",
                "build": "Build experience first", "needs_review": "Check eligibility first"}
PAY_DISCLOSURE = re.compile(  # same rule as the CareerGraph API: pay lines are not requirements
    r"^\s*(?:\$\s*\d[\d,.]*[kK]?\s*(?:$|[-–—/]|to\b|per\b|USD\b|CAD\b)|"
    r"(?:salary|compensation|pay|other types of pay)\s*:|(?:expected|total|starting|hourly) compensation\b|"
    r"hourly (?:masters |phd )?pay\b|wage notice\b)", re.I)


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise SystemExit(f"Set {name}")
    return value


def store():
    from careergraph_jobs.storage import ObjectStore
    return ObjectStore(env("CG_STORE"))


def run_id_for(slot: str, now: datetime | None = None) -> str:
    """run_<ET date>_am / _pm; setup uses _00setup so a later run on the same day still sorts after it."""
    day = (now or datetime.now(TIMEZONE)).astimezone(TIMEZONE).date().isoformat()
    suffix = "00setup" if slot == "setup" else SLOTS[slot]
    return f"run_{day}_{suffix}"


# ---------------------------------------------------------------- pipeline

def pipeline(run_id: str, workers: int) -> None:
    """collect -> state -> parse -> publish-parsed on CG_STORE. Every step is safe to rerun."""
    base = [sys.executable, "-m", "careergraph_jobs", "--store", env("CG_STORE")]
    model, classifier = env("OPENAI_MODEL"), env("CAREERGRAPH_CLASSIFIER_URL")
    steps = [
        ["collect", "--run-id", run_id, "--workers", str(workers)],
        # A personal search keeps going on a red day: new jobs found today are still real.
        ["state", "--run-id", run_id, "--accept-degraded", "true"],
        ["parse", "--run-id", run_id, "--parse-run-id", run_id, "--model", model,
         "--classifier-url", classifier, "--concurrency", "6"],
        ["publish-parsed", "--parse-run-id", run_id, "--project", env("GCP_PROJECT_ID"), "--allow-degraded"],
    ]
    environment = {**os.environ, "PYTHONPATH": str(PIPELINE)}
    for step in steps:
        print(f"\n== careergraph {step[0]} ({run_id})", flush=True)
        subprocess.run(base + step, cwd=PIPELINE, env=environment, check=True)


def load_release(st, folder: Path) -> dict:
    """Download the live release of CG_STORE. Returns paths and the manifest."""
    release_id = st.read_json("live/current.json")["release_id"]
    manifest = st.read_json(f"releases/{release_id}/manifest.json")
    files = {"jobs": "jobs.json", "jds": "jd_requirements.jsonl", "vectors": "job_embeddings.jsonl"}
    out = {"release_id": release_id, "manifest": manifest}
    for name, file_name in files.items():
        path = folder / file_name
        path.write_bytes(st.read_bytes(manifest[f"{'parses' if name == 'jds' else name}_key"]))
        out[name] = path
    return out


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]


def eligible_jobs(release: dict) -> dict[str, dict]:
    jobs = json.loads(release["jobs"].read_text(encoding="utf-8"))
    return {j["job_id"]: j for j in jobs if j["role_family"] in ROLE_FAMILIES and j["level"] in LEVELS}


def new_job_ids(st, run_id: str, sent: dict) -> set[str]:
    summary = st.read_json(f"runs/{run_id}/summary.json")
    rows = [json.loads(x) for x in st.read_bytes(summary["parse_queue_key"]).decode("utf-8").split("\n") if x.strip()]
    return {r["job_id"] for r in rows
            if r["lifecycle_status"] == "open" and (r["change"] == "new" or (r["change"] == "changed"
                                                                             and r["job_id"] not in sent))}


# ---------------------------------------------------------------- resume

def resume_profile(st, folder: Path) -> Path:
    """Structured resume profile for the PDF at CG_RESUME_URI, cached by the file's SHA-256."""
    from careergraph_jobs.storage import ObjectStore
    uri = env("CG_RESUME_URI")
    parent, _, name = uri.rpartition("/")
    data = ObjectStore(parent).read_bytes(name)
    digest = hashlib.sha256(data).hexdigest()
    cache_key = f"notify/resume/{digest[:32]}.json"
    out = folder / "resume_profile.json"
    if st.exists(cache_key):
        out.write_bytes(st.read_bytes(cache_key))
        return out
    source = folder / ("resume" + (Path(name).suffix or ".pdf"))
    source.write_bytes(data)
    extract_dir = folder / "profile"
    subprocess.run([sys.executable, str(CG / "src" / "resume-extractor" / "extract.py"), str(source),
                    "--resume-id", f"resume_{digest[:12]}", "--out", str(extract_dir)],
                   cwd=CG / "src" / "resume-extractor", check=True)
    out.write_bytes((extract_dir / "resume_profile.json").read_bytes())
    st.write_bytes(cache_key, out.read_bytes(), create_only=False)
    return out


# ---------------------------------------------------------------- matching

def match(job_ids: list[str], release: dict, profile: Path, folder: Path, preferences: dict | None = None) -> dict:
    """Matcher + recommender for these jobs. Returns the recommender report."""
    from role_concepts import role_of
    jobs = {j["job_id"]: j for j in json.loads(release["jobs"].read_text(encoding="utf-8"))}
    wanted = set(job_ids)
    selected = []
    for jd in read_jsonl(release["jds"]):
        if jd["job_id"] in wanted:
            jd["requirements"] = [r for r in jd["requirements"]
                                  if not (r.get("priority") != "eligibility"
                                          and r.get("kind") in {"capability", "qualification"}
                                          and PAY_DISCLOSURE.search(r.get("source_quote", "")))]
            job = jobs[jd["job_id"]]
            jd["role"] = role_of(job.get("role_family"), job.get("title", ""), jd["requirements"])
            selected.append(jd)
    shortlist = folder / "shortlist.jsonl"
    shortlist.write_text("".join(json.dumps(j, ensure_ascii=False) + "\n" for j in selected), encoding="utf-8")
    wanted_prefs = preferences or {"role_families": list(ROLE_FAMILIES), "levels": list(LEVELS)}
    preferences = folder / "preferences.json"
    preferences.write_text(json.dumps(wanted_prefs), encoding="utf-8")
    matches, report = folder / "matches", folder / "report.json"
    subprocess.run([sys.executable, str(CG / "src" / "matcher" / "match.py"), "--resume", str(profile),
                    "--preferences", str(preferences), "--jobs", str(release["jobs"]), "--jd", str(shortlist),
                    "--out", str(matches), "--workers", "4"]
                   + (["--offline"] if os.environ.get("CG_MATCH_OFFLINE") == "1" else []),
                   cwd=CG / "src" / "matcher", check=False)
    subprocess.run([sys.executable, str(CG / "src" / "recommender" / "report.py"), "--resume", str(profile),
                    "--matches", str(matches), "--jd", str(shortlist), "--out", str(report)],
                   cwd=CG / "src" / "recommender", check=True)
    return json.loads(report.read_text(encoding="utf-8"))


def rank_for_setup(release: dict, profile: Path, top: int = SETUP_TOP) -> list[str]:
    """Embedding + BM25 shortlist (RRF), then the best `top` across the chosen roles."""
    from retrieve import shortlist
    resume = json.loads(profile.read_text(encoding="utf-8"))
    result = shortlist(resume, {"role_families": list(ROLE_FAMILIES), "levels": list(LEVELS)},
                       index_path=release["vectors"], jobs_path=release["jobs"], jds_path=release["jds"])
    rows = [row for group in result["groups"] for row in group["candidates"]]
    rows.sort(key=lambda row: (-row["rrf_score"], row["job_id"]))
    return [row["job_id"] for row in rows[:top]]


# ---------------------------------------------------------------- email

def render(report: dict, jobs: dict[str, dict], heading: str, quality: str | None) -> str:
    lines = [heading, ""]
    if quality:
        lines += [f"Pipeline: {quality}", ""]
    by_action: dict[str, list[dict]] = {}
    for entry in report["jobs"]:
        by_action.setdefault(entry["action"], []).append(entry)
    for action in ACTION_ORDER + tuple(a for a in by_action if a not in ACTION_ORDER):
        entries = by_action.get(action, [])
        if not entries:
            continue
        lines += [f"== {ACTION_TITLE.get(action, action)} ({len(entries)})", ""]
        for entry in entries:
            job = jobs[entry["job_id"]]
            score = entry.get("match_score")
            coverage = entry.get("required_coverage")
            facts = [f"match {score:.0%}" if isinstance(score, (int, float)) else None,
                     f"required covered {coverage:.0%}" if isinstance(coverage, (int, float)) else None,
                     f"eligibility {entry.get('eligibility')}" if entry.get("eligibility") else None]
            lines.append(f"- {job['company']} | {job['title']}")
            lines.append(f"  {job.get('location') or 'Location not listed'} | {job['level']} | "
                         + " | ".join(f for f in facts if f))
            lines.append(f"  {job['source']['url']}")
            for note in entry.get("notes", [])[:3]:
                lines.append(f"  * [{note.get('type')}] {str(note.get('text', ''))[:220]}")
            lines.append("")
    plan = [("Show on your resume", report.get("show_on_resume", []), "skill"),
            ("Worth building", report.get("to_build", []), "name")]
    for title, groups, key in plan:
        if groups:
            lines += [f"== {title}", ""]
            lines += [f"- {g[key]} ({len({j['job_id'] for j in g['jobs']})} jobs)" for g in groups[:6]]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def send(subject: str, body: str) -> None:
    from .mailer import send_digest
    recipient = json.loads((REPO / "config" / "delivery.json").read_text(encoding="utf-8"))["recipient"]
    send_digest(subject, body, recipient)


def quality_line(st, run_id: str) -> str | None:
    key = f"runs/{run_id}/report.json"
    return st.read_json(key).get("line") if st.exists(key) else None


# ---------------------------------------------------------------- commands

def deliver(st, run_id: str, job_ids: list[str], release: dict, folder: Path, heading: str,
            subject: str, dry_run: bool) -> int:
    jobs = {j["job_id"]: j for j in json.loads(release["jobs"].read_text(encoding="utf-8"))}
    quality = quality_line(st, run_id)
    if job_ids:
        profile = resume_profile(st, folder)
        report = match(job_ids, release, profile, folder)
        body = render(report, jobs, heading, quality)
    else:
        report = {"jobs": []}
        body = f"{heading}\n\nNo new matching jobs this run.\n" + (f"\nPipeline: {quality}\n" if quality else "")
    print(body)
    if dry_run:
        return len(report["jobs"])
    send(subject, body)
    sent = st.read_json(SENT_KEY) if st.exists(SENT_KEY) else {}
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for entry in report["jobs"]:
        sent[entry["job_id"]] = {"sent_at": stamp, "action": entry["action"], "run_id": run_id}
    st.write_json(SENT_KEY, sent, create_only=False)
    return len(report["jobs"])


def daily(slot: str, workers: int, dry_run: bool, skip_pipeline: bool) -> int:
    st = store()
    run_id = run_id_for(slot)
    delivery_key = DELIVERY_KEY.format(date=run_id[4:14], slot=slot)
    if st.exists(delivery_key) and not dry_run:
        print(f"{slot} delivery for {run_id[4:14]} already sent")
        return 0
    if not skip_pipeline:
        pipeline(run_id, workers)
    sent = st.read_json(SENT_KEY) if st.exists(SENT_KEY) else {}
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        release = load_release(st, folder)
        pool = eligible_jobs(release)
        fresh = new_job_ids(st, run_id, sent)
        chosen = sorted(job_id for job_id in fresh if job_id in pool and job_id not in sent)
        print(f"{len(fresh)} new or changed jobs, {len(chosen)} are unsent DS/MLE new-grad/campus jobs")
        day = run_id[4:14]
        count = deliver(st, run_id, chosen, release, folder,
                        heading=f"CareerGraph {slot} search, {day}: {len(chosen)} new DS / MLE jobs",
                        subject=f"CareerGraph {slot}: {len(chosen)} new jobs ({day})", dry_run=dry_run)
    if not dry_run:
        st.write_json(delivery_key, {"run_id": run_id, "jobs": count}, create_only=False)
    return 0


def setup(workers: int, dry_run: bool, skip_pipeline: bool, top: int) -> int:
    st = store()
    run_id = run_id_for("setup")
    if not skip_pipeline:
        pipeline(run_id, workers)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        release = load_release(st, folder)
        profile = resume_profile(st, folder)
        chosen = rank_for_setup(release, profile, top)
        print(f"Setup shortlist: {len(chosen)} jobs")
        deliver(st, run_id, chosen, release, folder,
                heading=f"CareerGraph setup: top {len(chosen)} open DS / MLE new-grad and campus jobs",
                subject=f"CareerGraph setup: top {len(chosen)} jobs", dry_run=dry_run)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = ap.add_subparsers(dest="command", required=True)
    for name in ("daily", "setup"):
        command = commands.add_parser(name)
        command.add_argument("--workers", type=int, default=8, help="career pages polled at once")
        command.add_argument("--dry-run", action="store_true", help="print the email instead of sending it")
        command.add_argument("--skip-pipeline", action="store_true", help="reuse this run's finished pipeline")
        if name == "daily":
            command.add_argument("--slot", choices=sorted(SLOTS), required=True)
        else:
            command.add_argument("--top", type=int, default=SETUP_TOP)
    args = ap.parse_args()
    if args.command == "daily":
        return daily(args.slot, args.workers, args.dry_run, args.skip_pipeline)
    return setup(args.workers, args.dry_run, args.skip_pipeline, args.top)


if __name__ == "__main__":
    sys.exit(main())
