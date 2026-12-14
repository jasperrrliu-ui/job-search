"""Merge skill requirements that ask for the same skills, before a release is published.

Parser v6 keeps every selected line, so one skill often appears on several lines (Python in the
requirements and in two duties). Matched separately it would count three times in coverage and
in the ranking. Two skill requirements are the same when the sets of canonical names of their
``skills_any_of`` are equal (canonical names come from ``data/aliases.json``, the table the
matcher uses). The one with the highest priority is kept (eligibility > required > preferred;
the earlier one on ties). Capabilities and qualifications are never merged.

The full parse stays in the parse cache; only the published ``jd_requirements.jsonl`` is merged,
so the app, the matcher and the recommender all see the same requirement list.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "shared") not in sys.path:
    sys.path.insert(0, str(ROOT / "shared"))
from normalize import Normalizer  # noqa: E402

DEDUPE_VERSION = "skill-dedupe-v1"
RANK = {"eligibility": 0, "required": 1, "preferred": 2}
_NORMALIZER: Normalizer | None = None


def _normalizer() -> Normalizer:
    global _NORMALIZER
    if _NORMALIZER is None:
        _NORMALIZER = Normalizer()
    return _NORMALIZER


def dedupe_skills(parsed: dict) -> tuple[dict, int]:
    """(JDRequirements dict with duplicate skill requirements removed, number removed)."""
    norm = _normalizer()
    best: dict[frozenset, dict] = {}
    for req in parsed["requirements"]:
        if req["kind"] != "skill" or not req.get("skills_any_of"):
            continue
        key = frozenset(norm.canonical(s["raw"]) for s in req["skills_any_of"])
        kept = best.get(key)
        if kept is None or RANK[req["priority"]] < RANK[kept["priority"]]:
            best[key] = req
    keep_ids = {r["id"] for r in best.values()}
    out = [r for r in parsed["requirements"]
           if r["kind"] != "skill" or not r.get("skills_any_of") or r["id"] in keep_ids]
    return {**parsed, "requirements": out}, len(parsed["requirements"]) - len(out)
