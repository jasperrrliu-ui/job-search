# JD parser v6

Turns a job description into `JDRequirements` (the schema the matcher reads) plus `job_facts`.

```
description_text
  -> cg_v5.prepare            split + tidy lines, each with its heading path
  -> v5 line classifier       G (who may apply), S (technical work), I (job facts) per line
  -> select_v5.select         max score >= 0.9 keep, < 0.01 drop, otherwise gpt-oss-120b decides
                              (60-line chunks, v5 labelling guide, default reasoning effort)
  -> parser_v6.parse          G lines -> degree / years paths (checked against the text)
                              S lines -> skills (alias table first, LLM otherwise; "or" groups by code),
                                         priority from the heading, a capability when names are not enough
                              I lines -> job_facts (location, pay, dates ...), never requirements
                              (reasoning effort "low")
```

| File | What it is |
|---|---|
| `cg_v5.py`, `fix_lines.py` | Line splitting and tidying (same as training data) |
| `select_v5.py` | Classifier inference (3 seeds averaged), three bands, middle-band LLM |
| `parser_v6.py` | Parser v6.3 (`PARSER_VERSION = "jd-parser-v6.3"`) |
| `prompts/guide_v5.txt` | Middle-band labelling guide (v5, the one used to label training data) |
| `v6_pipeline.py` | Glue for the job pipeline: checks the classifier answer, runs both steps with the benchmark settings, maps quotes back to verbatim JD text |
| `qualification_terms.py` | Degree / year terms used by the level step |
| `../../data/aliases.json` | Shared skill table v0.6 (195 skills, 175 aliases), also used by the matcher |

`cg_v5.py`, `fix_lines.py`, `select_v5.py` and `parser_v6.py` are copied unchanged from the
Colab notebooks that produced the benchmark; change them only after re-running it.

**Benchmark** (36 held-out JDs, v5 labels, any label): MS4 union parser P 0.489 / R 0.607 / F1 0.541;
v6 P 0.822 / R 0.978 / F1 0.893. Reproduce with `scripts/benchmark_v6.py` (needs Vertex).

**Adding a skill**: edit `data/aliases.json` only and bump its `version`; the parse cache key
includes the table's hash, so affected JDs are re-parsed. Each parse records `new_names`
(names the LLM found that the table lacks) as candidates.
