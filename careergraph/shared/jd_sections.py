"""Which parsed requirements come from a duties section ("What you'll do", "Responsibilities").

Parser v6 files a duty line as "preferred" (src/jd-parser/parser_v6.py). A duty says what the job
does, not what a candidate must bring, so it is neither a "nice to have" nor a gap to build. It is
still the best description of the work when a posting lists no requirements at all.

The heading rule is the parser's own (cg_v5._heading, the "responsibility" pattern and the same
text clean-up), copied here because the app and matcher images do not ship the parser.
shared/tests/test_jd_sections.py checks the copy against the parser on every heading in the repo.
"""

from __future__ import annotations

import re
import unicodedata

_RESPONSIBILITY = re.compile(
    r"^(?:responsibilities|key responsibilities|core responsibilities|your mission|the role|about the (?:role|team/role)|"
    r"what you.ll do|what you will do|what will your day look like|some projects you could work on|"
    r"what to expect from the role|in this role,? you will|key responsibilities of the role include|duties|key actions?)\b"
    r"|^you will$")


def _clean(heading: str) -> str:
    clean = "".join(ch for ch in heading.strip().lower() if not unicodedata.category(ch).startswith(("S", "M")))
    return re.sub(r"[^\w\s-]+$", "", clean).strip().rstrip(":：. ").strip()


def is_duties_heading(heading: str | None) -> bool:
    if not heading:
        return False
    s = _clean(heading)
    if len(s.split()) > 16 or (":" in s and s.split(":", 1)[1].strip()):
        return False
    return _RESPONSIBILITY.search(s) is not None


def is_duty(req: dict) -> bool:
    """A preferred line filed under a duties heading."""
    return req.get("priority") == "preferred" and is_duties_heading(req.get("section"))


def duty_ids(jd: dict) -> set[str]:
    return {q["id"] for q in jd.get("requirements", []) if is_duty(q)}


def has_required(jd: dict) -> bool:
    return any(q.get("priority") == "required" for q in jd.get("requirements", []))
