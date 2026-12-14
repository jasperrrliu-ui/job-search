"""Frozen standalone parsing settings and JDRequirements output contract."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import sys

from .contract import sha256

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "schemas"), str(ROOT / "src/jd-parser"), str(ROOT / "shared")]
from models import JDRequirements  # noqa: E402
import v6_pipeline  # noqa: E402

# v6: v5 line classifier (G/S/I) -> middle band judged by the LLM -> parser v6.3.
PARSERS = ("v6",)
ALIASES = ROOT / "data" / "aliases.json"
NO_CLASSIFIER = "no-classifier"
from llm_client import parse_json  # noqa: E402, F401 - load existing .env convention before freezing settings

# Bump PIPELINE_VERSION (or the versions in v6_pipeline.versions()) whenever a change alters
# parse output. Code edits that do not change output must not invalidate every cached parse,
# so source files are deliberately not hashed (prompts and the alias table are).
PIPELINE_VERSION = "prepared-jd-parsing-v4"


@dataclass(frozen=True)
class ParseConfig:
    model: str
    classifier_url: str = ""
    backup_url: str | None = None
    job_timeout: float = 300
    concurrency: int = 2
    classifier_timeout: float = 30
    llm_timeout: float = 60
    max_attempts: int = 3
    # A failed job has no usable result; a carried-forward job reuses a validated
    # parse of the identical JD, so it is tolerated more. Calibrate on real runs.
    max_failure_rate: float = 0.05
    max_carry_rate: float = 0.2
    parser: str = "v6"

    @property
    def uses_classifier(self) -> bool:
        return True

    @property
    def output_format(self) -> str:
        return "jd_requirements"

    def validate(self):
        if self.parser not in PARSERS:
            raise ValueError(f"parser must be one of {PARSERS}")
        if not self.model or (self.uses_classifier and not self.classifier_url):
            raise ValueError("Parser model and classifier URL are required")
        for value in [self.max_failure_rate, self.max_carry_rate]:
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Quality rates must be in [0, 1]")
        for value in [self.job_timeout, self.classifier_timeout, self.llm_timeout]:
            if not math.isfinite(value) or value <= 0:
                raise ValueError("Timeouts must be positive and finite")
        if type(self.concurrency) is not int or not 1 <= self.concurrency <= 16:
            raise ValueError("Concurrency must be between 1 and 16")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 5:
            raise ValueError("max_attempts must be between 1 and 5")

    def identity(self) -> dict:
        """Only settings affecting parse semantics belong in the result cache key."""
        llm = {"model": self.model, "base_url": os.getenv("OPENAI_BASE_URL", ""),
               "max_tokens": int(os.getenv("LLM_MAX_TOKENS", "8192")),
               "json_mode": os.getenv("LLM_JSON_MODE", "0")}
        return {"pipeline_version": PIPELINE_VERSION, "parser": self.parser, **v6_pipeline.versions(),
                "llm": llm}


def validate_result(job: dict, value):
    """Validate JDRequirements against the queue job; return the parsed model."""
    return _validate_jd_requirements(job, value)


def _validate_jd_requirements(job: dict, value) -> JDRequirements:
    result = JDRequirements.model_validate(value)
    if (result.job_id, result.snapshot_id) != (job["job_id"], job["snapshot_id"]):
        raise ValueError("Parsed output identity does not match the queue job")
    if result.check_quotes(job["description_text"]):
        raise ValueError("Parsed output contains quotes absent from the original JD")
    if len({row.id for row in result.requirements}) != len(result.requirements):
        raise ValueError("Parsed output has duplicate requirement IDs")
    for row in result.requirements:
        if any(skill.raw not in row.source_quote for skill in row.skills_any_of or []):
            raise ValueError("Parsed output has ungrounded skill names")
        if any(path.min_years is not None and (not math.isfinite(path.min_years) or path.min_years < 0)
               for path in row.qualification_any_of or []):
            raise ValueError("Parsed output has invalid experience years")
    return result


def cache_key(job: dict, identity: dict, model: str) -> str:
    key = sha256(json.dumps([job["job_id"], job["content_hash"], identity, model], sort_keys=True))
    return f"derived/jd_parses/v2/{sha256(job['job_id'])[:16]}/{key}.json"


def config_dict(config: ParseConfig) -> dict:
    return asdict(config)
