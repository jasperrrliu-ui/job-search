"""Turn per-requirement results into a summary, a match score, one action, and notes. All code, no LLM.

Policy: docs/MATCHING_POLICY.md (v2, Dec 2026; replaces PPT slide 13).
  1. eligibility not_met                                     -> needs_review (knockout)
  2. score >= APPLY_AT and no required sentence below 0.5     -> apply
  3. 2+ required sentences at 0.25 or less (Skills only/absent) -> build
  4. score >= REFRAME_AT                                      -> reframe
  5. otherwise                                                -> build
The score is a weighted average of per-requirement credit (work evidence 1.0, project or education 0.8,
partial 0.5, Skills section only 0.25, nothing 0); required lines weigh 1.0, preferred 0.3; rows the
parser cut from one JD sentence are averaged first. Uncertain results and soft skills are not scored,
so they never block; an eligibility "unknown" never blocks either. Both become notes to check.

Duty lines ("What you'll do", shared/jd_sections.py) are filed as preferred by the parser. They are
not nice-to-haves: not scored and not noted when the posting has required lines. A posting with no
required line is scored on its duty lines instead.
"""

from __future__ import annotations

from jd_sections import duty_ids
from role_concepts import CORE, importance

ACTION_ORDER = {"apply": 0, "reframe": 1, "needs_review": 2, "build": 3}

APPLY_AT = 0.80         # thresholds: calibrate on hand-labelled runs (labels.csv, should_rank)
REFRAME_AT = 0.55
MAX_GAPS = 2            # this many required lines at 0.25 or less (Skills only / absent) force "build"
WEIGHT = {"required": 1.0, "preferred": 0.3}
PREFERRED_SHARE = 0.30  # nice-to-haves never carry more than 30% of a score
WORK, OTHER, PARTIAL, LISTED = 1.0, 0.8, 0.5, 0.25


def _get(r, key):
    return r[key] if isinstance(r, dict) else getattr(r, key)


def credit(r, core: bool = False) -> float | None:
    """Credit for one result; None = not scored (uncertain, soft skill).
    A core line shown only by a project or the degree earns partial credit: depth needs work evidence."""
    status, ids = _get(r, "status"), _get(r, "evidence_ids")
    if not isinstance(r, dict) and r.soft:
        return None
    if status == "supported":
        if any(i.startswith("E") and not i.startswith("ED") for i in ids):
            return WORK
        return PARTIAL if core else OTHER
    if status == "partial":
        return PARTIAL
    if status == "insufficient":
        return LISTED if _get(r, "evidence_type") == "listed_only" else 0.0
    return None


def sentence_credits(results: list, requirements: list[dict], soft_ids: set[str] = frozenset(),
                     role: str | None = None) -> list[tuple]:
    """(weight, quote, credit) per JD sentence that is scored. Rows cut from one sentence are averaged.
    weight = WEIGHT[priority], times the line's importance for this role when it is required
    (shared/role_concepts.py: core 2.0, standard 1.0, minor 0.5)."""
    quote = {q["id"]: q["source_quote"] for q in requirements}
    duties = duty_ids({"requirements": requirements})
    has_required = any(q["priority"] == "required" for q in requirements)
    groups: dict[tuple, list[float]] = {}
    for r in results:
        rid, prio = _get(r, "requirement_id"), _get(r, "priority")
        if prio == "eligibility" or rid in soft_ids:
            continue
        if rid in duties:
            if has_required:
                continue                                    # a duty is what the job does
            prio = "required"                               # no required lines: duties stand in for them
        imp = importance(quote[rid], role) if prio == "required" else 1.0
        c = credit(r, core=imp == CORE)
        if c is not None:
            groups.setdefault((prio, quote[rid], imp), []).append(c)
    return [(WEIGHT[prio] * imp, q, sum(cs) / len(cs), prio) for (prio, q, imp), cs in groups.items()]


def match_score(results: list, requirements: list[dict], soft_ids: set[str] = frozenset(),
                role: str | None = None) -> float | None:
    """Weighted share of the posting the resume shows, 0..1; None when nothing can be scored."""
    sentences = sentence_credits(results, requirements, soft_ids, role)
    required = sum(w for w, _, _, p in sentences if p == "required")
    preferred = sum(w for w, _, _, p in sentences if p != "required")
    if not required + preferred:
        return None
    # A posting with few required lines and many nice-to-haves is still judged mostly on what it requires.
    scale = 1.0
    if required and preferred / (required + preferred) > PREFERRED_SHARE:
        scale = PREFERRED_SHARE * required / ((1 - PREFERRED_SHARE) * preferred)
    total = required + scale * preferred
    got = sum(w * c * (1.0 if p == "required" else scale) for w, _, c, p in sentences)
    return round(got / total, 3)


def decide(results: list, requirements: list[dict], soft_ids: set[str] = frozenset(), role: str | None = None) -> str:
    if any(_get(r, "priority") == "eligibility" and _get(r, "status") == "not_met" for r in results):
        return "needs_review"
    sentences = sentence_credits(results, requirements, soft_ids, role)
    score = match_score(results, requirements, soft_ids, role)
    required = [c for _, _, c, p in sentences if p == "required"]
    if score is None:
        return "needs_review"                               # nothing to judge the posting on
    if score >= APPLY_AT and all(c >= 0.5 for c in required):
        return "apply"
    if sum(c <= LISTED for c in required) >= MAX_GAPS:
        return "build"                                      # 2+ required lines shown nowhere, or only in Skills
    return "reframe" if score >= REFRAME_AT else "build"


def basis(results: list, requirements: list[dict]) -> list:
    """The results that decide the action: required ones, or the duty lines when nothing is required."""
    req = [r for r in results if r.priority == "required"]
    if req:
        return req
    duties = duty_ids({"requirements": requirements})
    return [r for r in results if r.requirement_id in duties]


def summarize(results: list, requirements: list[dict]) -> dict:
    elig = [r for r in results if r.priority == "eligibility"]
    if any(r.status == "not_met" for r in elig):
        eligibility = "not_met"
    elif any(r.status == "unknown" for r in elig):
        eligibility = "unknown"
    else:
        eligibility = "met"
    req = [r for r in results if r.priority == "required"]
    duties = duty_ids({"requirements": requirements})
    pref = [r for r in results if r.priority == "preferred" and r.requirement_id not in duties]
    return {
        "eligibility": eligibility,
        "required_supported": sum(r.status == "supported" for r in req),
        "required_assessed": len(req),
        "preferred_supported": sum(r.status == "supported" for r in pref),
        "preferred_assessed": len(pref),
        "unresolved_requirements": [q["id"] for q in requirements if q["status"] == "unresolved"],
    }


def short(quote: str, n: int = 90) -> str:
    return quote if len(quote) <= n else quote[: n - 1].rstrip() + "…"


def recommend(results: list, requirements: list[dict], role: str | None = None) -> dict:
    quote = {q["id"]: q["source_quote"] for q in requirements}
    duties = duty_ids({"requirements": requirements})
    req = basis(results, requirements)
    notes = []

    for r in results:
        if r.priority == "eligibility" and r.status == "not_met":
            notes.append(("review", f"Not eligible: {r.reason}", [r.requirement_id]))
        elif r.priority == "eligibility" and r.status == "unknown":
            notes.append(("review", f"Please confirm: {r.reason}",
                          [r.requirement_id] + r.evidence_ids))
    if req and req[0].priority != "required":
        notes.append(("review", "This posting lists no explicit requirements; judged on its responsibilities.",
                      [r.requirement_id for r in req]))
    for r in req:
        if r.status == "insufficient" and not r.soft:
            notes.append(("build", f"Gap: \"{short(quote[r.requirement_id])}\". Build or add evidence for it.",
                          [r.requirement_id]))
        elif r.status == "partial" and r.evidence_type == "listed_only":
            notes.append(("reframe", f"{r.reason} Add a bullet showing how you used it "
                                     f"(\"{short(quote[r.requirement_id])}\").", [r.requirement_id]))
        elif r.status == "partial" and r.method == "llm":
            notes.append(("reframe", f"Partly shown in {', '.join(r.evidence_ids)} for "
                                     f"\"{short(quote[r.requirement_id])}\": {r.reason}",
                          [r.requirement_id] + r.evidence_ids))
        elif r.status == "partial":
            notes.append(("reframe", f"{r.reason} Make the depth visible for \"{short(quote[r.requirement_id])}\": "
                                     f"expand {', '.join(r.evidence_ids) or 'a bullet'} with scope and results.",
                          [r.requirement_id] + r.evidence_ids))
        elif r.status == "uncertain" and not r.soft:
            notes.append(("review", f"Could not decide: \"{short(quote[r.requirement_id])}\". {r.reason}",
                          [r.requirement_id] + r.evidence_ids))
        elif r.status in ("uncertain", "insufficient") and r.soft:
            notes.append(("review", f"Soft skill, show it in your cover letter or interview: "
                                    f"\"{short(quote[r.requirement_id])}\"", [r.requirement_id]))
    for r in results:
        if (r.priority == "preferred" and r.status == "insufficient" and not r.soft
                and r.requirement_id not in duties and r not in req):
            notes.append(("build", f"Nice to have: \"{short(quote[r.requirement_id])}\"", [r.requirement_id]))

    action = decide(results, requirements, role=role)
    return {"action": action, "match_score": match_score(results, requirements, role=role),
            "notes": [{"type": t, "text": x, "cites": c} for t, x, c in notes]}


def score(match: dict) -> tuple:
    """Sort key for ranking jobs: action, then eligibility, then match score (highest first)."""
    s = match["summary"]
    elig = {"met": 0, "unknown": 1, "not_met": 2}[s["eligibility"]]
    return (ACTION_ORDER[match["recommendation"]["action"]], elig, -(match["recommendation"].get("match_score") or 0))
