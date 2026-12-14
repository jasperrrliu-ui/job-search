# Daily job pipeline

Cloud Scheduler starts the `careergraph-daily-launcher` Cloud Run job once a day (deploy: `cloud/README.md`). The launcher
submits one Vertex pipeline run, `careergraph-daily`, with run ID `run_YYYY-MM-DD`:

| Step | Command | Reads | Writes |
|---|---|---|---|
| 1 collect | `collect --run-id R` | `data/companies.json` (or `config/companies.json` in the store) | `daily/R/jobs.jsonl`, `companies.json`, `summary.json` |
| 2 state | `state --run-id R` | `daily/R/*`, `state/current.json` → previous ledger | `state/R/ledger.jsonl`, `closed.jsonl`; `runs/R/parse_queue.jsonl`, `runs/R/summary.json`; moves `state/current.json` |
| 3 parse | `parse --run-id R --parse-run-id R` | `runs/R/summary.json` → queue | `parsing/R/…`, cached parses under `derived/` |
| 4 publish | `publish-parsed --parse-run-id R` | parse summary + queue | `releases/<id>/…`, moves `live/current.json`, `runs/R/report.json` |

Each step is safe to retry: collect and state return their finished summary instead of
running again, parse resumes, and publish reuses an existing release.

## Rules

* **Sources**: Greenhouse, Ashby, Lever, SmartRecruiters. Workday is off by default (6% of jobs,
  ~20% of its pages rate-limited from GCP, and its search-only listing can miss open jobs);
  turn it on with `CAREERGRAPH_PROVIDERS=greenhouse,ashby,lever,smartrecruiters,workday`.
* **Quick filter** (`collect.py`): DA / DS / MLE / DE titles; no senior titles or level numbers;
  at least one US location; posted within a year; JD of at least 300 characters.
* **IDs**: `job_id` = provider + company token + ATS job ID. `jd_hash` = SHA-256 of the
  normalized title + JD (case, quotes, dashes, bullets, spacing ignored).
* **Changes** (`state.py`): new or changed fingerprint → parse; unchanged → keep yesterday's exact
  text, so the parse cache is reused without an LLM call.
* **Closing**: not listed while its company polled OK → `missing`, closed on the 2nd consecutive
  miss. Company failed, returned nothing, or answered only partly → `stale`, closed 7 days after
  the job was last seen.
* **Sudden drop**: a company whose live jobs fall by more than half in one run (at least 5
  lost) closes nothing that day; its missing jobs are kept as `stale`.
* **Quality levels** (`quality.py`), shown at the start of the daily report line:

  | Level | Meaning | When |
  |---|---|---|
  | GREEN | use it | nothing below |
  | YELLOW | published; some data is older | Workday OK < 60% (if enabled); stale > 10% of live jobs; a company's closures held; a company failed 3+ runs in a row; first run |
  | RED | not published, app keeps yesterday's release | Greenhouse/Ashby/Lever/SmartRecruiters OK < 95%; their failures grow by > max(20, 25%); > max(25, 25% of live) jobs close at once; live jobs fall below half; parse failures > 5%; embedding failures > 5%; release below half of the live one |

  A red state step keeps `state/current.json` on the last good run and fails, so the Vertex run
  turns red. After review, accept it with `bash scripts/setup.sh accept <run_id>` (attempt 2 of the
  same run; collect is reused), or by hand with `CAREERGRAPH_ACCEPT_DEGRADED=<run_id>`.
  Per-company failure streaks are in `state/<run_id>/health.json`.
* **Publishing** (`release.py`): jobs that require more than 2 years are excluded; embeddings
  are made only for new text; a release with fewer than half of the live release's jobs is
  refused, so the app keeps yesterday's.

## Run by hand

```bash
cd src/job-pipeline && uv sync
export STORE=gs://<bucket>/careergraph        # or a local folder
uv run python -m careergraph_jobs --store $STORE collect --run-id run_2026-12-11
uv run python -m careergraph_jobs --store $STORE state   --run-id run_2026-12-11
```

`--limit 50` on collect polls only the first 50 companies. A second run on the same day needs
a later run ID, e.g. `run_2026-12-11_b`.
