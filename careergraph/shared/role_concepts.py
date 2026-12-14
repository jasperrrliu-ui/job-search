"""What each kind of job is really about: capability concepts and their weight per role.

A concept is one capability, whatever a posting calls it ("A/B testing", "experiment design" and
"causal inference" are one concept). Concepts are matched on the requirement text, so they do not
depend on how the parser spelled its skill tags.

Core and minor concepts per role come from counting 558 postings (the Dec 11 release plus the MS2
snapshot) and were checked against public role guides; see docs/MATCHING_POLICY.md, section
"Role concepts". Data Scientist postings are split into product and modeling by their content.
"""

from __future__ import annotations

import re

# Kept short on purpose: enough spellings to catch the trend, not every tool name.
CONCEPTS: dict[str, str] = {
    "statistics": r"statistic|probabilit|hypothesis|regression|bayes|inferen(?:ce|tial)",
    "experimentation": r"\ba/?b[- ]test|experiment|causal|uplift",
    "product analytics": r"stakeholder|business (?:problem|question|impact|need)|product (?:sense|analytics)|\bkpis?\b|\bmetrics?\b",
    "eda": r"exploratory|\beda\b|data analysis",
    "machine learning": r"machine learning|\bml\b|predictive model|classification|supervised|scikit|xgboost",
    "deep learning": r"deep learning|neural net|pytorch|tensorflow|\bjax\b|keras|transformer",
    "llm": r"\bllms?\b|large language|generative ai|\bgenai\b|\brag\b|prompt|fine-?tun|agentic",
    "cv nlp": r"computer vision|\bnlp\b|natural language|\bimage|\bspeech",
    "ml deployment": r"\bdeploy|mlops|model serving|in production|\bdrift|retrain|model monitor",
    "software engineering": r"software engineer|c\+\+|\bjava\b|object[- ]oriented|data structures|system design",
    "algorithms": r"\balgorithm|optimi[sz]",
    "python": r"\bpython\b",
    "sql": r"\bsql\b|postgres|mysql|relational database|\bqueries\b|querying",
    "pipelines": r"pipeline|\betl\b|\belt\b|ingestion|orchestrat|airflow|\bdbt\b",
    "warehouse": r"data model|warehouse|data lake|lakehouse|snowflake|bigquery|redshift|databricks",
    "cloud": r"\baws\b|azure|\bgcp\b|google cloud|cloud (?:platform|service|environment)",
    "big data": r"\bspark\b|hadoop|kafka|distributed|large[- ]scale|big data",
    "devops": r"\bgit\b|github|version control|ci/cd|docker|kubernetes|devops",
    "bi": r"tableau|power ?bi|looker|dashboard|\bbi\b|visuali[sz]",
    "excel": r"\bexcel\b|spreadsheet|google sheets|\bvba\b",
}
_COMPILED = {k: re.compile(p, re.I) for k, p in CONCEPTS.items()}
_DEGREE = re.compile(r"\b(?:degree|bachelor|master'?s|ph\.?d|b\.s\.|m\.s\.)\b", re.I)

# role -> (core, minor). Unlisted concepts weigh as standard.
ROLES: dict[str, tuple[set[str], set[str]]] = {
    "DS-product": ({"statistics", "experimentation", "product analytics", "sql", "eda"},
                   {"deep learning", "cv nlp", "ml deployment", "software engineering"}),
    "DS-model": ({"machine learning", "statistics", "pipelines", "ml deployment", "eda"},
                 {"excel", "bi"}),
    "DS": ({"statistics", "machine learning", "sql"}, {"excel"}),
    "DA": ({"sql", "bi", "excel", "warehouse"}, {"deep learning", "ml deployment", "cv nlp"}),
    "DE": ({"pipelines", "warehouse", "sql", "cloud", "big data", "devops"}, {"bi", "statistics", "experimentation"}),
    "MLE": ({"machine learning", "deep learning", "ml deployment", "software engineering", "algorithms", "llm",
             "cv nlp"}, {"excel", "bi", "sql"}),
}

DEPTH = re.compile(r"\b(?:strong|deep(?! learning)|expert|extensive|advanced|proficien\w*|mastery|\d\+? years? (?:of )?professional)\b",
                   re.I)
SHALLOW = re.compile(r"\b(?:familiar\w*|exposure|basic|working knowledge|awareness|some experience)\b", re.I)
CORE, STANDARD, MINOR = 2.0, 1.0, 0.5

_PRODUCT = {"statistics", "experimentation", "product analytics"}
_MODEL = {"machine learning", "deep learning", "ml deployment", "pipelines", "llm", "cv nlp"}
_TITLE_PRODUCT = re.compile(r"product|analytic|experiment|growth|marketing|measurement|insight|pricing|gtm|business|decision",
                            re.I)
_TITLE_MODEL = re.compile(r"machine learning|\bml\b|\bai\b|applied|algorithm|model|research|engineer|deep|vision|nlp", re.I)


def concepts_of(text: str) -> set[str]:
    """Concepts a requirement names. Degree lines are about education, not capability."""
    if _DEGREE.search(text):
        return set()
    return {k for k, p in _COMPILED.items() if p.search(text)}


def role_of(role_family: str | None, title: str, requirements: list[dict]) -> str | None:
    """DS postings split into product / modeling / general by their content and title."""
    if role_family != "DS":
        return role_family if role_family in ROLES else None
    seen: set[str] = set()
    for q in requirements:
        if q.get("priority") in ("required", "preferred"):
            seen |= concepts_of(q["source_quote"])
    product = len(seen & _PRODUCT) + (1.5 if _TITLE_PRODUCT.search(title or "") else 0)
    model = len(seen & _MODEL) + (1.5 if _TITLE_MODEL.search(title or "") else 0)
    return "DS-product" if product > model else "DS-model" if model > product else "DS"


def importance(quote: str, role: str | None) -> float:
    """CORE, STANDARD or MINOR for one required line of a posting of this role (None: no role known)."""
    if DEPTH.search(quote):
        return CORE
    if role not in ROLES:
        return STANDARD
    core, minor = ROLES[role]
    found = concepts_of(quote)
    if found & core:
        return CORE
    if SHALLOW.search(quote) or (found and found <= minor):
        return MINOR
    return STANDARD
