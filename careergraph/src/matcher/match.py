"""Matcher: resume_profile.json + jd_requirements -> match_result.json (one per job) + ranking.

    # one resume against one or many jobs (needs OPENAI_BASE_URL / OPENAI_MODEL for the LLM judge)
    python match.py --resume profile.json --jd ../../data/labels/jd_requirements/ --out out/
    # offline: replay saved LLM judgments, or skip the LLM entirely
    python match.py --resume profile.json --jd reqs.json --judgments saved.json --out out/
    python match.py --resume profile.json --jd ../../data/labels/jd_requirements/ --offline

Routing (each requirement goes to exactly one judge):
    eligibility + degree/years paths        -> code (rules.match_degree_years)
    eligibility, unresolved                 -> code (rules.match_unresolved_eligibility)
    skill with skills_any_of                -> code + alias table (rules.match_skill); a skill the
                                               resume never names goes on to the LLM judge ("judge only")
    qualification paths, not eligibility    -> code, mapped to supported / insufficient / uncertain
    everything else (capabilities, unresolved clauses) -> LLM judge (judge.py), checked by code
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path[:0] = [str(REPO / "schemas"), str(REPO / "shared")]

from judge import CONTEXT_JUDGE_VERSION, JUDGE_VERSION, NO_JUDGMENT, is_soft, judge  # noqa: E402
from models import JDRequirements, Job, MatchResult, Preferences, ResumeProfile  # noqa: E402
from normalize import Normalizer  # noqa: E402
import llm_client  # noqa: E402,F401  (loads the repo .env, if any)
from recommend import recommend, score, summarize  # noqa: E402
from rules import (INFO_REASON, Result, SkillIndex, classify_experience, duration_years, match_degree_years,  # noqa: E402
                   match_skill, match_unresolved_eligibility)
from source_context import validate_source_context  # noqa: E402

MATCHER_VERSION = "matcher-v0.4"
QUAL_TO_SKILL_STATUS = {"met": "supported", "not_met": "insufficient", "unknown": "uncertain"}


def route(req: dict) -> str:
    if req["priority"] == "eligibility":
        if req["kind"] == "qualification" and req["status"] == "resolved" and req["qualification_any_of"]:
            return "degree_years"
        return "eligibility_text"
    if req["kind"] == "skill" and req["status"] == "resolved" and req["skills_any_of"]:
        return "skill"
    if req["kind"] == "qualification" and req["status"] == "resolved" and req["qualification_any_of"]:
        return "degree_years_soft"
    return "llm"


def match_one(resume: dict, jd: dict, *, normalizer: Normalizer, as_of: date, judge_call, model: str,
              source_context: list[dict] | None = None, name_fallback: bool | None = None):
    """Return (match_result dict, notes list). judge_call(messages, model) -> payload dict.

    name_fallback: send a skill the resume never names to the LLM judge. Default: on, except with the
    offline judge, which cannot judge anything (the offline demo keeps the alias table's "missing")."""
    if name_fallback is None:
        name_fallback = judge_call is not offline_judge
    if source_context is not None and (not 1 <= len(source_context) <= 2 or any(
        c["job_id"] != jd["job_id"] or c["snapshot_id"] != jd["snapshot_id"] for c in source_context
    )):
        raise ValueError("Retrieved JD context must contain 1-2 chunks from this job and snapshot")
    idx = SkillIndex(resume, normalizer)
    parent = {ev["id"]: ev["parent_id"] for ev in resume["evidence"]}
    exp_by_id = {e["id"]: e for e in resume["experience"]}

    def years_with(bullet_ids: list[str]):
        total = 0.0
        for pid in {parent[b] for b in bullet_ids if parent.get(b) in exp_by_id}:
            exp = exp_by_id[pid]
            if classify_experience(exp) == "counts":
                y = duration_years(exp, as_of)
                if y is None:
                    return None
                total += y
        return total

    text_of = {ev["id"]: ev["source_text"] for ev in resume["evidence"]}

    def depth_evidence(bullet_ids: list[str]):
        """Bullets that show depth: a work bullet (job or internship, not a project) with numbers
        (scale or result), or 2+ full-time years with the skill."""
        work = [b for b in bullet_ids if parent.get(b) in exp_by_id]
        full_time = [b for b in work if classify_experience(exp_by_id[parent[b]]) == "counts"]
        numeric = [b for b in work if re.search(r"\d", text_of[b])]
        if numeric:
            return numeric, "with numbers (scale or results) at work"
        years = years_with(full_time) if full_time else None
        if years is not None and years >= 2:
            return full_time, f"across {years:.1f} years of full-time work"
        return [], None

    results: dict[str, Result] = {}
    to_llm, only = [], {}
    for req in jd["requirements"]:
        how = route(req)
        if how == "degree_years":
            results[req["id"]] = match_degree_years(req, resume, as_of)
        elif how == "eligibility_text":
            results[req["id"]] = match_unresolved_eligibility(req, resume, as_of)
        elif how == "skill":
            r = match_skill(req, idx, years_with, depth_evidence)
            if name_fallback and r.status == "insufficient":
                # No bullet names it (it may be in the Skills section). That is no proof of a gap
                # ("AI tools" vs RAG and prompt engineering, "deep learning" vs a YOLOv8 pipeline):
                # the LLM judges the skill against the bullets instead.
                to_llm.append(req)
                only[req["id"]] = [s["raw"] for s in req["skills_any_of"]]
            else:
                results[req["id"]] = r
        elif how == "degree_years_soft":
            r = match_degree_years(req, resume, as_of)
            r.status = QUAL_TO_SKILL_STATUS[r.status]
            results[req["id"]] = r
        else:
            to_llm.append(req)

    # A JD line like "strong SQL, Python and dbt" becomes skill requirements (checked by code above) plus
    # a capability requirement with the same quote: tell the LLM to skip those skills, so they are not
    # judged twice.
    skills_by_quote: dict[str, list[str]] = {}
    for req in jd["requirements"]:
        if route(req) == "skill":
            skills_by_quote.setdefault(req["source_quote"], []).extend(s["raw"] for s in req["skills_any_of"])
    checked_elsewhere = {r["id"]: skills_by_quote[r["source_quote"]] for r in to_llm
                         if r["source_quote"] in skills_by_quote and r["id"] not in only}

    notes = []
    if to_llm:
        judged, notes = judge(to_llm, resume, judge_call, model, checked_elsewhere=checked_elsewhere,
                              source_context=source_context, only=only)
        for req in to_llm:
            j = judged[req["id"]]
            ids = j["evidence_ids"]
            ev_type = "none" if not ids else ("bullet" if any("." in i for i in ids) else "record")
            reason, status, soft = j["reason"], j["status"], is_soft(req["source_quote"])
            if req["id"] in only:
                # A named skill is either shown in a bullet or it is a gap: never "uncertain".
                listed = [n for n in only[req["id"]] if normalizer.canonical(n) in idx.listed]
                if status == "uncertain" and reason != NO_JUDGMENT:      # a failed call is no gap
                    status, ids = "insufficient", []
                if status == "insufficient":
                    ev_type = "listed_only" if listed else "none"
                    if listed and "skills" not in reason.lower():
                        reason = f"{' or '.join(listed)} is only in the skills section. " + reason
            elif soft and status == "insufficient":
                status, reason = "uncertain", "Soft skill, hard to show on a resume. " + reason
            results[req["id"]] = Result(req["id"], req["priority"], "llm", status, ids, ev_type, reason, soft=soft)

    ordered = [results[r["id"]] for r in jd["requirements"]]
    match = {
        "resume_id": resume["resume_id"],
        "job_id": jd["job_id"],
        "snapshot_id": jd["snapshot_id"],
        "matcher_version": f"{MATCHER_VERSION}+{JUDGE_VERSION}+{normalizer.version}"
                           + (f"+{CONTEXT_JUDGE_VERSION}" if source_context else ""),
        "results": [r.as_dict() for r in ordered],
        "summary": summarize(ordered, jd["requirements"]),
        "recommendation": recommend(ordered, jd["requirements"], role=jd.get("role")),
    }
    return match, notes


def validate_match(match: dict, jd: dict, resume: dict) -> list[str]:
    """Everything the team agreed to check, whether a result came from code or the LLM."""
    problems = []
    try:
        m = MatchResult.model_validate(match)           # vocabulary, eligibility words, field types
        j = JDRequirements.model_validate(jd)
        r = ResumeProfile.model_validate(resume)
    except Exception as e:                                # noqa: BLE001
        return [f"schema: {e}"]
    problems += m.check_citations(j, r)                   # ids exist, every requirement has a result
    ids = [x.requirement_id for x in m.results]
    problems += [f"duplicate result for {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    prio = {q.id: q.priority for q in j.requirements}
    for x in m.results:
        if prio.get(x.requirement_id) != x.priority:
            problems.append(f"{x.requirement_id}: priority {x.priority} != requirement {prio.get(x.requirement_id)}")
        if x.status in ("supported", "met") and not x.evidence_ids and x.reason != INFO_REASON:
            problems.append(f"{x.requirement_id}: {x.status} without evidence")
        if x.status in ("insufficient", "not_met") and x.evidence_ids:
            problems.append(f"{x.requirement_id}: {x.status} but cites evidence")
        if (x.evidence_type == "none") != (not x.evidence_ids) and x.evidence_type != "listed_only":
            problems.append(f"{x.requirement_id}: evidence_type {x.evidence_type} does not fit evidence_ids")
    valid = r.all_ids() | set(prio)
    for n in m.recommendation.notes:
        problems += [f"note cites unknown id {c}" for c in n.cites if c not in valid]
    return problems


def run_parallel(fn, items: list, workers: int, on_result=None) -> list:
    """pool.map that still stops on Ctrl+C (on Windows a blocked pool.map ignores it).
    Results keep the order of items."""
    import concurrent.futures as cf
    pool = cf.ThreadPoolExecutor(max_workers=max(1, workers))
    futures = [pool.submit(fn, x) for x in items]
    try:
        pending = set(futures)
        while pending:
            done, pending = cf.wait(pending, timeout=0.5)     # short waits so Ctrl+C gets through
            for f in done:
                result = f.result()                           # re-raise a worker's error right away
                if on_result is not None:
                    on_result(result)
        pool.shutdown()
        return [f.result() for f in futures]
    except KeyboardInterrupt:
        print("\nStopped (Ctrl+C). Finished LLM answers are cached; re-run to continue.", flush=True)
        os._exit(130)                                         # do not wait for calls still in flight


def load_jds(path: Path) -> list[dict]:
    if path.is_dir():
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(path.glob("*.json"))]
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]
    return [json.loads(path.read_text(encoding="utf-8"))]


def safe_name(job_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", job_id)


def offline_judge(messages, model):
    """No LLM: every LLM-routed requirement comes back 'uncertain'. For tests and dry runs."""
    ids = re.findall(r"^(R\d+):", messages[1]["content"].split("Resume evidence:")[0], re.M)
    return {"judgments": [{"requirement_id": i, "type": "technical", "status": "uncertain", "evidence_ids": [],
                           "reason": "Offline run: the LLM judge was not called."} for i in ids]}


def make_judge_call(judgments_file: Path | None, offline: bool = False):
    """Live LLM call, or replay of saved judgments keyed by the requirement ids in the prompt."""
    if offline:
        return offline_judge
    if judgments_file is None:
        from llm_client import call_json
        return call_json
    saved = json.loads(judgments_file.read_text(encoding="utf-8"))

    def replay(messages, model):
        text = messages[1]["content"]
        for payload in saved.values():
            ids = {j["requirement_id"] for j in payload.get("judgments", [])}
            if ids and all(re.search(rf"^{re.escape(i)}:", text, re.M) for i in ids):
                return payload
        raise KeyError("no saved judgments match this prompt")
    return replay


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--resume", type=Path, required=True)
    ap.add_argument("--preferences", type=Path, required=True, help="one request's independent preferences JSON")
    ap.add_argument("--jobs", type=Path, required=True, help="raw job.json with role_family and level for hard filtering")
    ap.add_argument("--jd", type=Path, required=True, help="jd_requirements .json, .jsonl, or a folder of .json")
    ap.add_argument("--context", type=Path, help="retrieved JD chunks for precisely the filtered shortlist")
    ap.add_argument("--out", type=Path, default=Path("out"))
    ap.add_argument("--as-of", type=date.fromisoformat, default=date.today(), help="date used for 'Present' and enrollment")
    ap.add_argument("--judgments", type=Path, help="saved LLM judgments (offline replay)")
    ap.add_argument("--offline", action="store_true", help="do not call the LLM; LLM-routed requirements -> uncertain")
    ap.add_argument("--workers", type=int, default=2, help="jobs judged in parallel; the API passes CAREERGRAPH_MATCH_WORKERS (default 6). "
                         "Too many gives HTTP 429 from Vertex, which llm_client retries with waits")
    args = ap.parse_args()

    resume = ResumeProfile.model_validate_json(args.resume.read_text(encoding="utf-8")).model_dump()
    preferences = Preferences.model_validate_json(args.preferences.read_text(encoding="utf-8"))
    raw_jobs = json.loads(args.jobs.read_text(encoding="utf-8"))
    if not isinstance(raw_jobs, list):
        sys.exit("--jobs must contain a JSON array of job records")
    jobs = {job.job_id: job for job in (Job.model_validate(row) for row in raw_jobs)}
    jds = []
    for jd in load_jds(args.jd):
        job = jobs.get(jd["job_id"])
        if job is None:
            sys.exit(f"JD {jd['job_id']} has no job metadata in --jobs")
        if jd["snapshot_id"] != job.snapshot_id:
            sys.exit(f"JD {jd['job_id']} snapshot differs from --jobs")
        if job.role_family in preferences.role_families and job.level in preferences.levels:
            jds.append(jd)
    print(f"Preference filter selected {len(jds)} parsed jobs", flush=True)
    contexts = {}
    if args.context:
        try:
            contexts = validate_source_context(json.loads(args.context.read_text(encoding="utf-8")), jobs, jds)
        except ValueError as exc:
            sys.exit(f"Invalid --context: {exc}")
    model = os.environ.get("OPENAI_MODEL", "")
    if not (args.judgments or args.offline) and not model:
        sys.exit("Set OPENAI_BASE_URL / OPENAI_MODEL for the LLM judge, or pass --judgments for an offline run.")
    normalizer = Normalizer()
    judge_call = make_judge_call(args.judgments, args.offline)

    def run(jd):
        match, notes = match_one(resume, jd, normalizer=normalizer, as_of=args.as_of, judge_call=judge_call,
                                 model=model, source_context=contexts.get(jd["job_id"]))
        return jd, match, notes, validate_match(match, jd, resume)

    args.out.mkdir(parents=True, exist_ok=True)
    def save_completed(output):
        jd, match, _, _ = output
        target = args.out / f"{safe_name(jd['job_id'])}.json"
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(match, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(target)

    outputs = run_parallel(run, jds, args.workers, on_result=save_completed)

    failed = 0
    for jd, match, notes, problems in outputs:
        if problems:
            failed += 1
            print(f"[{jd['job_id']}] VALIDATION FAILED: {problems}")
        for n in notes:
            print(f"[{jd['job_id']}] judge: {n}")

    ranked = sorted((m for _, m, _, _ in outputs), key=score)
    ranking = [{"rank": i, "job_id": m["job_id"], "action": m["recommendation"]["action"],
                "eligibility": m["summary"]["eligibility"],
                "required": f"{m['summary']['required_supported']}/{m['summary']['required_assessed']}",
                "preferred": f"{m['summary']['preferred_supported']}/{m['summary']['preferred_assessed']}"}
               for i, m in enumerate(ranked, 1)]
    (args.out / "ranking.json").write_text(json.dumps(ranking, indent=2), encoding="utf-8")
    print(f"\n{'rank':<6}{'job_id':<34}{'action':<14}{'eligibility':<13}{'required':>9}{'preferred':>11}")
    for row in ranking:
        print(f"{row['rank']:<6}{row['job_id']:<34}{row['action']:<14}{row['eligibility']:<13}"
              f"{row['required']:>9}{row['preferred']:>11}")
    print(f"\n{len(outputs) - failed}/{len(outputs)} match results passed validation -> {args.out}/")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
