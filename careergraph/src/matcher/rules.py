"""Deterministic matching: skills (alias table), degree + years, enrollment.

Everything here is code, so the same input always gives the same result and every result
can be explained by pointing at a resume record.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

# ---------------------------------------------------------------- shared result type


@dataclass
class Result:
    requirement_id: str
    priority: str
    method: str            # alias | rule | llm
    status: str            # supported/partial/insufficient/uncertain  or  met/not_met/unknown
    evidence_ids: list[str] = field(default_factory=list)
    evidence_type: str = "none"   # bullet | listed_only | record | none
    reason: str = ""
    soft: bool = False     # soft skills do not block a recommendation (decided with the team)

    def as_dict(self) -> dict:
        return {"requirement_id": self.requirement_id, "priority": self.priority, "method": self.method,
                "status": self.status, "evidence_ids": self.evidence_ids,
                "evidence_type": self.evidence_type, "reason": self.reason}


# ---------------------------------------------------------------- skills

# Words that mean the job wants more than "has used it" (decision 1A: cap at partial).
PROFICIENCY = re.compile(
    r"\b(expert|expertise|proficien\w*|advanced|strong|deep|extensive|master(y|ed)|fluen\w*|solid|in-depth)\b", re.I)
YEARS_OF = re.compile(r"\b(\d+)\s*\+?\s*(?:years?|yrs?)\b", re.I)

# Aliases too short or too common to search for in free text ("R", "Go", "Excel at ...").
NO_TEXT_SEARCH = {"r", "go", "ml", "dl", "tf", "js", "py", "ray", "lambda", "hive", "requests", "stan",
                  "mice", "excel", "survival", "statistics", "scikit", "torch", "transformers", "mongo"}


def contains(haystack: str, needle: str) -> bool:
    pattern = r"(?<![\w+#])" + re.escape(needle.strip()) + r"(?![\w+#])"
    return re.search(pattern, haystack, re.I) is not None


# Matching-side only (the shared alias table is frozen with the parser): a code host in the Skills
# section stands for the version-control skill.
LISTED_ALSO = {"github": "git", "gitlab": "git", "bitbucket": "git"}

# A line the parser filed as eligibility that only informs (benefits, pay, PTO): nothing to confirm.
INFO_ONLY = re.compile(r"\bbenefits?\b|\bPTO\b|paid time off|salary range|pay range|compensation range|"
                       r"base salary|\b401\(k\)|equal opportunity employer", re.I)
INFO_REASON = "Information about the job, not a condition on who can apply; nothing to check."


class SkillIndex:
    """Which canonical skills each resume bullet shows, re-normalized with the CURRENT alias table."""

    def __init__(self, resume: dict, normalizer):
        self.norm = normalizer
        self.names_of = {}          # canonical -> all spellings in the alias table
        for key, canonical in normalizer._lookup.items():
            self.names_of.setdefault(canonical, set()).add(key)
        self.bullet_skills: dict[str, set[str]] = {}
        self.bullet_text: dict[str, str] = {}
        for ev in resume["evidence"]:
            found = {normalizer.canonical(s["raw"]) for s in ev["skills"]}
            self.bullet_skills[ev["id"]] = found
            self.bullet_text[ev["id"]] = ev["source_text"]
        self.listed = {normalizer.canonical(s["raw"]) for s in resume["skills_listed"]}
        self.listed |= {LISTED_ALSO[c] for c in self.listed if c in LISTED_ALSO}

    def bullets_with(self, canonical: str) -> list[str]:
        """Bullets that name the skill: extracted by the LLM, or written in the text (backup)."""
        spellings = [n for n in self.names_of.get(canonical, {canonical}) if n not in NO_TEXT_SEARCH and len(n) > 2]
        hits = []
        for ev_id, skills in self.bullet_skills.items():
            if canonical in skills or any(contains(self.bullet_text[ev_id], n) for n in spellings):
                hits.append(ev_id)
        return hits


def match_skill(req: dict, idx: SkillIndex, experience_years_for, depth_evidence=None) -> Result:
    """Skill requirement with skills_any_of: any one alternative is enough.

    Depth words ("proficiency", "strong", ...) need more than a mention: a work bullet (job or
    internship) with numbers (scale or result), or 2+ years of full-time work with the skill
    (decision 1B; replaces 1A "always partial"). depth_evidence(bullets) -> (ids, why)."""
    quote = req["source_quote"]
    wants_depth = bool(PROFICIENCY.search(quote))
    years_needed = YEARS_OF.search(quote)
    best: Result | None = None
    rank = {"supported": 3, "partial": 2, "insufficient": 1}

    for skill in req["skills_any_of"]:
        canonical = idx.norm.canonical(skill["raw"])
        bullets = idx.bullets_with(canonical)
        name = skill["raw"]
        if bullets:
            r = Result(req["id"], req["priority"], "alias", "supported", bullets[:3], "bullet",
                       f"{name} is used in {', '.join(bullets[:3])}.")
            if years_needed and int(years_needed.group(1)) <= ENTRY_YEARS:
                need = int(years_needed.group(1))
                r.reason = (f"{name} is used in {', '.join(bullets[:3])}; {need} year{'s' if need > 1 else ''} is an "
                            f"entry-level ask, so internship and project use counts.")
            elif years_needed:
                need = int(years_needed.group(1))
                have = experience_years_for(bullets)
                if have is None or have < need:
                    shown = "unknown" if have is None else f"{have:.1f}"
                    r.status, r.reason = "partial", (f"{name} is used in {', '.join(bullets[:3])}, but the job asks for "
                                                     f"{need}+ years; full-time years with it: {shown}.")
            elif wants_depth:
                word = PROFICIENCY.search(quote).group(0)
                ids, why = depth_evidence(bullets) if depth_evidence else ([], None)
                if ids:
                    r.evidence_ids = ids[:3]
                    r.reason = f"{name} is used in {', '.join(ids[:3])} {why}, which shows the depth the job asks for ('{word}')."
                else:
                    r.status = "partial"
                    r.reason = (f"{name} is used in {', '.join(bullets[:3])}, but the job asks for '{word}' and no work "
                                f"bullet with it shows scale or results, nor 2+ years of full-time use.")
        elif canonical in idx.listed:
            # The Skills section is a keyword list, not proof of use (docs/MATCHING_POLICY.md): a gap.
            r = Result(req["id"], req["priority"], "alias", "insufficient", [], "listed_only",
                       f"{name} appears only in the skills section; no bullet shows it being used.")
        else:
            r = Result(req["id"], req["priority"], "alias", "insufficient", [], "none",
                       f"{name} does not appear in the resume.")
        better = best is None or rank[r.status] > rank[best.status] or (
            r.status == best.status == "insufficient" and r.evidence_type == "listed_only")
        if better:
            best = r
    if len(req["skills_any_of"]) > 1 and best.status != "supported":
        names = " or ".join(s["raw"] for s in req["skills_any_of"])
        best.reason = f"Needs {names}. " + best.reason
    return best


# ---------------------------------------------------------------- dates and years

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
SEASON = {"spring": (1, 5), "summer": (6, 8), "fall": (9, 12), "autumn": (9, 12), "winter": (12, 2)}
PRESENT = {"present", "current", "now", "ongoing"}


def parse_date(text: str | None, as_of: date, end: bool = False):
    """Return (year, month or None) or None. month None = year only. 'Present' -> as_of."""
    if not text:
        return None
    t = text.strip().lower()
    if t in PRESENT:
        return (as_of.year, as_of.month)
    m = re.match(r"([a-z]+)\.?\s+(\d{4})$", t)
    if m:
        word, year = m.group(1)[:3], int(m.group(2))
        if word in MONTHS:
            return (year, MONTHS[word])
        for s, (a, b) in SEASON.items():
            if m.group(1).startswith(s[:3]):
                return (year, b if end else a)
    m = re.match(r"(\d{4})[./-](\d{1,2})$", t) or None
    if m:
        return (int(m.group(1)), int(m.group(2)))
    m = re.match(r"(\d{1,2})/(\d{4})$", t)
    if m:
        return (int(m.group(2)), int(m.group(1)))
    m = re.match(r"(\d{4})$", t)
    if m:
        return (int(m.group(1)), None)
    return None


def duration_years(exp: dict, as_of: date):
    """Stated duration if written, else computed from dates. None if it cannot be computed."""
    if exp.get("stated_duration_years") is not None:
        return float(exp["stated_duration_years"])
    s, e = parse_date(exp.get("start_date"), as_of), parse_date(exp.get("end_date"), as_of, end=True)
    if not s or not e:
        return None
    s_month = s[1] or 1
    e_month = e[1] or 1          # year-only end: count to January (conservative)
    months = (e[0] - s[0]) * 12 + (e_month - s_month) + (1 if e[1] else 0)
    return max(months, 0) / 12


# Up to 2 years is an entry-level ask: new grads apply with internships, research and projects
# (team decision, Dec 2026). Above that only full-time years count (decision 2A); the daily pipeline
# already leaves out postings that ask for more than 2 years.
ENTRY_YEARS = 2
COUNTS = {"full_time", "contract"}                      # decision 2A
NEVER_COUNTS = {"internship", "research", "part_time"}
NON_JOB_TITLE = re.compile(r"\b(intern|internship|assistant|student|fellow|volunteer|TA)\b", re.I)


def classify_experience(exp: dict) -> str:
    """'counts', 'excluded', or 'maybe' (type not written and title looks like a regular job)."""
    if exp.get("employment_type") in COUNTS:
        return "counts"
    if exp.get("employment_type") in NEVER_COUNTS:
        return "excluded"
    if NON_JOB_TITLE.search(exp.get("title") or exp.get("source_text", "")):
        return "excluded"
    return "maybe"


def early_experience(resume: dict) -> list[str]:
    """Ids that show work below full-time level: internships, research and other non-full-time roles,
    then the first bullet of each project."""
    ids = [e["id"] for e in resume["experience"] if classify_experience(e) != "counts"]
    seen = set()
    for ev in resume["evidence"]:
        if ev.get("section") == "project" and ev["parent_id"] not in seen:
            seen.add(ev["parent_id"])
            ids.append(ev["id"])
    return ids


def work_years(resume: dict, as_of: date, only_ids: set[str] | None = None):
    """(confirmed years, possible extra years, ids used, any unknown durations)."""
    confirmed, maybe, used, unknown = 0.0, 0.0, [], False
    for exp in resume["experience"]:
        if only_ids is not None and exp["id"] not in only_ids:
            continue
        kind = classify_experience(exp)
        if kind == "excluded":
            continue
        years = duration_years(exp, as_of)
        if years is None:
            unknown = True
            continue
        used.append(exp["id"])
        if kind == "counts":
            confirmed += years
        else:
            maybe += years
    return confirmed, maybe, used, unknown


# ---------------------------------------------------------------- degree + years (eligibility)

DEGREE_RANK = {"other": 0, "any": 0, "bachelor": 1, "master": 2, "phd": 3}


def education_status(ed: dict, as_of: date) -> str:
    """'completed', 'in_progress', or 'unknown' (year-only end date in the current year)."""
    end = parse_date(ed.get("end_date"), as_of, end=True)
    if end is None:
        return "unknown"
    if (ed.get("end_date") or "").strip().lower() in PRESENT:
        return "in_progress"
    year, month = end
    if month is None:
        return "in_progress" if year > as_of.year else ("completed" if year < as_of.year else "unknown")
    return "in_progress" if (year, month) > (as_of.year, as_of.month) else "completed"


# "3 years of data science experience" / "in Data Analyst roles": which job titles count.
ROLE_HINTS = [
    (r"data scien\w*|quantitative model\w*|machine learning", r"scien|machine learning|\bML\b|quant|statistic|research|model",
     "data science / quantitative"),
    (r"data analyst|business analyst|business intelligence|analytics", r"analyst|analytics|business intelligence|\bBI\b",
     "analyst / BI"),
    (r"data engineer\w*", r"engineer", "data engineering"),
]
DEGREE_NAME = {"bachelor": "bachelor's", "master": "master's", "phd": "PhD", "any": "any", "other": "other"}


def relevant_roles(quote: str):
    """(regex for job titles that count, human label) or (None, '') if the requirement names no kind of role."""
    hits = [(titles, label) for words, titles, label in ROLE_HINTS if re.search(words, quote, re.I)]
    if not hits:
        return None, ""
    return re.compile("|".join(t for t, _ in hits), re.I), " or ".join(lbl for _, lbl in hits) + " "


def match_degree_years(req: dict, resume: dict, as_of: date) -> Result:
    """Eligibility like "MS + 2 years or BS + 3 years". The reason explains the path closest to being met."""
    eds = resume["education"]
    status_of = {e["id"]: education_status(e, as_of) for e in eds}
    done = [DEGREE_RANK.get(e["degree"], 0) for e in eds if status_of[e["id"]] == "completed"]
    maybe_done = [DEGREE_RANK.get(e["degree"], 0) for e in eds if status_of[e["id"]] == "unknown"]
    best_degree, best_possible = max(done, default=0), max(done + maybe_done, default=0)
    confirmed, maybe, used, unknown = work_years(resume, as_of)
    exp_by_id = {e["id"]: e for e in resume["experience"]}
    maybe_ids = [i for i in used if classify_experience(exp_by_id[i]) == "maybe"]
    # Years count in full only if the role is the kind the job names (a Data Engineer's years are
    # not clearly "data science experience"). Other roles can only make the result "unknown".
    roles, kind = relevant_roles(req["source_quote"])
    if roles:
        rel_ids = {e["id"] for e in resume["experience"] if roles.search(e.get("title") or e["source_text"])}
        rel_confirmed = work_years(resume, as_of, only_ids=rel_ids)[0]
        other = [i for i in used if i not in rel_ids and classify_experience(exp_by_id[i]) == "counts"]
    else:
        rel_confirmed, other = confirmed, []

    def title(i):
        return f'{i} "{exp_by_id[i].get("title") or "role"}"'

    early = early_experience(resume)
    found = []          # (status, closeness, sentence); closeness: smaller = closer to being met
    for path in req["qualification_any_of"]:
        need_rank, need_years = DEGREE_RANK[path["degree"]], path["min_years"] or 0
        deg = DEGREE_NAME[path["degree"]]
        a_degree = "a degree" if path["degree"] in ("any", "other") else f"a {deg} degree"
        entry = 0 < need_years <= ENTRY_YEARS
        need = a_degree + (f" plus {need_years:g} years of {kind}experience" + (
            "" if entry else " (full-time; internships do not count)") if need_years else "")
        if best_possible < need_rank:
            found.append(("not_met", 100 + need_rank, f"Needs {need}; you have no completed {deg} degree."))
        elif best_degree < need_rank:
            ok_years = confirmed + maybe >= need_years or unknown
            found.append(("unknown" if ok_years else "not_met", 50,
                          f"Needs {need}; your {deg} degree ends this year, so it may not be finished yet"
                          + ("." if ok_years else f", and you have {confirmed + maybe:.1f} years of full-time work.")))
        elif rel_confirmed >= need_years:
            found.append(("met", 0, f"Meets: {a_degree}" + (f" and {rel_confirmed:.1f} years of full-time {kind}experience."
                                                             if need_years else ".")))
        elif entry and early:
            found.append(("met", 1, f"Meets: {a_degree}; {need_years:g} year{'s' if need_years > 1 else ''} is an "
                                    f"entry-level ask, and your internships, research and projects count "
                                    f"({', '.join(early[:3])})."))
        elif confirmed + maybe >= need_years or unknown:
            why = []
            if other and confirmed >= need_years:
                why.append(f"you have {confirmed:.1f} full-time years, but {', '.join(title(i) for i in other)} may not "
                           f"count as {kind}experience")
            if maybe_ids:
                why.append(f"{rel_confirmed:.1f} years are confirmed; {', '.join(title(i) for i in maybe_ids)} has no job "
                           f"type stated, and if it was full-time you have {confirmed + maybe:.1f}")
            if unknown:
                why.append("some roles have no dates")
            found.append(("unknown", 10, f"Needs {need}: " + "; ".join(why) + "."))
        else:
            found.append(("not_met", 20 + need_years - (confirmed + maybe),
                          f"Needs {need}; you have {confirmed + maybe:.1f} years of full-time work."))
    order = {"met": 0, "unknown": 1, "not_met": 2}
    status, closeness, reason = min(found, key=lambda f: (order[f[0]], f[1]))
    ev = ([e["id"] for e in eds] + used + (early[:3] if closeness == 1 else [])) if status != "not_met" else []
    if status == "met" and ENROLLED.search(req["source_quote"]) and not NEGATED.search(req["source_quote"]):
        # "Enrolled in a Bachelor's or Master's program": the degree level is met; whether the user will
        # still be enrolled is theirs to judge (show conditions, do not rule on them).
        status, reason = "unknown", f'{reason.rstrip(".")}. Please confirm the enrollment condition: "{clip(req["source_quote"])}"'
    return Result(req["id"], req["priority"], "rule", status, list(dict.fromkeys(ev)), "record" if ev else "none", reason)


# ---------------------------------------------------------------- unresolved eligibility

DEGREE_WORDS = [
    ("phd", r"\b(ph\.?\s?d|doctora\w*|(post-?)?graduate (degree|program|students?)|post-?graduate)\b"),
    ("master", r"\b((?<!scrum )masters?\b(?!\s+(the|a|an|our|your|new|it|this|data)\b)|mba|"   # not "master the"
               r"(post-?)?graduate (degree|program|students?)|post-?graduate|"
               r"m\.?s\.?c?\b(?!\s*(office|excel|word|teams|access|sql|project|powerpoint|outlook|dynamics|azure)\b))"),
    ("bachelor", r"\b(bachelors?|b\.?s\.?c?|b\.?a\.?|undergrad\w*)\b"),
]
ENROLLED = re.compile(r"\b(currently pursuing|pursuing|currently enrolled|enrolled in|enrollment in|"
                      r"working towards?|current student|currently a student|rising (junior|senior)|"
                      r"(penultimate|pre-?final|final|last)(\s*/\s*\w+)?[- ]year\b|"
                      r"(undergraduate|graduate|master['’]?s|ph\.?d|doctoral|current) students?)\b", re.I)
SCHOOL = re.compile(r"\b(degree|program|university|college|school|studies|students?)\b", re.I)
NEGATED = re.compile(r"\b(not eligible|ineligible|not be considered|excluded|not required|not necessary|not open|"
                     r"no \w+( degree)? required|not a requirement)\b", re.I)
# A way in besides the stated degree: never rule the user out on such a line.
ALTERNATIVE = re.compile(r"\bor\s+(an?\s+)?((\d+\+?|one|two|three)\s+years?\s+of\s+|equivalent\s+years?\s+of\s+)?"
                         r"((equivalent|equal|comparable|relevant|related|practical|professional|work|industry|research|"
                         r"hands-on)\s+){0,3}(experience|work|grounding|background)\b|"
                         r"\b(equivalent|equal|comparable|self-taught)\b", re.I)
# "3.0 GPA or equivalent" is about the grade, not another way in. Removed before looking for one.
GPA_EQUIVALENT = re.compile(r"\b(gpa|grade point average|grades?)\b([^.;]|\.\d)*?\bequivalent\b"   # "3.0" is not a sentence end
                            r"(?!\s+(\w+\s+)?(experience|work|background|education|training|qualifications?|degree))", re.I)
# A preference adds nothing required: it never rules anyone out and never keeps a line open.
PREFERRED = re.compile(r"\b(prefer\w*|desired|desirable|a plus|ideal\w*|nice to have|bonus)\b", re.I)
# "completed" opens another way in ("completed or pursuing a degree"), except for prerequisites
# such as "have completed at least 2 years of studies" or "completed 60 credits".
OTHER_PATH = re.compile(r"\b(recent(ly)?|alumni|graduated|graduates|new grad\w*|professionals?|"
                        r"(or|and)\s+(an?\s+)?(recent\s+|new\s+|fresh\s+)?graduate\b(?!\s+(degree|program|school|students?|studies|level))|"
                        r"completed(?!,?\s+(at least|a minimum|\d+|(one|two|three|four|five|six)\s+(full\s+)?"
                        r"(years?|semesters?|quarters?|terms?)|(the|their|your|his|her)\s+first|first|credits?|courses?|"
                        r"coursework|years?|semesters?|an internship|internships?)\b)|"
                        r"possess\w*|holders? of|or (hold|have)|or currently|"
                        r"or working|or pursuing|associate\S*|post-?secondary|high school|diploma)\b", re.I)
# "enrolled in a minimum of a BS/BA", "a bachelor's or higher": a higher level also counts.
OR_HIGHER = re.compile(r"\b(or higher|or above|(minimum of|at least) (an? )?(bs|ba|b\.s|b\.a|bachelor|master|ms|undergrad))\b",
                       re.I)
# "graduate degree program" names a degree level, not a graduation date.
NOT_A_DATE = r"\b(?!\s+(?:degree|program|school|students?|studies|level))"
# Conditions a resume cannot answer: the user has to confirm them.
UNCHECKABLE = re.compile(r"\b(graduat\w*" + NOT_A_DATE + r"|class of|located|location|relocat\w*|authoriz\w*|sponsor\w*|"
                         r"citizen\w*|visa|available|availability|university in|related (fields?|majors?|disciplines?|areas?)|"
                         r"in (statistics|computer|mathematics|economics))\b", re.I)
GRAD_CLAUSE = re.compile(r"\b(graduat\w*" + NOT_A_DATE + r"|class of)[^.;]*", re.I)
# "December 2027", "spring/summer 2028", "May or June 2027", "2027"
WINDOW_DATE = re.compile(r"\b((?:[a-z]+\s*(?:/|\bor\b)\s*)*[a-z]+)?[\s,]*(20\d\d)\b", re.I)
# "Winter 2027" can mean January or December 2027: too vague to rule anyone out.
VAGUE_WINDOW = re.compile(r"\b(not|ineligible|earlier|beyond|potentially|possibly|ideally|preferabl\w*|typically|"
                          r"winter)\b|20\d\d\s*[-–/]\s*\d\d\b", re.I)
# "0-3 years", "2+ years", "two years": any years-of-experience condition. Lower bound 0 means none is needed.
YEARS = re.compile(r"\b(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)\s*\+?\s*"
                   r"(?:(?:-|–|to)\s*\d+\s*\+?\s*)?years?\b", re.I)
# Anything besides degree level and field: code does not check it, so the line stays open for the user.
OTHER_CONDITION = re.compile(r"\b(with|within|while|gpa|grades?|academic|coursework|months?|experience|expert\w*|"
                             r"(penultimate|pre-?final|final|last)(\s*/\s*\w+)?[- ]year|"   # year of study: not checked
                             r"proficien\w*|knowledge|skills?|full[- ]time|strong|top|(?<!a )plus|"
                             r"spike|track|from|only|accredited|foreign|first year|standing|sophomore|"
                             r"junior|new grad\w*|understanding)\b", re.I)
STUDENTISH = re.compile(r"\b(students?|pursu\w*|current(ly)?|enrol\w*)\b", re.I)
# Fields of study a JD may list. If the candidate's field contains one that the JD lists, the
# field condition is met; "or related field" alone cannot be checked by code.
FIELDS = ["statistics", "mathematics", "math", "economics", "computer science", "data science", "applied science",
          "engineering", "physics", "operations research", "information science", "computational"]
FIELD_TERMS = re.compile(r"^(related (fields?|majors?|disciplines?|areas?)|in (statistics|computer|mathematics|economics))$")
# "Bachelor's degree in Biology", "MS in Statistics": a field is named, so it must match the resume.
# "a quantitative field", "technical or quantitative discipline": no field named, any listed field fits.
GENERIC_FIELD = re.compile(r"\b(quantitative|technical|stem|analytical)\s+(\w+\s+){0,2}?"
                           r"(fields?|disciplines?|degrees?|majors?|backgrounds?|areas?|subjects?)\b(?!\s+in\b)", re.I)
FIELD_CLAUSE = re.compile(r"\b(degree|bachelor\S*|master\S*|ph\.?d\S*|[bm]\.?[as]\.?)\s+(degree\s+)?in\s+|"
                          + GENERIC_FIELD.pattern, re.I)


def field_listed(quote: str, field: str | None) -> bool:
    if not field:
        return False
    q, f = quote.lower(), field.lower()
    named = [w for w in FIELDS if w in f]
    if any(w in q for w in named):
        return True
    # "a related quantitative field" fits any listed field; economics only when the posting names it.
    # Not when the generic words sit in a preference ("; quantitative background a plus"), or when
    # "related" points back at a non-quantitative list ("Biology, Chemistry, or a related STEM field").
    q = re.sub(r"[;(,][^;()]*" + PREFERRED.pattern + r"[^;()]*\)?", " ", q)
    generic = GENERIC_FIELD.search(q)
    if generic is None or (re.search(r"\brelated\s+$", q[:generic.start()]) and not any(w in q for w in FIELDS)):
        return False
    return any(w != "economics" for w in named)


def clip(text: str, n: int = 240) -> str:
    text = " ".join(text.split()).rstrip(". ")
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def degree_levels(quote: str) -> list[str]:
    return [lvl for lvl, pat in DEGREE_WORDS if re.search(pat, quote, re.I)]


def degree_name(ed: dict) -> str:
    """'M.S. Data Science' from 'M.S. Data Science, Example University, 2024 - 2026'; built from the
    degree and field when that first piece does not name the field."""
    head = (ed.get("source_text") or "").split(",")[0].strip()
    field = ed.get("field") or ""
    if head and (not field or field.lower() in head.lower()):
        return head
    return f"{DEGREE_NAME.get(ed['degree'], '')} degree in {field}".strip() if field else head or "degree"


def _before(a, b):
    """Is date a strictly before date b? None when they share a year and either has no month."""
    if a[0] != b[0]:
        return a[0] < b[0]
    return None if a[1] is None or b[1] is None else a[1] < b[1]


def _span(words: str | None, year: str, as_of: date):
    """('spring/summer', '2028') -> earliest start and latest end of the named terms, e.g. ((2028, 1), (2028, 8))."""
    terms = [w for w in re.split(r"\s*(?:/|\bor\b)\s*", words or "") if w[:3].lower() in MONTHS or w.lower() in SEASON]
    starts = [parse_date(f"{w} {year}", as_of) for w in terms] or [(int(year), None)]
    ends = [parse_date(f"{w} {year}", as_of, end=True) for w in terms] or [(int(year), None)]
    return min(starts, key=lambda d: (d[0], d[1] or 0)), max(ends, key=lambda d: (d[0], d[1] or 13))


def graduation_check(quote: str, eds: list[dict], as_of: date) -> tuple[str, str]:
    """Compare a graduation window in the line ('graduating in December 2027 or spring/summer 2028')
    with the degrees' end dates. Returns ('none', '') when the line names no date, ('in', '') when a
    degree ends inside the window, ('out', reason) when every degree surely ends outside it, and
    ('unclear', '') when it cannot tell: negations, vague or extra dates, 'Present', a season or a
    bare year that straddles a bound. Unclear is never a reason to rule anyone out."""
    m = GRAD_CLAUSE.search(re.sub(r"\b(jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.", r"\1", quote, flags=re.I))
    found = WINDOW_DATE.findall(m.group(0)) if m else []
    if not found:
        return "none", ""
    clause = " ".join(m.group(0).split())
    if VAGUE_WINDOW.search(clause) or len(found) > 2 or not eds:
        return "unclear", ""
    lo, hi = _span(*found[0], as_of)[0], _span(*found[-1], as_of)[1]
    if re.search(r"\b(by|before|no later than|prior to)\b", clause, re.I):
        lo = None
    elif re.search(r"\b(after|or later|since|onwards?)\b", clause, re.I):
        hi = None
    if lo and hi and _before(hi, lo):
        return "unclear", ""
    states = []
    for e in eds:
        raw = (e.get("end_date") or "").strip()
        first, last = parse_date(raw, as_of), parse_date(raw, as_of, end=True)
        if raw.lower() in PRESENT or not first or "winter" in raw.lower():
            return "unclear", ""
        if (lo and _before(last, lo) is True) or (hi and _before(hi, first) is True):
            states.append("out")
        elif (lo and _before(first, lo) is not False) or (hi and _before(hi, last) is not False):
            states.append("unclear")
        else:
            states.append("in")
    if "in" in states or "unclear" in states:
        return ("in" if "in" in states else "unclear"), ""
    e = eds[0]
    return "out", f'The posting requires "{clip(clause, 100)}", but your {degree_name(e)} ends {e.get("end_date")}.'


NUMBER_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                "nine": 9, "ten": 10}


def match_degree_text(req: dict, resume: dict, as_of: date, extra: list[str]) -> Result:
    """A degree or years line the parser left unresolved ("Bachelor's in Statistics or CS", "0-3 years").
    Decided only when the line is about degree level and field alone; anything else is quoted for the user.
    ponytail: positive years stay 'unknown' (full-time year counting lives in match_degree_years)."""
    quote = req["source_quote"]
    base = dict(requirement_id=req["id"], priority=req["priority"], method="rule")
    open_ = Result(**base, status="unknown", reason=f'"{clip(quote)}"')
    if INFO_ONLY.search(quote) and not re.search(r"sponsor|authoriz|eligib", quote, re.I):
        return Result(**base, status="met", reason=INFO_REASON)
    levels = degree_levels(quote)
    wants_degree = bool(levels) or re.search(r"\bdegree\b(?!\s+of\b)", quote, re.I) is not None
    years = [m.group(1).lower() for m in YEARS.finditer(ALTERNATIVE.sub(" ", quote))]   # "or 1+ year" is a way in
    if not wants_degree:
        records = [e["id"] for e in resume["education"] + resume["experience"]][:3]
        if years and all(y in ("0", "zero") for y in years) and not extra and records:
            return Result(**base, status="met", evidence_ids=records, evidence_type="record",
                          reason="No minimum years of experience.")
        early = early_experience(resume)
        if years and max(NUMBER_WORDS.get(y, int(y) if y.isdigit() else 99) for y in years) <= ENTRY_YEARS \
                and not extra and early:
            most = max(NUMBER_WORDS.get(y, int(y) if y.isdigit() else 99) for y in years)
            return Result(**base, status="met", evidence_ids=early[:3], evidence_type="record",
                          reason=f"{most} year{'s' if most > 1 else ''} is an entry-level ask: your internships, "
                                 f"research and projects count.")
        return open_
    if any(y not in ("0", "zero") for y in years) or OTHER_CONDITION.search(ALTERNATIVE.sub(" ", quote)) \
            or STUDENTISH.search(quote):
        return open_
    need = min(DEGREE_RANK[x] for x in levels) if levels else DEGREE_RANK["bachelor"]
    possible = [e for e in resume["education"] if DEGREE_RANK.get(e["degree"], 0) >= need]
    held = [e for e in possible if education_status(e, as_of) == "completed"]
    soft = PREFERRED.search(quote) or PREFERRED.search(req.get("section") or "")   # a wish list never rules anyone out
    if levels and not possible and not (ALTERNATIVE.search(GPA_EQUIVALENT.sub(" ", quote)) or OTHER_PATH.search(quote) or soft):
        names = " or ".join(DEGREE_NAME[x] for x in levels)
        return Result(**base, status="not_met", reason=f"Requires a {names} degree, and your resume lists none at that level.")
    state, _ = graduation_check(quote, held or possible, as_of)
    if state in ("out", "unclear"):                     # a date on a degree line: let the user judge it
        return open_
    fields_named = FIELD_CLAUSE.search(quote) is not None or any(w in quote.lower() for w in FIELDS)
    fit = [e for e in held if not fields_named or field_listed(quote, e.get("field"))]
    other = [x for x in extra if not (fields_named and FIELD_TERMS.match(x))
             and not (x == "graduated" or (state == "in" and x.startswith("graduat")))]
    if fit and not other:
        return Result(**base, status="met", evidence_ids=[fit[0]["id"]], evidence_type="record",
                      reason=f"Meets: {degree_name(fit[0])}.")
    return open_


def match_unresolved_eligibility(req: dict, resume: dict, as_of: date) -> Result:
    quote = req["source_quote"]
    base = dict(requirement_id=req["id"], priority=req["priority"], method="rule")
    open_ = Result(**base, status="unknown", reason=f'"{clip(quote)}"')
    if INFO_ONLY.search(quote) and not re.search(r"sponsor|authoriz|eligib", quote, re.I):
        return Result(**base, status="met", reason=INFO_REASON)
    extra = sorted({m.group(0).lower() for m in UNCHECKABLE.finditer(quote)})
    levels = degree_levels(quote)
    if NEGATED.search(quote):                           # "students who graduate before June are not eligible"
        return open_
    if not ENROLLED.search(quote) or not (levels or SCHOOL.search(quote)):
        return match_degree_text(req, resume, as_of, extra)

    current = [(e, education_status(e, as_of)) for e in resume["education"]]
    in_progress = [e for e, st in current if st == "in_progress"]
    unclear = [e for e, st in current if st == "unknown"]
    floor = min(DEGREE_RANK[x] for x in levels) if levels and OR_HIGHER.search(quote) else None

    def level_ok(e):
        return not levels or e["degree"] in levels or (floor is not None and DEGREE_RANK.get(e["degree"], 0) >= floor)
    in_progress_ok = [e for e in in_progress if level_ok(e)]
    unclear_ok = [e for e in unclear if level_ok(e)]
    need = " or ".join(DEGREE_NAME[x] for x in levels) if levels else "degree"
    escape = (ALTERNATIVE.search(GPA_EQUIVALENT.sub(" ", quote)) or OTHER_PATH.search(quote)    # "or equivalent experience"
              or PREFERRED.search(quote) or PREFERRED.search(req.get("section") or ""))

    state, why = graduation_check(quote, in_progress_ok or unclear_ok, as_of)
    if state == "out" and not escape:
        # Graduation timing is shown, not ruled on (team decision, Dec 2026): the user decides.
        return Result(**base, status="unknown", reason=f"Check the graduation window: {why}")
    if state == "in":
        extra = [x for x in extra if not x.startswith(("graduat", "class of"))]   # graduation window is met
    if in_progress_ok:
        ids = [e["id"] for e in in_progress_ok]
        names = ", ".join(degree_name(e) for e in in_progress_ok)
        fields_named = FIELD_CLAUSE.search(quote) is not None or any(w in quote.lower() for w in FIELDS)
        field_ok = any(field_listed(quote, e.get("field")) for e in in_progress_ok)
        if field_ok:
            extra = [x for x in extra if not FIELD_TERMS.match(x)]          # field condition is met
        if extra or (fields_named and not field_ok) or OTHER_CONDITION.search(ALTERNATIVE.sub(" ", quote)):
            return Result(**base, status="unknown", evidence_ids=ids, evidence_type="record",
                          reason=f'You are enrolled ({names}), but confirm "{clip(quote)}"')
        return Result(**base, status="met", evidence_ids=ids, evidence_type="record",
                      reason=f"You are enrolled ({names}).")
    if unclear_ok:
        ids = [e["id"] for e in unclear_ok]
        e = unclear_ok[0]
        end = parse_date(e.get("end_date"), as_of, end=True)
        reason = (f"Your {degree_name(e)} ends {e.get('end_date')}, so you may no longer be enrolled when the job starts."
                  if end and end[0] == as_of.year else
                  f'Your resume gives no readable end date for your {degree_name(e)}; confirm "{clip(quote)}"')
        return Result(**base, status="unknown", evidence_ids=ids, evidence_type="record", reason=reason)
    if escape or any(e["degree"] == "other" for e in in_progress):
        return open_                                    # another way in, or a degree code cannot rank
    if in_progress:
        e = in_progress[0]
        return Result(**base, status="not_met",
                      reason=f"Requires a current {need} program, but you are enrolled in a {DEGREE_NAME[e['degree']]} program.")
    return Result(**base, status="unknown",
                  reason=f'Your resume shows no current {need} program (as of {as_of.isoformat()}); please confirm '
                         f'"{clip(quote)}"')
