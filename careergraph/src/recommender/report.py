"""Build the recommendation report for one resume from the matcher's outputs.

    uv run report.py --resume path/to/resume_profile.json --matches path/to/match_results/ \
                     --jd ../../data/labels/jd_requirements/ --out out/report.json

--matches: a folder of match_result .json files (what match.py writes; ranking.json is skipped).
--jd:      the jd_requirements for those jobs (.json, .jsonl or a folder), matched by job_id.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from recommender import build_report  # noqa: E402


def load_many(path: Path) -> list[dict]:
    if path.is_dir():
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(path.glob("*.json"))]
    if path.suffix == ".jsonl":
        return [json.loads(x) for x in path.read_text(encoding="utf-8").split("\n") if x.strip()]
    return [json.loads(path.read_text(encoding="utf-8"))]


def print_report(report: dict, top: int = 5) -> None:
    print(f"\n=== {report['resume_id']} ===")
    for job in report["jobs"][:top]:
        coverage = "unable to assess" if job["required_coverage"] is None else f"{job['required_coverage']:.0%}"
        print(f"{job['rank']:>2}. {job['job_id']:<28} {job['action']:<13} eligibility={job['eligibility']:<8}"
              f" required coverage={coverage}")
        for n in job["notes"][:3]:
            print(f"      [{n['type']}] {n['text'][:150]}")
        if job["more_notes"] or len(job["notes"]) > 3:
            print(f"      ... {len(job['notes']) - 3 + job['more_notes']} more")
    n = len(report["jobs_within_reach"])

    def where(jobs):
        req = {j["job_id"] for j in jobs if j["priority"] == "required"}
        pref = {j["job_id"] for j in jobs if j["priority"] == "preferred"} - req
        parts = [f"required in {len(req)} of {n}"] * bool(req) + [f"preferred in {len(pref)} of {n}"] * bool(pref)
        return ", ".join(parts) + " jobs within reach"

    if not n:
        print("  No job within reach yet (eligible and at least 50% of required work covered); see the notes above.")
        return
    if report["show_on_resume"]:
        print("  Show on your resume (you list it, but no bullet uses it):")
        for g in report["show_on_resume"][:5]:
            print(f"    {g['skill']:<30} {where(g['jobs'])}")
    if report["to_build"]:
        print("  To build (no resume line shows it):")
        for g in report["to_build"][:6]:
            print(f"    {g['name'][:60]:<62} {where(g['jobs'])}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--resume", type=Path, required=True)
    ap.add_argument("--matches", type=Path, required=True)
    ap.add_argument("--jd", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("out/report.json"))
    ap.add_argument("--max-notes", type=int, default=6)
    args = ap.parse_args()

    resume = json.loads(args.resume.read_text(encoding="utf-8"))
    jds = {j["job_id"]: j for j in load_many(args.jd)}
    matches = [m for m in load_many(args.matches) if isinstance(m, dict) and "results" in m]
    missing = [m["job_id"] for m in matches if m["job_id"] not in jds]
    if missing:
        sys.exit(f"No jd_requirements for: {missing}")
    report, problems = build_report(resume, [(m, jds[m["job_id"]]) for m in matches], max_notes=args.max_notes)
    if problems:
        print("PROBLEMS:\n  " + "\n  ".join(problems))
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print_report(report)
    print(f"\nReport: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
