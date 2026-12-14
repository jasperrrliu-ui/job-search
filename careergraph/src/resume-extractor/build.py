"""Step 3: check the LLM layout and build resume_profile.json from the ORIGINAL lines.

Three kinds of problems:
  - errors   : the layout is unusable (unknown line id, line used twice, content lines left out).
               We ask the LLM again with the list of errors.
  - dropped  : a value the LLM claimed but the line does not contain. We drop it and log it.
  - warnings : something to look at (for example, a line the LLM was unsure about).

Dates, stated durations and employment types are ALSO read from the header text by code when the
LLM leaves them empty. These are deterministic patterns, so the value is grounded in the text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from preprocess import Line

# Employment type -> pattern that must appear in the header. Order = priority when several match
# ("Research Assistant (part-time)" -> part_time).
EMPLOYMENT_PATTERNS = {
    "internship": r"\bintern(ship)?s?\b",
    "part_time": r"\bpart[- ]?time\b",
    "full_time": r"\bfull[- ]?time\b",
    "contract": r"\bcontract(or|ed)?\b",
    "research": r"\bresearch\b",
}
DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*\+?\s*(years?|yrs?|months?|mos?)\b", re.I)

_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
_SEASON = r"(?:Spring|Summer|Fall|Autumn|Winter)"
_DATE = rf"(?:(?:{_MONTH}|{_SEASON})\s+\d{{4}}|\d{{4}}[./]\d{{1,2}}|\d{{1,2}}/\d{{4}}|(?:19|20)\d{{2}})"
_END = rf"(?:{_DATE}|[Pp]resent|[Cc]urrent|[Nn]ow)"
DATE_RANGE = re.compile(rf"({_DATE})\s*(?:-{{1,2}}|–|—|to)\s*({_END})", re.I)
DATE_SINGLE = re.compile(_DATE, re.I)

# Short lines that only name a section. They carry no content, so the LLM may leave them out.
KNOWN_HEADINGS = {
    "education", "experience", "work experience", "professional experience", "work history",
    "employment", "projects", "selected projects", "personal projects", "skills", "technical skills",
    "summary", "profile", "objective", "publications", "research", "research experience",
    "research & teaching", "teaching", "industry", "leadership", "activities", "certifications",
    "awards", "honors", "coursework", "relevant coursework", "volunteer", "interests",
}


class LayoutError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class Report:
    dropped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# "B.S. in Physics; Additional Major in Statistics": the second major is a field too.
# Read one line at a time, and cut before a minor, honors, a date or a trailing "with ..." clause.
EXTRA_MAJOR = re.compile(r"\b(?:additional|second|double|dual|joint)[\s-]+major(?:s|ing)?\b\s*(?:in\b|:)\s*([^\d;|(),.:–—]+)", re.I)
MONTH = r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
MAJOR_END = re.compile(r"\s{2,}|\s+-\s|\s+(?:(?:and|with)\s+(?:an?\s+)?)?(?:minor|with|expected|anticipated|magna|summa|cum|"
                       r"honou?rs|gpa|" + MONTH + r"|spring|summer|fall|autumn|winter)\b", re.I)


def extra_majors(texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        t = re.sub(r"(?<=\w)\u200b(?=\w)", " ", t).replace("\u200b", "").replace("\u00a0", " ")   # zero-width / no-break spaces
        for m in EXTRA_MAJOR.findall(t):
            name = MAJOR_END.split(m, 1)[0].strip(" -'&/")
            if name:
                out.append(name)
    return out


def contains(haystack: str, needle: str) -> bool:
    """Case-insensitive whole-word containment (so 'R' does not match inside 'Rust')."""
    pattern = r"(?<![\w+#])" + re.escape(needle.strip()) + r"(?![\w+#])"
    return re.search(pattern, haystack, re.I) is not None


def is_heading(line: Line) -> bool:
    text = line.text.strip().rstrip(":")
    if line.is_bullet or len(text.split()) > 4:
        return False
    letters = [c for c in text if c.isalpha()]
    return text.lower() in KNOWN_HEADINGS or (bool(letters) and all(c.isupper() for c in letters))


def ids_of(item: dict, multi: str = "lines", single: str = "line") -> list[str]:
    """A bullet / education entry may cover several lines ('lines') or one ('line')."""
    if item.get(multi):
        return list(item[multi])
    return [item[single]] if item.get(single) else []


def find_dates(text: str) -> tuple[str | None, str | None]:
    m = DATE_RANGE.search(text)
    if m:
        return m.group(1), m.group(2)
    m = DATE_SINGLE.search(text)
    return (m.group(0), None) if m else (None, None)


def find_duration_years(text: str) -> list[float]:
    out = []
    for num, unit in DURATION.findall(text):
        value = float(num) / 12 if unit.lower().startswith("mo") else float(num)
        out.append(round(value, 2))
    return out


def find_employment_type(text: str) -> str | None:
    for etype, pattern in EMPLOYMENT_PATTERNS.items():
        if re.search(pattern, text, re.I):
            return etype
    return None


def used_line_ids(layout: dict) -> list[str]:
    used: list[str] = []
    for e in layout.get("education", []):
        used += ids_of(e)
    for group in ("experience", "projects"):
        for entry in layout.get(group, []):
            used += entry.get("header_lines", [])
            for b in entry.get("bullets", []):
                used += ids_of(b)
    used += layout.get("skills_section", {}).get("lines", [])
    used += [i["line"] for i in layout.get("ignored_lines", []) if i.get("line")]
    return used


def check_layout(layout: dict, lines_list: list[Line], strict: bool) -> list[str]:
    """Raise LayoutError for unusable layouts. Returns lines left out (when not strict)."""
    lines = {ln.id: ln for ln in lines_list}
    used = used_line_ids(layout)
    errors = [f"unknown line id {u}" for u in used if u not in lines]
    errors += [f"line {u} used more than once" for u in sorted({u for u in used if used.count(u) > 1})]
    missing = [ln for ln in lines_list if ln.id not in set(used) and not is_heading(ln)]
    missing_msgs = [f"line {ln.id} was left out: {ln.text!r}" for ln in missing]
    if strict:
        errors += missing_msgs
    if errors:
        raise LayoutError(errors)
    return missing_msgs


def build_profile(layout: dict, lines_list: list[Line], resume_id: str,
                  extractor_version: str, strict: bool = False) -> tuple[dict, Report]:
    lines = {ln.id: ln for ln in lines_list}
    missing = check_layout(layout, lines_list, strict)
    rep = Report()
    rep.warnings += [m.replace("was left out", "not accounted for") for m in missing]

    def text_of(ids: list[str]) -> str:
        return " ".join(lines[i].text for i in ids)

    def verified(value, source: str, what: str):
        if value in (None, ""):
            return None
        if contains(source, str(value)):
            return value
        rep.dropped.append(f"{what} '{value}' not found in: {source!r}")
        return None

    def skills_from(names: list[str], source: str, where: str) -> list[dict]:
        out, seen = [], set()
        for name in names:
            if not contains(source, name):
                rep.dropped.append(f"skill '{name}' not in {where}: {source!r}")
                continue
            if name not in seen:
                seen.add(name)
                out.append({"raw": name})
        return out

    def dates(entry: dict, source: str, what: str) -> tuple[str | None, str | None]:
        start = verified(entry.get("start_date"), source, f"{what} start_date")
        end = verified(entry.get("end_date"), source, f"{what} end_date")
        if not start:
            start, found_end = find_dates(source)
            end = end or found_end
        return start, end

    # Education
    education = []
    for k, e in enumerate(layout.get("education", []), 1):
        src = text_of(ids_of(e))
        start, end = dates(e, src, f"ED{k}")
        fld = verified(e.get("field"), src, f"ED{k} field")
        extra = extra_majors([lines[i].text for i in ids_of(e)])
        fld = "; ".join([x for x in [fld] + [x for x in extra if x and x.lower() not in (fld or "").lower()] if x]) or None
        education.append({
            "id": f"ED{k}",
            "degree": e.get("degree") if e.get("degree") in {"bachelor", "master", "phd", "other"} else "other",
            "field": fld,
            "source_text": src,
            "start_date": start,
            "end_date": end,
        })

    # Experience and projects -> records + numbered evidence bullets
    experience, evidence = [], []
    for prefix, group in (("E", "experience"), ("P", "projects")):
        for k, entry in enumerate(layout.get(group, []), 1):
            header = text_of(entry.get("header_lines", []))
            if prefix == "E":
                etype = entry.get("employment_type")
                if etype and not re.search(EMPLOYMENT_PATTERNS.get(etype, r"$^"), header, re.I):
                    rep.dropped.append(f"E{k} employment_type '{etype}' not stated in: {header!r}")
                    etype = None
                etype = etype or find_employment_type(header)

                stated = find_duration_years(header)
                years = entry.get("stated_duration_years")
                if years is not None and not any(abs(float(years) - s) < 0.01 for s in stated):
                    rep.dropped.append(f"E{k} stated_duration_years {years} not stated in: {header!r}")
                    years = None
                if years is None and len(stated) == 1:
                    years = stated[0]

                start, end = dates(entry, header, f"E{k}")
                experience.append({
                    "id": f"E{k}",
                    "title": verified(entry.get("title"), header, f"E{k} title"),
                    "organization": verified(entry.get("organization"), header, f"E{k} organization"),
                    "employment_type": etype,
                    "start_date": start,
                    "end_date": end,
                    "stated_duration_years": years,
                    "source_text": header,
                })
            label = "Experience" if prefix == "E" else "Project"
            for j, b in enumerate(entry.get("bullets", []), 1):
                src = text_of(ids_of(b))
                evidence.append({
                    "id": f"{prefix}{k}.{j}",
                    "section": "experience" if prefix == "E" else "project",
                    "parent_id": f"{prefix}{k}",
                    "source_ref": f"{label} {k}, bullet {j}",
                    "source_text": src,
                    "skills": skills_from(b.get("skills", []), src, f"{prefix}{k}.{j}"),
                })

    # Skills section (listed-only)
    sec = layout.get("skills_section", {})
    skills_listed = skills_from(sec.get("skills", []), text_of(sec.get("lines", [])), "skills section")

    for i in layout.get("ignored_lines", []):
        if i.get("reason") == "unsure" and i.get("line") in lines and not is_heading(lines[i["line"]]):
            rep.warnings.append(f"LLM unsure about {i['line']}: {lines[i['line']].text!r}")
    profile = {
        "resume_id": resume_id,
        "extractor_version": extractor_version,
        "education": education,
        "experience": experience,
        "evidence": evidence,
        "skills_listed": skills_listed,
    }
    return profile, rep
