"""Validate the example files (or your own) against the contracts.

    python validate.py                 # checks examples/
    python validate.py path/to/dir     # checks job.json, jd_requirements.json, ... in that folder
"""

import json
import sys
from pathlib import Path

from models import JDRequirements, Job, MatchResult, Preferences, ResumeProfile

folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "examples"


def load(name, model):
    obj = model.model_validate(json.loads((folder / name).read_text(encoding="utf-8")))
    print(f"ok   {name}")
    return obj


job = load("job.json", Job)
jd = load("jd_requirements.json", JDRequirements)
resume = load("resume_profile.json", ResumeProfile)
preferences = load("preferences.json", Preferences)
match = load("match_result.json", MatchResult)

problems = [f"quote not in JD: {i}" for i in jd.check_quotes(job.description_text)]
problems += match.check_citations(jd, resume)
if jd.job_id != job.job_id or match.job_id != job.job_id:
    problems.append("job_id differs between files")

if problems:
    print("FAIL cross-checks:")
    for p in problems:
        print("  -", p)
    sys.exit(1)
print("ok   cross-checks (quotes found in JD, cited ids exist, every requirement has a result)")
