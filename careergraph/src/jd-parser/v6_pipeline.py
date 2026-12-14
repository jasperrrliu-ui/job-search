"""Glue between the tested v5/v6.3 code and the job pipeline. No parsing logic lives here.

``cg_v5.py``, ``fix_lines.py``, ``select_v5.py`` and ``parser_v6.py`` are copied unchanged from
the Colab notebooks that produced the benchmark (36 held-out JDs: P 0.822, R 0.978, F1 0.893).
This module only:

  * checks the classifier service's answer (the lines must be exactly ``cg_v5.prepare``'s),
  * runs selection then parsing with the two LLM settings the benchmark used
    (middle band: default reasoning effort; parser: ``low``),
  * maps each ``source_quote`` back to the original JD text. ``cg_v5.prepare`` joins a
    "Key:" line with its one-line value and adds a missing space after a full stop, so a few
    prepared lines are not verbatim substrings; the schema requires verbatim quotes. Such a
    quote becomes the exact original span the line came from (its ``src`` lines).
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

import cg_v5 as cg
import parser_v6
import select_v5

GUIDE = (Path(__file__).with_name("prompts") / "guide_v5.txt").read_text(encoding="utf-8")
SELECT_EFFORT, PARSER_EFFORT = None, "low"      # None: the model's default (medium)
LINE_FIELDS = ("n", "text", "section_heading", "sub_heading", "is_heading", "had_bullet",
               "ends_with_colon", "has_digit", "n_words", "src")


def versions() -> dict:
    """Everything that changes parse output; part of the parse cache key."""
    def sha(text):
        return hashlib.sha256(text.encode()).hexdigest()

    return {"select_version": select_v5.SELECT_VERSION, "parser_version": parser_v6.PARSER_VERSION,
            "thresholds": [select_v5.HIGH, select_v5.LOW], "chunk": select_v5.CHUNK,
            "guide_sha256": sha(GUIDE), "parser_prompt_sha256": sha(parser_v6.PROMPT),
            "vocab_sha256": sha(Path(parser_v6.VOCAB_PATH).read_text(encoding="utf-8")),
            "effort": {"select": SELECT_EFFORT or "default", "parser": PARSER_EFFORT}}


def validate_scored(description: str, predictions: dict) -> None:
    """The service must return exactly cg_v5.prepare's lines, each with G, S, I in [0, 1]."""
    lines = predictions.get("lines") if isinstance(predictions, dict) else None
    if not isinstance(lines, list):
        raise ValueError("Classifier answer has no line list")
    expected = cg.prepare(description)
    if not all(isinstance(r, dict) for r in lines) or [r.get("text") for r in lines] != [r["text"] for r in expected]:
        raise ValueError("Classifier lines differ from cg_v5.prepare(description)")
    for got, want in zip(lines, expected):
        if any(got.get(k) != want[k] for k in LINE_FIELDS):
            raise ValueError(f"Classifier line {want['n']} differs from cg_v5.prepare")
        for k in select_v5.KINDS:
            v = got.get(k)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or not 0 <= v <= 1:
                raise ValueError(f"Classifier line {want['n']} has an invalid {k} score")


def original_span(description: str, line: dict) -> str:
    """The exact original text a prepared line came from (its first to last source line)."""
    raw = description.splitlines(keepends=True)
    first, last = min(line["src"]), max(line["src"])
    span = "".join(raw[first - 1:last]).strip()
    stripped = cg._BULLET.sub("", span, count=1).strip()
    return stripped if stripped in description else span


def ground_quotes(description: str, lines: list[dict], jdreq) -> int:
    """Replace prepared-line quotes that are not verbatim with their original span. Returns how many."""
    by_text = {}
    for r in lines:
        by_text.setdefault(r["text"], r)
    fixed = 0
    for req in jdreq.requirements:
        if req.source_quote in description:
            continue
        line = by_text.get(req.source_quote)
        if line is None:
            raise ValueError("Requirement quote does not come from a prepared line")
        req.source_quote = original_span(description, line)
        fixed += 1
    return fixed


def run(job: dict, predictions: dict, ask_select, ask_parser) -> dict:
    """job: job_id, snapshot_id, title, company, description_text. predictions: the service answer.
    ask_select / ask_parser: messages -> dict (JSON object from the reply)."""
    import numpy as np

    lines = [{k: r[k] for k in LINE_FIELDS} for r in predictions["lines"]]
    scores = np.array([[r[k] for k in select_v5.KINDS] for r in predictions["lines"]], dtype=float)
    picked, trace = select_v5.select(lines, scores, ask_select, GUIDE, job.get("title"), job.get("company"))
    out = parser_v6.parse(job, lines, picked, ask_parser)
    quotes_mapped = ground_quotes(job["description_text"], lines, out["jdreq"])
    bands = {b: sum(t["band"] == b for t in trace) for b in ("keep", "mid", "drop")}
    return {"jdreq": out["jdreq"], "job_facts": out["job_facts"], "selection": trace,
            "new_names": out["new_names"], "parser_calls": out["calls"], "bands": bands,
            "quotes_mapped": quotes_mapped}
