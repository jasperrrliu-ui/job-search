# CareerGraph data contracts (MS2)

Four JSON formats that pass between pipeline stages. Agree on these first so everyone can build in parallel.

| File | Produced by | Read by |
| --- | --- | --- |
| `examples/job.json` | data-snapshot (Jasper's tracker export) | jd-parser, rag-index, api |
| `examples/jd_requirements.json` | jd-parser (rules + LLM fallback) | rag-index, matcher |
| `examples/resume_profile.json` | resume extractor (LLM) | matcher |
| `examples/preferences.json` | one user request | job metadata filter before matcher |
| `examples/match_result.json` | matcher + recommendation | api, frontend |
| `RecommendationReport` (models.py, one per resume) | recommender | api, frontend |

All examples use the running example from the slides (one JD with R1–R4, one resume with E1.1 and P1.1).

## Rules

- **Copy, don't infer.** `source_quote`, `source_text` are verbatim. Missing values are `null`.
- **IDs are the glue.** Requirements are `R1, R2, …`; evidence is `E1.1` (experience 1, bullet 1) or `P1.1` (project 1, bullet 1); education `ED1`. Match results cite these IDs only.
- **Extraction keeps the source name.** A skill is `{"raw": "sklearn"}`. Alias matching reads `raw` later; no canonical skill is written into the extracted record.
- **Preferences are request data.** They are validated separately and are not part of `ResumeProfile`.
- **OR groups.** `skills_any_of` and `qualification_any_of`: any one item satisfies. Inside a qualification path, degree AND years both apply.
- **Status words.** Eligibility uses `met / not_met / unknown`. Skills and capabilities use `supported / partial / insufficient / uncertain`.
- **Versions.** Extracted outputs record their parser version; matching records the alias version used for the decision.

## Validate

```bash
pip install pydantic
python validate.py              # checks examples/
python validate.py my_outputs/  # checks your own four files
```

Besides the field formats, it checks that every quote appears in the JD, every cited ID exists in the resume or JD, and every requirement has a result. This is the "code checks structure and source quotes" step from the slides. Use the same models in your stage before writing output.

## Changing a format

Edit `models.py` and the matching example together, run `validate.py`, and tell the team before merging.
