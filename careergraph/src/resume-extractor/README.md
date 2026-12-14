# resume-extractor

Extract structured data from `.txt`, `.pdf`, or `.docx` resumes into `resume_profile.json`, using the `ResumeProfile` schema in `schemas/models.py`. PDFs use embedded text when available and Tesseract OCR for pages with little extractable text.

The LLM identifies sections and fields. Code copies the source text and checks extracted values against the resume. Skill names remain raw; this component does not load an alias table.

## Quick start

```bash
cd src/resume-extractor
uv pip install -r pyproject.toml
# For local OCR outside Docker, install the Tesseract executable with English language data.

gcloud auth application-default login
export OPENAI_BASE_URL=https://aiplatform.googleapis.com/v1/projects/YOUR_PROJECT_ID/locations/global/endpoints/openapi
export RESUME_MODEL=openai/gpt-oss-120b-maas

python extract.py path/to/resume.txt --out out/
```

Requires Agent Platform User access on your own GCP project. In PowerShell, set `$env:RESUME_MODEL = "openai/gpt-oss-120b-maas"` instead of using `export`. The extractor prefers `RESUME_MODEL` and falls back to `OPENAI_MODEL` for existing setups. See `../../deliverables/MS2-deliverables/docs/GCP_SETUP.md` for enabling the model and local ADC.

Outputs: `resume_profile.json` and `extraction_report.json`. The report includes
`reading_methods` (`txt`, `docx_text`, `pdf_text`, or `ocr` per page). PDF/DOCX
uploads are limited to 10 MiB, PDFs to 10 pages, and extracted text to 120,000
characters. Unreadable files stop before an LLM call.

To run offline with a saved LLM response:

```bash
python extract.py tests/example_resume.txt --layout tests/example_llm_layout.json
```

Responses are cached in `.cache/` by model, prompt, and resume. Bump `PROMPT_VERSION` in `prompt.py` when changing the prompt.

## How it works

1. **Read** (`document_reader.py`): get text from DOCX and PDF; OCR only PDF pages whose text layer is insufficient.
2. **Preprocess** (`preprocess.py`): redact emails, phone numbers, and links; number non-empty lines and mark bullets.
3. **Identify** (`prompt.py`, `llm.py`): assign line IDs to education, experience, projects, skills, or ignored content; identify fields and skills from those lines.
4. **Build** (`build.py`): copy source text, drop unsupported fields, fill missing dates and employment details using fixed patterns, preserve raw skills, and assign evidence IDs.
5. **Validate** (`extract.py`): validate against `ResumeProfile` and write both output files.

Missing content lines or invalid line IDs trigger one retry. Resume instructions are treated as data and ignored.

## Historical checks

```bash
pytest -q              # 21 code tests; no API needed
python run_batch.py    # Extract and score all 8 test resumes
```

The reported results below belong to v0.2, before the raw-only contract change. Its checks still contain old alias expectations and need migration before they can establish a v0.3 result. Cases cover wrapped bullets, multiline headers, grouped skills, vague descriptions, research/TA/contract roles, prompt injection, messy formatting, and dense resumes.

Fixtures are in `tests/resumes/`; expected results are in `expectations.json`.

The run used `openai/gpt-oss-20b-maas` on Vertex AI: roughly 4 seconds and $0.0005 per resume.

## Limitations

- `employment_type` stores one value, so it cannot represent both research and part-time status. A proposed fix is to split it into `role_type` and `commitment`.
- Generic terms such as “regression” and “DAGs” may appear as skills; filtering during matching is still undecided.
- OCR requires the Tesseract executable and English language data on the host; the Dockerfile installs both.
- Names are not redacted. Use synthetic or consented resumes, and never commit real resumes.
