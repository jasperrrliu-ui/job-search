"""Infer entry-level recommendation metadata from grounded parser records.

Works on ``JDRequirements.requirements`` from parser v6 (qualification paths on G lines).

Rule (MS4): title keywords (intern / new grad / campus) decide first. Otherwise any
non-preferred requirement whose minimum professional experience is above two years
excludes the job. Preferred experience never excludes.

* required and unspecified priorities both count: the parser marks "unspecified"
  whenever a line and its heading do not say required/preferred, which covers many
  real minimums ("5+ years of experience" under a plain "Qualifications" heading).
* A year value counts only when the quote states it as a minimum. "Up to / less
  than N years" is a maximum and never excludes.
* OR alternatives take the lowest path; separate requirements are AND (the highest).
* needs_review rows still provide exclusion evidence, because grounding already
  verified that the number is in the quote; they only block the positive
  ``new_grad`` label.
"""
from __future__ import annotations

import math
import re

from . import parse_contract  # noqa: F401 - puts src/jd-parser on sys.path
from .contract import careergraph_level
from qualification_terms import DEGREE_PATTERNS, YEARS, minimum_years  # noqa: E402

LEVEL_VERSION = "required-experience-level-v3"
_YEAR_KINDS = {"experience", "education", "qualification"}
MAX_ENTRY_YEARS = 2
# No entry-relevant experience minimum is this large; a bigger number is company
# history ("for more than 90 years") misread as a requirement.
MAX_PLAUSIBLE_YEARS = 20


_OR = re.compile(r"\bor\b", re.I)
_OR_EQUIVALENT = re.compile(r"\bor\s+(?:an?\s+|other\s+)?(?:equivalent|comparable)\b", re.I)
_ARTICLE = re.compile(r"\s*(?:an?|the)\s+", re.I)


def _degree_follows(tail: str) -> bool:
    """True when the words right after "or" name a degree ("or a PhD", "or an MS/PhD")."""
    tail = tail.lstrip()
    article = _ARTICLE.match(tail)
    if article:
        tail = tail[article.end():]
    return any(p.match(tail) for p in DEGREE_PATTERNS.values())


def _years_alternative(quote: str) -> str | None:
    """How an "or" in a year requirement offers another way to qualify.

    "equivalent": "or equivalent/comparable ..."           -> years are not a hard minimum
    "years":      another year amount after the "or"        -> the smallest amount applies
                  ("1+ years for PhDs or 3+ years for MS", "5+ years, or a Master's and 3+ years")
    "degree":     a degree right after the "or", no years   -> years are not a hard minimum
                  ("4+ years of experience or a PhD")
    None:         the "or" only lists fields, tools or titles ("5+ years as a Data Engineer
                  or similar", "3+ years in Python or R; BS in CS") -> the years still count
    """
    if _OR_EQUIVALENT.search(quote):
        return "equivalent"
    spans = [m.span() for m in YEARS.finditer(quote)]
    if not spans:
        return None
    found = None
    for match in _OR.finditer(quote):
        before = any(end <= match.start() for _, end in spans)
        after = any(start >= match.end() for start, _ in spans)
        if before and after:
            return "years"
        if before and _degree_follows(quote[match.end():]):
            found = "degree"
    return found


_NON_DEGREE_CREDENTIAL = re.compile(r"\b(?:diploma|ged|associate[’']?s?\s+degree)\b", re.I)


def _is_degree_path(quote: str) -> bool:
    """A row that pairs a credential with years ("Bachelor's degree and 2 years of ...")."""
    return bool(YEARS.search(quote)) and (any(p.search(quote) for p in DEGREE_PATTERNS.values())
                                          or bool(_NON_DEGREE_CREDENTIAL.search(quote)))


def requirement_years(row) -> float | None:
    """Minimum years a single requirement asks for, or None when it states none."""
    quote = row.source_quote
    textual = minimum_years(quote)
    paths = row.qualification_any_of or []
    structured = []
    if any(p.min_years is not None for p in paths):
        # An OR path without years allows zero years.
        structured = [p.min_years if p.min_years is not None else 0.0 for p in paths]
        # Drop values the quote only states as a maximum ("up to 3 years").
        structured = [v for v in structured if math.isfinite(v) and v >= 0 and (v == 0 or v in textual)]
    if not structured and not re.search(r"\bexperience\b", quote, re.I):
        # Text-only evidence must say "experience": "within 2 years of graduation",
        # "a 3 year program" and "for more than 90 years" are not experience minimums.
        return None
    if not structured and not textual:
        return None
    if structured:
        return min(structured)  # OR paths: the easiest path decides
    alternative = _years_alternative(quote)
    if alternative == "years":
        return min(textual)  # alternatives with years: the easiest path decides
    if alternative:
        return None  # "3 years or equivalent training", "4 years or a PhD": see infer_level
    return max(textual)  # "2+ years overall, at least 1 year in X": all must hold


def _unstructured_alternative(row) -> bool:
    return (not any(p.min_years is not None for p in row.qualification_any_of or [])
            and bool(minimum_years(row.source_quote))
            and _years_alternative(row.source_quote) in {"equivalent", "degree"})


def infer_level(title: str, parsed) -> dict:
    title_level = careergraph_level(title)
    if title_level:
        return {"version": LEVEL_VERSION, "level": title_level, "recommendation_eligible": True,
                "reason": "title", "required_min_years": None, "evidence_ids": [], "unresolved_ids": []}
    years, evidence, uncertain = [], [], []
    paths, path_ids = [], []  # rows that each state one degree + years path
    rows = parsed.requirements
    for row in rows:
        if row.priority == "preferred":
            continue
        value = requirement_years(row)
        if value is not None and value > MAX_PLAUSIBLE_YEARS:
            uncertain.append(row.id)
            continue
        if (_unstructured_alternative(row)
                or row.status != "resolved" and (value is not None or row.kind in _YEAR_KINDS)):
            uncertain.append(row.id)
        if value is None:
            continue
        if _is_degree_path(row.source_quote):
            paths.append(value)
            path_ids.append(row.id)
            continue
        years.append(value)
        evidence.append(row.id)
    if paths:
        # A JD often lists qualification paths on separate lines ("Bachelor's and 1-3 years" /
        # "Diploma and 3-5 years"); they are alternatives, so the easiest path counts once.
        years.append(min(paths))
        evidence.append(path_ids[paths.index(min(paths))])
    minimum = max(years) if years else None  # separate requirements are AND
    excluded = minimum is not None and minimum > MAX_ENTRY_YEARS
    return {"version": LEVEL_VERSION,
            "level": "new_grad" if minimum is not None and not excluded and not uncertain else None,
            "recommendation_eligible": not excluded,
            "reason": ("required_experience_over_2" if excluded else "experience_uncertain" if uncertain
                       else "required_experience" if minimum is not None else "experience_unspecified"),
            "required_min_years": minimum, "evidence_ids": evidence, "unresolved_ids": uncertain}
