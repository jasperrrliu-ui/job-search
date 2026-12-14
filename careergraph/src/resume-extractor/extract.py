"""Resume extractor: resume text -> resume_profile.json

    # with the LLM (uses RESUME_MODEL; falls back to OPENAI_MODEL)
    python extract.py tests/example_resume.txt

    # offline: reuse a saved LLM layout instead of calling the API
    python extract.py tests/example_resume.txt --layout tests/example_llm_layout.json

Pipeline:
  1. preprocess  read, redact contact details, number lines (code)
  2. llm         assign line ids to sections, list skills per line (LLM, by line id only)
  3. build       verify every claim against the original line, preserve raw skills, number evidence (code)
  4. validate    check against schemas/models.py
Outputs resume_profile.json and extraction_report.json (dropped claims, warnings, versions).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path[:0] = [str(REPO / "schemas"), str(REPO / "shared")]

from build import LayoutError, build_profile  # noqa: E402
from models import ResumeProfile  # noqa: E402
from preprocess import number_lines, read_text_with_methods, render_for_prompt  # noqa: E402
from prompt import PROMPT_VERSION, SYSTEM, retry_message, user_message  # noqa: E402

EXTRACTOR_VERSION = "resume-extractor-v0.4-raw"
MAX_ATTEMPTS = 2


def get_layout(lines, args, model):
    if args.layout:
        return json.loads(Path(args.layout).read_text(encoding="utf-8")), "saved-layout"
    from llm import call_json

    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": user_message(render_for_prompt(lines))}]
    return call_json(messages, model), messages


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("resume", type=Path)
    ap.add_argument("--resume-id")
    ap.add_argument("--layout", help="saved LLM layout JSON (skips the API call)")
    ap.add_argument("--out", type=Path, default=Path("out"))
    args = ap.parse_args()

    if not args.layout:
        import llm  # noqa: F401  (loads the repo .env, if any)
    model = os.environ.get("RESUME_MODEL") or os.environ.get("OPENAI_MODEL", "")
    if not args.layout and not model:
        sys.exit("Set RESUME_MODEL or OPENAI_MODEL, or pass --layout for an offline run.")

    text, reading_methods = read_text_with_methods(args.resume)
    lines = number_lines(text)
    resume_id = args.resume_id or args.resume.stem

    layout, messages = get_layout(lines, args, model)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            # Strict on all but the last attempt: content lines left out trigger a retry;
            # on the last attempt they only become warnings so we still get a profile.
            strict = not args.layout and attempt < MAX_ATTEMPTS
            profile, rep = build_profile(layout, lines, resume_id,
                                         EXTRACTOR_VERSION, strict=strict)
            break
        except LayoutError as e:
            print(f"[attempt {attempt}] layout errors: {e.errors}")
            if args.layout or attempt == MAX_ATTEMPTS:
                return 1
            from llm import call_json
            messages = messages + [{"role": "assistant", "content": json.dumps(layout)},
                                   {"role": "user", "content": retry_message(e.errors)}]
            layout = call_json(messages, model)

    ResumeProfile.model_validate(profile)  # raises if the contract is broken

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "resume_profile.json").write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
    report = {
        "resume_id": resume_id,
        "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "extractor_version": EXTRACTOR_VERSION,
        "prompt_version": PROMPT_VERSION,
        "model": model or "saved-layout",
        "lines": len(lines),
        "reading_methods": reading_methods,
        "evidence_bullets": len(profile["evidence"]),
        "dropped": rep.dropped,
        "warnings": rep.warnings,
    }
    (args.out / "extraction_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"[{resume_id}] {len(lines)} lines -> {len(profile['evidence'])} evidence bullets, "
          f"{len(rep.dropped)} dropped claims, {len(rep.warnings)} warnings -> {args.out}/")
    for d in rep.dropped:
        print("  dropped:", d)
    for w in rep.warnings:
        print("  warning:", w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
