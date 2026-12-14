"""CareerGraph v5 pipeline helpers: split + tidy lines, priority, skill de-duplication.
Splitting and heading rules are copied from src/jd-parser/clause_router.py (MS4) so lines match training data."""
import re, unicodedata
from fix_lines import tidy

_BULLET = re.compile(r"^\s*(?:[-*•▪●◦·]|\d+[.)])\s+")
_OPTIONAL = re.compile(r"\b(?:is|are|will be|would be)\s+a\s+plus\b|\b(?:nice to have|bonus points?|not required)\b|^bonus\s*:|^preferred\b|\bpreferred\.?$", re.I)

def _heading(line: str) -> str | None:
    """Recognize a heading, not an ordinary sentence containing the same word."""
    clean = "".join(ch for ch in line.strip().lower()
                    if not unicodedata.category(ch).startswith(("S", "M")))
    s = re.sub(r"[^\w\s-]+$", "", clean).strip().rstrip(":：. ").strip()
    if ":" in s:
        prefix, suffix = s.split(":", 1)
        if prefix.strip() in {"about the internship", "recruitment process", "your mission (if you accept it)"} and not re.search(r"[a-z0-9]", suffix):
            s = prefix.strip()
    if len(s.split()) > 16:
        return None
    # A colon followed by content makes this a clause, not an empty heading.
    # For example "Bonus: prior experience ..." is a preferred condition.
    if ":" in s and s.split(":", 1)[1].strip():
        return None
    if s == "internship experience and compensation":
        return "discard"
    if re.search(r"^(?:minimum|basic|required|essential|must[- ]have)\b.*(?:qualification|requirement|skill|experience)|^education and experience required$|^(?:requirements?|qualifications?|experiences?|key qualifications|job qualifications|skills & experience|ideal candidate)$|^you are in the right place if$|^what you (?:bring|need)$|^what you.ll need$|^what do you bring to the table$|^what we(?:(?:.re)|(?: are))? looking for$|^who we(?:.re)? looking for$|^who are we looking for$|^what are we looking for$|^we.d love to hear from you if you have$|^we.re excited about you because you have$|^you should have$|^you may be a fit if you have$|^the ideal candidate will have the following skills and experience$|^what you should show up ready to teach anyone on your first day$|^what we (?:require|value)$|^in addition you have$|^who you are$|^about you$|^all about you$|^you have$", s):
        return "required"
    if re.search(r"^(?:preferred|desired|bonus|nice[- ]to[- ]haves?|good to have|would be a plus|highly desired skills|you could be an especially great fit|you might thrive in this role if)\b|^bonus point$|^we prefer$|^qualifications/nice to have$", s):
        return "preferred"
    if re.search(r"^(?:responsibilities|key responsibilities|core responsibilities|your mission|the role|about the (?:role|team/role)|what you.ll do|what you will do|what will your day look like|some projects you could work on|what to expect from the role|in this role,? you will|key responsibilities of the role include|duties|key actions?)\b|^you will$", s):
        return "responsibility"
    if re.search(r"^(?:about (?:us|the company|back market)|who we are|why (?:join|should you join|work at)|what we (?:can )?offer|what you can expect of us|benefits|employee benefits|perks|pay transparency|compensation|salary|pay ranges?|salary ranges?|base salary pay range|application deadline|sponsorship|recruitment process|hiring process|interview process|equal opportunity|corporate security responsibility|a leader in personalized|a global network|backgrounds that often do well|what this role is not|technologies & tools we use|tools we use)\b", s):
        return "discard"
    if re.fullmatch(r"(?:about the internship|internship details|job details|employment details|job location|job schedule|logistics|location and workplace|location)", s):
        return "logistics"
    return None


def split_lines(description):
    """Same rules as MS4 classify.split_lines: one row per non-empty line with its last heading."""
    rows, head, kind = [], '', ''
    for number, raw in enumerate(description.splitlines(), 1):
        if not raw.strip():
            continue
        had_bullet = bool(_BULLET.match(raw.strip()))
        text = _BULLET.sub('', raw.strip()).strip()
        if not text:
            continue
        k = _heading(text)
        rows.append(dict(line_no=number, text=text, section_heading=head, section_kind=kind, is_heading=int(k is not None),
                         had_bullet=int(had_bullet), n_words=len(text.split()), ends_with_colon=int(text.rstrip().endswith((':', '：'))),
                         has_digit=int(bool(re.search(r'\d', text)))))
        if k is not None:
            head, kind = text, k
    return rows


def prepare(description):
    """split -> tidy; returns lines numbered from 1 with heading, sub_heading, src (original line numbers)."""
    rows = split_lines(description)
    out = tidy(rows)
    for n, r in enumerate(out, 1):
        r['src'] = [rows[i]['line_no'] for i in r['src']]
        r['n'] = n
    return out


def hd(r):
    h = r['section_heading'] or 'no heading'
    return h + (' > ' + r['sub_heading'] if r.get('sub_heading') else '')


def priority(r):
    """required / preferred / duty: nearest heading first (sub_heading, then section heading), then the line itself."""
    if _OPTIONAL.search(r['text']):
        return 'preferred'
    for h in (r.get('sub_heading'), r.get('section_heading')):
        if not h:
            continue
        k = _heading(h)
        if k == 'preferred':
            return 'preferred'
        if k == 'responsibility':
            return 'duty'
        if k == 'required':
            return 'required'
    return 'unspecified'   # no recognised heading: the pipeline treats it like required, but it is flagged


ALIASES = [
    (r'^a/?b test(?:s|ing)?$|^ab test(?:s|ing)?$|^online experiments?$', 'A/B testing'),
    (r'^(?:experiment(?:al)? design|design(?:ing)? experiments|experimentation|running experiments)$', 'experiment design'),
    (r'^ml$|^machine learning(?: models?| techniques| methods)?$', 'machine learning'),
    (r'^nlp$|^natural language processing$', 'NLP'),
    (r'^cv$|^computer vision$', 'computer vision'),
    (r'^stats?$|^statistic(?:s|al analysis|al methods)$', 'statistics'),
    (r'^genai$|^generative ai$|^gen ai$', 'generative AI'),
    (r'^llms?$|^large language models?$', 'LLMs'),
    (r'^gcp$|^google cloud(?: platform)?$', 'GCP'),
    (r'^aws$|^amazon web services$', 'AWS'),
    (r'^dashboards?$|^building dashboards$', 'dashboards'),
    (r'^etl(?: pipelines?)?$', 'ETL'),
]
RANK = {'required': 0, 'unspecified': 1, 'preferred': 2, 'duty': 3}


def skill_key(name):
    s = re.sub(r'\s+', ' ', name.strip().strip('.,;:()').lower())
    for pat, canon in ALIASES:
        if re.search(pat, s):
            return canon.lower(), canon
    return s, name.strip().strip('.,;:')


def dedupe(items):
    """items: dicts with kind, value, priority, line, text. Merge same kind + same normalised value."""
    out = {}
    for it in items:
        key, canon = (skill_key(it['value']) if it['kind'] == 'S' else (re.sub(r'\s+', ' ', it['value'].lower()).strip(), it['value']))
        k = (it['kind'], key)
        if k not in out:
            out[k] = dict(kind=it['kind'], value=canon, priority=it['priority'], sources=[])
        o = out[k]
        if RANK[it['priority']] < RANK[o['priority']]:
            o['priority'] = it['priority']
        o['sources'].append(dict(line=it['line'], text=it['text']))
    return list(out.values())


def norm(s):
    s = unicodedata.normalize('NFKC', str(s)).lower()
    s = re.sub('[\u2010-\u2015\u2212]', '-', s)
    s = s.replace('\u2019', "'").replace('\u2018', "'").replace('\u201c', '"').replace('\u201d', '"')
    return re.sub(r'\s+', ' ', s).strip()
