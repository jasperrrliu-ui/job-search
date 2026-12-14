"""Step 1: read the resume, redact contact details, number every line.

Numbering happens in code, BEFORE the LLM sees anything. The LLM can only point
at line ids (L1, L2, ...); it never retypes resume text. That is what makes the
final output verbatim by construction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

BULLET = re.compile(r"^\s*([-•*▪●◦·]|\d+[.)])\s+")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"(?<![\d.])(?:\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?![\d.])")
URL = re.compile(r"\b(?:https?://|www\.)\S+|\b(?:linkedin|github)\.com/\S+", re.I)


@dataclass
class Line:
    id: str        # "L7"
    text: str      # line text with the bullet marker removed, contact details redacted
    is_bullet: bool


def read_text(path: Path) -> str:
    return read_text_with_methods(path)[0]


def read_text_with_methods(path: Path) -> tuple[str, list[str]]:
    """Read TXT, PDF or DOCX; report whether a PDF page required OCR."""
    if path.suffix.lower() == ".txt":
        return path.read_text(encoding="utf-8"), ["txt"]
    from document_reader import read_resume

    pages = read_resume(path.name, path.read_bytes())
    return "\n".join(page.text for page in pages), [page.method for page in pages]


def redact(text: str) -> str:
    """Remove contact details before the text leaves the machine. Names are not detected; use test resumes."""
    text = EMAIL.sub("[EMAIL]", text)
    text = URL.sub("[URL]", text)
    # Phone = 3-3-4 digit groups (US style, optional +country code), so date ranges such as
    # "2019-2023" or "2022.06 - 2024.08" are left alone.
    return PHONE.sub("[PHONE]", text)


def number_lines(text: str) -> list[Line]:
    lines = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        is_bullet = bool(BULLET.match(raw))
        clean = BULLET.sub("", raw).strip()
        lines.append(Line(id=f"L{len(lines) + 1}", text=redact(clean), is_bullet=is_bullet))
    return lines


def render_for_prompt(lines: list[Line]) -> str:
    return "\n".join(f"{ln.id}{' [bullet]' if ln.is_bullet else ''}: {ln.text}" for ln in lines)
