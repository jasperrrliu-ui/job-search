"""One shared vocabulary for degree and experience-year evidence.

Grounding (classified_parser), deterministic review and level inference all read
years and degrees through this module so the three can never disagree.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

TERMS_VERSION = "qualification-terms-v1"

# Each pattern recognises the ways a JD spells a degree the schema can store.
# "graduate degree" / "advanced degree" ground a master path (the lowest graduate
# degree); MBA, MEng and MTech are masters; BEng, BTech and B.E. are bachelors.
_B = r"(?:bachelor(?:'s|’s|s)?|undergraduate(?:\s+degree)?|undergrad|b\.?\s?(?:sc|s|a|eng|e|tech)\b\.?|bsc|beng|btech)"
_M = r"(?:master(?:'s|’s|s)?|graduate\s+degree|advanced\s+degree|m\.?\s?(?:sc|s|a|eng|tech)\b\.?|msc|meng|mtech|mba)"
_P = r"(?:ph\.?\s?d\.?|doctorate|doctoral)"
DEGREE_PATTERNS = {name: re.compile(rf"(?<![A-Za-z]){pattern}(?![A-Za-z])", re.I)
                   for name, pattern in {"bachelor": _B, "master": _M, "phd": _P}.items()}

_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
          "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15}
_NUM = r"(?:\d+(?:\.\d+)?|" + "|".join(_WORDS) + r")"
_DASH = r"\s*(?:[-‐‑‒–—]|to)\s*"
_UPPER = r"(?:up\s+to|less\s+than|fewer\s+than|no\s+more\s+than|not\s+more\s+than|under|at\s+most|maximum\s+of|max\.?)"
YEARS = re.compile(
    rf"(?P<upper>{_UPPER}\s+)?\(?(?P<low>{_NUM})\)?\s*\+?\s*(?:\(\s*\d+\s*\)\s*)?"
    rf"(?:{_DASH}(?P<high>{_NUM})\s*\+?\s*)?(?:plus\s+)?(?:years?|yrs?)\b", re.I)


@dataclass(frozen=True)
class YearMention:
    value: float          # lower bound of the mention (the range start)
    upper_bound: bool     # "up to / less than N years": a maximum, never a minimum
    text: str


def _number(token: str) -> float:
    token = token.lower()
    return float(_WORDS[token]) if token in _WORDS else float(token)


def year_mentions(text: str) -> list[YearMention]:
    out = []
    for match in YEARS.finditer(text):
        before = text[max(0, match.start() - 1):match.start()]
        if before and (before.isalnum() or before == "."):
            continue  # part of a longer token such as "v2 years" or "1.5"
        out.append(YearMention(_number(match["low"]), bool(match["upper"]), match.group(0)))
    return out


def minimum_years(text: str) -> list[float]:
    """Values that can be read as a minimum requirement in the text."""
    return [m.value for m in year_mentions(text) if not m.upper_bound]


def degree_grounded(degree: str, text: str) -> bool:
    return degree == "any" or bool(DEGREE_PATTERNS[degree].search(text))


NO_EXPERIENCE = re.compile(r"\bno\s+(?:prior\s+|previous\s+)?(?:work\s+)?experience\s+(?:is\s+)?(?:required|necessary|needed)\b", re.I)
