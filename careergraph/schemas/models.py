"""CareerGraph MS2 data contracts.

Four hand-off formats between pipeline stages:

    job.json              data-snapshot  -> jd-parser, rag-index, api
    jd_requirements.json  jd-parser      -> rag-index, matcher
    resume_profile.json   resume extractor -> matcher
    match_result.json     matcher        -> api / frontend

Every stage validates its output with these models before writing it.
Run `python validate.py` to check the example files.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    # Reject unknown fields so a typo in a field name fails loudly.
    model_config = ConfigDict(extra="forbid")


# ---------- shared ----------

class Skill(Strict):
    raw: str = Field(description="Skill name exactly as written in the source text")


RoleFamily = Literal["DA", "DS", "MLE", "DE"]
Level = Literal["intern", "campus", "new_grad"]


# ---------- 1. job record (data-snapshot output) ----------

class JobSource(Strict):
    ats: Literal[
        "greenhouse", "greenhouse_html", "lever", "ashby", "workday",
        "oracle_hcm", "icims_jibe", "smartrecruiters", "phenom_html", "html",
    ]
    source_job_id: str
    source_listing_id: Optional[str] = None
    url: str


class Job(Strict):
    job_id: str
    snapshot_id: str = Field(pattern=r"^snap_\d{4}-\d{2}-\d{2}(?:_[A-Za-z0-9_-]+)?$")
    source: JobSource
    company: str
    title: str
    location: Optional[str]
    role_family: RoleFamily
    level: Level
    first_seen_at: Optional[str] = Field(description="null when the tracker has no first-observed time")
    posted_at: Optional[str]
    description_text: str
    content_hash: str


# ---------- 2. JD requirements (jd-parser output) ----------

class QualificationPath(Strict):
    degree: Literal["bachelor", "master", "phd", "any"]
    min_years: Optional[float] = Field(description="null when the path has no year requirement")


class Requirement(Strict):
    id: str = Field(pattern=r"^R\d+$")
    priority: Literal["required", "preferred", "eligibility"]
    kind: Literal["skill", "capability", "qualification"]
    section: Optional[str]
    source_quote: str = Field(description="Exact text copied from the JD")
    skills_any_of: Optional[list[Skill]] = Field(description="Any one skill satisfies the requirement")
    qualification_any_of: Optional[list[QualificationPath]] = Field(
        description="Any one path satisfies it; degree AND years inside a path"
    )
    parsed_by: Literal["rule", "llm"]
    status: Literal["resolved", "unresolved"]

    @model_validator(mode="after")
    def fields_match_kind(self) -> "Requirement":
        if self.status == "unresolved":
            return self
        if self.kind == "skill" and not self.skills_any_of:
            raise ValueError(f"{self.id}: kind=skill needs skills_any_of")
        if self.kind == "qualification" and not self.qualification_any_of:
            raise ValueError(f"{self.id}: kind=qualification needs qualification_any_of")
        return self


class JDRequirements(Strict):
    job_id: str
    snapshot_id: str
    parser_version: str
    requirements: list[Requirement]
    role: Optional[str] = Field(
        default=None, description="Role the posting is scored as (shared/role_concepts.py ROLES); set by the app")

    def check_quotes(self, description_text: str) -> list[str]:
        """Return ids whose source_quote is not found in the JD text."""
        return [r.id for r in self.requirements if r.source_quote not in description_text]


# ---------- 3. resume profile (resume extractor output) ----------

class Education(Strict):
    id: str = Field(pattern=r"^ED\d+$")
    degree: Literal["bachelor", "master", "phd", "other"]
    field: Optional[str]
    source_text: str
    start_date: Optional[str]
    end_date: Optional[str]


class Experience(Strict):
    id: str = Field(pattern=r"^E\d+$")
    title: Optional[str]
    organization: Optional[str]
    employment_type: Optional[Literal["full_time", "part_time", "internship", "contract", "research"]]
    start_date: Optional[str]
    end_date: Optional[str]
    stated_duration_years: Optional[float] = Field(description="Only when the resume states it; never inferred")
    source_text: str


class Evidence(Strict):
    id: str = Field(pattern=r"^(E|P)\d+\.\d+$", description="E1.1 = experience 1 bullet 1; P1.1 = project 1 bullet 1")
    section: Literal["experience", "project"]
    parent_id: str
    source_ref: str = Field(description="Human-readable pointer, e.g. 'Project 1, bullet 1'")
    source_text: str = Field(description="Bullet copied verbatim")
    skills: list[Skill] = Field(description="Only skills explicitly named in this bullet")


class Preferences(Strict):
    role_families: list[RoleFamily] = Field(min_length=1)
    levels: list[Level] = Field(min_length=1)

    @model_validator(mode="after")
    def no_duplicate_selections(self) -> "Preferences":
        if len(set(self.role_families)) != len(self.role_families):
            raise ValueError("role_families must not contain duplicates")
        if len(set(self.levels)) != len(self.levels):
            raise ValueError("levels must not contain duplicates")
        return self


class ResumeProfile(Strict):
    resume_id: str
    extractor_version: str
    education: list[Education]
    experience: list[Experience]
    evidence: list[Evidence]
    skills_listed: list[Skill] = Field(description="Skills section; counts as listed-only, not demonstrated")

    def all_ids(self) -> set[str]:
        return {e.id for e in self.education} | {e.id for e in self.experience} | {e.id for e in self.evidence}


# ---------- 4. match result (matcher output) ----------

class RequirementResult(Strict):
    requirement_id: str
    priority: Literal["required", "preferred", "eligibility"]
    method: Literal["alias", "rule", "llm"]
    status: Literal["supported", "partial", "insufficient", "uncertain", "met", "not_met", "unknown"]
    evidence_ids: list[str]
    evidence_type: Literal["bullet", "listed_only", "record", "none"]
    reason: str

    @model_validator(mode="after")
    def status_matches_priority(self) -> "RequirementResult":
        gate = {"met", "not_met", "unknown"}
        if (self.priority == "eligibility") != (self.status in gate):
            raise ValueError(
                f"{self.requirement_id}: eligibility uses met/not_met/unknown; "
                "other priorities use supported/partial/insufficient/uncertain"
            )
        return self


class Summary(Strict):
    eligibility: Literal["met", "not_met", "unknown"]
    required_supported: int
    required_assessed: int
    preferred_supported: int
    preferred_assessed: int
    unresolved_requirements: list[str]


class Note(Strict):
    type: Literal["reframe", "build", "review"]
    text: str
    cites: list[str]


class Recommendation(Strict):
    action: Literal["apply", "reframe", "build", "needs_review"]
    match_score: float | None = Field(
        default=None, description="Weighted share of the posting the resume shows, 0..1 (docs/MATCHING_POLICY.md)")
    notes: list[Note]


class MatchResult(Strict):
    resume_id: str
    job_id: str
    snapshot_id: str
    matcher_version: str
    results: list[RequirementResult]
    summary: Summary
    recommendation: Recommendation

    def check_citations(self, jd: JDRequirements, resume: ResumeProfile) -> list[str]:
        """Return problems: unknown requirement ids or evidence ids the LLM may have invented."""
        problems = []
        req_ids = {r.id for r in jd.requirements}
        ev_ids = resume.all_ids()
        for r in self.results:
            if r.requirement_id not in req_ids:
                problems.append(f"unknown requirement {r.requirement_id}")
            problems += [f"{r.requirement_id}: unknown evidence {e}" for e in r.evidence_ids if e not in ev_ids]
        missing = req_ids - {r.requirement_id for r in self.results}
        problems += [f"no result for {m}" for m in sorted(missing)]
        return problems


# ---------- 5. recommendation report (recommender output, one per resume) ----------

class JobAdvice(Strict):
    job_id: str
    rank: int
    action: Literal["apply", "reframe", "build", "needs_review"]
    eligibility: Literal["met", "not_met", "unknown"]
    required_coverage: float | None = Field(
        description="(supported + 0.5 * partial) / assessable required requirements; null if none were extracted")
    match_score: float | None = Field(
        default=None, description="Weighted share of the posting the resume shows, 0..1 (docs/MATCHING_POLICY.md)")
    notes: list[Note] = Field(description="Most important first, at most max_notes")
    more_notes: int = Field(description="How many lower-priority notes were left out")


class GapJob(Strict):
    job_id: str
    requirement_id: str
    priority: Literal["required", "preferred"]
    if_closed: Literal["apply", "reframe", "build", "needs_review"] | None = Field(
        default=None, description="The job's action if the resume fully showed this gap, by the matcher's rule; "
                                  "only present for a capability line, when it differs from the action now")


class ResumeFix(Strict):
    """A skill no bullet names, but a bullet shows the same work under another name: use the word."""
    skill: str = Field(description="Alias-table skill name(s), spelled as the resume or the posting does; 'a or b' for an OR group")
    jobs: list[GapJob]


class BuildGap(Strict):
    """Something no resume line shows: learn it or get experience with it."""
    name: str = Field(description="Alias-table skill name, spelled as the posting does, or a short label of the JD requirement")
    kind: Literal["skill", "capability"] = Field(
        description="skill: a named tool/language (alias table); capability: a kind of work judged by the LLM")
    jobs: list[GapJob]


class ResumeLine(Strict):
    id: str = Field(description="Evidence id of the bullet, e.g. E1.1")
    text: str = Field(description="Bullet copied verbatim from the resume profile")


class Citation(Strict):
    """A requirement the matcher marked as supported, and the resume bullets it cited as the evidence."""
    job_id: str
    requirement_id: str
    priority: Literal["required", "preferred"]
    quote: str = Field(description="The requirement's source_quote")
    evidence_ids: list[str] = Field(description="Ids of resume_lines, at least one")


class RecommendationReport(Strict):
    resume_id: str
    recommender_version: str
    jobs: list[JobAdvice] = Field(description="Ranked: best action first")
    jobs_within_reach: list[str] = Field(
        description="job_ids the two lists below are based on: not ruled out, match score >= 0.5")
    show_on_resume: list[ResumeFix] = Field(description="Work shown under another name: use the posting's word")
    to_build: list[BuildGap] = Field(description="Missing skills and capabilities, most required first")
    resume_lines: list[ResumeLine] = Field(default_factory=list, description="Every resume bullet, in resume order")
    citations: list[Citation] = Field(
        default_factory=list, description="Supported requirements and the bullets cited for them; soft skills left out")
