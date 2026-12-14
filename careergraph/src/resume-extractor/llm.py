"""Kept for backwards compatibility: the LLM client now lives in shared/llm_client.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared"))

from llm_client import CACHE_DIR, call_json, parse_json  # noqa: E402,F401
