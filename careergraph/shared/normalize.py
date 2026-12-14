"""Skill-name normalization backed by the single data/aliases.json table.

Raw spellings remain in extracted records. Matching recalculates canonical names
from raw values using the current table.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ALIASES_PATH = Path(__file__).resolve().parents[1] / "data" / "aliases.json"


def _key(name: str) -> str:
    # Meaningful punctuation distinguishes names such as .NET, C++, and C#.
    return re.sub(r"\s+", " ", name.strip().lower())


class Normalizer:
    def __init__(self, path: Path = ALIASES_PATH):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.version: str = data["version"]
        self._lookup: dict[str, str] = {}
        for canonical, aliases in data["skills"].items():
            for name in [canonical, *aliases]:
                self._lookup[_key(name)] = canonical
        self.unmapped: set[str] = set()

    def is_known(self, raw: str) -> bool:
        return _key(raw) in self._lookup

    def canonical(self, raw: str) -> str:
        """Canonical name for a raw skill. Unknown names fall back to their lowercase form and are recorded."""
        k = _key(raw)
        if not k:
            raise ValueError("Skill name must not be blank")
        if k in self._lookup:
            return self._lookup[k]
        self.unmapped.add(raw)
        return k

    def skill(self, raw: str) -> dict:
        return {"raw": raw, "canonical": self.canonical(raw)}
