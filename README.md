# Job Search

[![Job search](https://github.com/jasperrrliu-ui/job-search/actions/workflows/job-search.yml/badge.svg)](https://github.com/jasperrrliu-ui/job-search/actions/workflows/job-search.yml)
[View the tracker dashboard](reports/TRACKER_STATUS.md)

Minimal target-company job tracker. It polls public ATS job-board APIs, stores job
history in SQLite, applies editable domain rules, and renders a daily digest.

## Current scope

- Providers: Greenhouse API, Greenhouse board HTML, Ashby, Lever, Workday
- Storage: local SQLite (`data/jobs.db`)
- Evaluation: deterministic hard eligibility, parsed degree/YOE pathways, and
  separate direction/capability/resume/trajectory fit dimensions
- Delivery: text digest preview; real email and cloud scheduling come after the
  local flow is validated

The active registry polls verified ATS sources. New companies are
silently baselined on their first successful poll, so their historical openings
are not misreported as newly posted jobs. A separate 1,586-company multi-source
Ring 1 pool is retained for Company Lens screening and future adapter work. It
combines the S&P 500, Lenny 100, a current unicorn database, AI/cloud rankings,
and the existing registry; candidate entries do not increase scheduled polling
cost until their official source is verified.

Run a source-coverage pass to promote candidates with an official careers entry
that resolves to a supported public ATS. It also writes a transparent ledger of
companies that are `verified_active`, `known_unsupported`,
`needs_official_url`, or `unverified`; being in the candidate pool never means a
company is silently treated as monitored.

```powershell
python scripts/discover_company_sources.py --all-candidates --workers 20
```

Company Lens uses 1,500 employees as the default minimum. Smaller companies stay
out unless they are explicitly marked `EXCEPTION_HIGH_FIT`. The active search
taxonomy covers Data Analyst, Data Scientist, Data Engineer, and Machine Learning
Engineer roles.

Workday polling uses focused all-data-career discovery searches, five bounded
network workers, and the listing `externalPath` as a persistent ID. Full job descriptions
are fetched for newly discovered postings and backfilled when an existing Workday record
has no usable description, so recommendations are not based on title alone.

## Run

Python 3.11+ is enough. There are no third-party dependencies.

```powershell
# First run only: save today's openings as the baseline.
python -m job_tracker bootstrap

# Later runs: detect new or changed jobs.
python -m job_tracker poll

# Preview jobs not yet included in a sent digest.
python -m job_tracker digest

# Save the preview to a file.
python -m job_tracker digest --output outputs/digest.txt

# Analyze retained internships, campus/new-grad roles, and <=2 YOE supply.
python -m job_tracker campus-report --output outputs/campus-report.txt

# Identify ATS sources that are failing or have never successfully polled.
python -m job_tracker source-health --output outputs/source-health.txt

# Show the source-to-feedback tracker funnel and data-collection window.
python -m job_tracker status

# Re-score all existing openings after changing domain rules. This does not poll
# an ATS or send email.
python -m job_tracker reevaluate
```

To mark the current digest as sent:

```powershell
python -m job_tracker digest --mark-sent
```

Do not use `--mark-sent` for ordinary previews.

Record a real decision so it can become future domain knowledge:

```powershell
python -m job_tracker feedback --job-id 123 --decision APPLY --reason "Strong applied AI role"
```

The `email` command sends through any SMTP provider and marks included jobs as
sent only after delivery succeeds. It needs four environment variables:

```powershell
$env:SMTP_HOST = "smtp.example.com"
$env:SMTP_PORT = "587"
$env:SMTP_USER = "your-sender-account"
$env:SMTP_PASSWORD = "your-provider-password-or-api-key"
python -m job_tracker email
```

The recipient and subject live in `config/delivery.json`. Do not commit passwords
or API keys to Git.

## GitHub Actions

`.github/workflows/job-search.yml` sends morning and afternoon digests at about
08:17 and 14:17 America/New_York, with 09:17 and 15:17 fallback triggers. A
fallback skips polling when its delivery slot already succeeded. Add the Gmail app
password as a repository Actions secret named `SMTP_PASSWORD`, then manually run
the workflow once to verify delivery. The SQLite database is persisted in the
Actions cache.

Run the manual `Campus and New Grad Report` workflow to analyze every job retained
in that cache. It emails separate counts for explicit campus/new-grad roles and
roles that merely appear compatible with zero to two years of experience, plus
company-level recurrence signals.

## CareerGraph matching (personal)

`careergraph/` is a copy of the CareerGraph job pipeline, JD parser, matcher, recommender and
resume extractor. `job_tracker/careergraph_search.py` runs them for one resume:

- **Daily, 07:00 and 13:00 New York** (08:00 / 14:00 are fallbacks): collect -> state -> parse ->
  publish on a private store, then match the jobs that are new in this run (DS / MLE,
  new grad / campus, or no stated level with at most 2 years required) and email the results
  grouped by Apply / Reframe / Build / Check eligibility. If this step fails, the old tracker
  digest is sent instead.
- **Setup, once** (`workflow_dispatch`, mode `setup`): seeds the store from CareerGraph's
  latest run, ranks every open job by resume embedding + BM25 (RRF) and emails the top 16.

- **On demand** (`Check job links` workflow): paste job links into Run workflow, or open an issue
  titled "Check ..." with links one per line. A page that cannot be read (LinkedIn often) can be
  pasted as `=== Title | Company` followed by the description. Every posting is checked, with no
  role or level filter, and the result is emailed.

The resume is not in this repository. Upload it to `CG_RESUME_URI` (default
`gs://ms3-run-513900-careergraph/job-search/input/resume.pdf`); replacing the file is enough, the
structured profile is rebuilt when the file changes.

Repository variables: `GCP_WIF_PROVIDER`, `GCP_TRACKER_EXPORT_SA` (existing), optional
`CG_STORE`, `CG_RESUME_URI`, `CAREERGRAPH_CLASSIFIER_URL`.

## Configuration

- `config/companies.json`: mutable company registry and ATS source settings
- `config/company_candidates.json`: non-active large-employer candidate pool
- `config/company_lens.json`: company-size threshold and activation policy
- `config/source_backlog.json`: classified companies that still need an adapter
- `config/domain.json`: candidate facts, hard-fail rules, target role clusters,
  resume evidence, and optional semantic-interpreter settings
- `config/schedule.json`: mutable polling and digest schedule

The program contains no Jasper-specific companies, titles, or thresholds. Those
values live in configuration and may be changed without editing the tracker.

## Optional LLM evaluation

The default evaluator is free and deterministic. It labels source-backed job age as
`FRESH`, `RECENT`, `STALE`, `UPDATED_DATE_ONLY`, or `AGE_UNKNOWN`; it never treats
the system's `first_seen_at` timestamp as an official posting date. Only explicitly US-located jobs
enter the email; ambiguous `Remote` locations stay `UNKNOWN`/`HOLD`. The primary
target title families are Data Analyst, Data Scientist, Data Engineer, and
Machine Learning Engineer. Internship/co-op, new-grad/campus, full-time 0-2 YOE,
and YOE-unknown roles are distinct career-stage tracks. Senior/Sr. titles are
excluded unless the JD contains an explicit
qualification path requiring no more than two years of experience; those rare
exceptions remain low-priority review items. Lead, Staff, Principal, Manager,
Director, Head, VP, Architect, and Supervisor titles are excluded at the
candidate gate. Digests group results into Internship/Co-op, New Grad/Campus,
Full-time 0-2 YOE, YOE Unknown, and Senior Exception sections. Unknown YOE is
retained for review rather than silently treated as zero years or discarded.

Historical completeness depends on the provider. Greenhouse, Ashby, Lever, and
Greenhouse HTML sources retain full-board data that can be reclassified. Other
sources use title-filtered discovery, so roles omitted by an older taxonomy cannot
be reconstructed retroactively; broader collection begins with the first v2 poll.

For plausible or ambiguous jobs, an optional OpenAI Responses API interpreter
can classify responsibilities and role identity with quoted JD evidence. It
cannot run hard filters or choose the final action. Enable it with
`llm.enabled=true` and `OPENAI_API_KEY`; change the model with `OPENAI_MODEL`.
Purchased Codex credits are not API credits. Never commit an API key.
