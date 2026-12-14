# Recommender (MS5, v0.9)

The matcher's results for one resume (one `match_result.json` per job), the `jd_requirements`, and the `resume_profile` become one **recommendation report** (`schemas/models.py::RecommendationReport`). The report has:

- **jobs:** ranked. Each job has the matcher's action (apply / reframe / build / needs_review), the weighted match score, required coverage, and up to 6 notes. Each note quotes the resume line it is about.
- **show_on_resume:** skills the matcher found under another name in your work.
- **to_build:** skills and capabilities for which the matcher found no evidence in a bullet.
- Both lists are counted over `jobs_within_reach` (see below).
- **resume_lines** and **citations:** every resume bullet, and every requirement the matcher marked as supported together with the bullets it cited (the "Your resume" tab).

All code, no LLM. The action itself is decided once, by the matcher (`src/matcher/recommend.py`). The recommender explains that action and turns it into concrete next steps.

## Notes

| Type | When | Example |
|---|---|---|
| `reframe` | A bullet shows part of the requirement or describes the skill in different words | Add scale or results to a bullet to show depth. |
| `build` | No bullet shows the skill, even if the Skills section lists it | Gain experience with Spark or add a bullet if you have already used it. |
| `review` | eligibility `not_met` or `unknown`, `uncertain` results, soft skills | Please confirm — "Location: San Jose, California"; Your M.S. Data Science ends 2026, so you may no longer be enrolled when the job starts. |

- **One note per JD line.** The parser may cut one sentence into several requirements (skills plus the rest of the sentence). Their results become a single note, so the same sentence is never shown twice. Parts that are fine are marked ✓.
- **Action first.** The note starts with a short label for the requirement (the full text is in the cited requirement), then says what to do, and quotes the resume line.
- **One eligibility note per card.** Every `not_met` reason goes into one "Not eligible" note, and the card shows nothing else (open conditions and gap advice are moot); otherwise every `unknown` reason goes into one "Please confirm" note that quotes the posting.
- **No repeats, no judge failures.** A note text appears once per card; requirements the LLM judge failed on are counted in one "could not be checked automatically" note instead of quoting the failure.
- **Order:**
  1. eligibility
  2. required build, then required reframe, then required review
  3. preferred build, then preferred reframe, then preferred review
  4. soft skills
- **Limit.** Only the first `max_notes` (6) notes are shown; `more_notes` counts the rest.

## Ranking and the two cross-job lists

- **Ranking:**
  1. Jobs the candidate is not eligible for always go last.
  2. Then by action (apply, reframe, needs_review, build).
  3. Then by weighted match score, highest first.
  4. If scores tie, eligibility met before unknown.
- **Required coverage** = (supported + 0.5 × partial) / required requirements. Soft skills are excluded. If the posting has no required lines, duties count instead.
- **Which jobs count.** Both lists use jobs in `jobs_within_reach`. Eligibility must allow the job and the [weighted match score](../../docs/MATCHING_POLICY.md) must reach 50%. The API also excludes jobs with no assessable coverage and jobs with a nationality restriction in the title.
- **`show_on_resume`.** The matcher found evidence for a named skill under a different name. Use the posting’s wording only if it describes your work accurately.
- **`to_build`.** These skills and capabilities lack evidence in a bullet. The Skills section alone is insufficient. Missing skills found in a longer requirement replace the full sentence in the list. Soft skills and degree requirements are excluded.
- **What closing a gap would change.** For a capability gap, `action_if` reruns the matcher's `decide` with full work experience credit on that requirement. The job gets `if_closed` only when the original decision can be reproduced and the resulting action changes. A named skill alone may cover only part of a sentence, so these items never get a projected action. This calculation estimates what the app would recommend, with no claim about hiring outcomes.
- **Resume lines and citations (v0.8):** `resume_lines` has every bullet of the profile, in resume order. `citations` has one entry per requirement, over all checked jobs, that the matcher marked as `supported` and that cites at least one bullet: the job, the requirement's quote and priority, and the cited bullet ids (`cited_lines`). Soft-skill requirements are left out, as in the coverage, because almost any bullet is cited for them. `partial` results are left out. Limits: a citation is the LLM judge's reading. The code checks that a cited id exists, not that the bullet supports the requirement. One real run (20 jobs, the sample resume) gave 69 citations: 30 with one cited bullet, 22 with two, 17 with three, which is 125 requirement-bullet pairs. One person read 12 random pairs: 7 clear, 2 partly right, 3 loose. The 4 pairs from a requirement with one cited bullet were all clear; the 5 that were partly right or loose all came from requirements with two or three cited bullets. This is why the page shows a requirement with all its cited bullets. Ids of education and experience records are dropped from a citation (1 of the 69 also cited a degree), so the tab can show a bullet as the evidence when the judge also used a record. The counts cover every checked job, also the ones the plan leaves out (ruled out, or needs review). A bullet with few citations is not a weak bullet: few of the checked jobs asked for what it shows.
- **Known limits of the two lists (found in review, not fixed):** an OR group ("Spark or Hadoop") is merged into a single skill before the API removes jobs it does not trust, so the plan can name "Spark" for a job that also accepts Hadoop. A capability that shares its sentence with separately checked skills is labelled "(besides X)" in every job with that sentence, also in a job where X was not checked separately.
- **Merging:** capabilities merge across jobs only when the JD text is identical (e.g. Stripe's "Proficiency with AI tools…" in two postings). An OR group ("Spark or Hadoop") is merged into a single skill it contains ("spark").

## Checks (`validate_report`, run on every report)

- **Inputs belong together:** the same `resume_id` and `job_id`, and every id cited by the matcher exists.
- **Schema:** the report validates against `RecommendationReport`.
- **Cross-job lists:** each entry points at a real result of the right kind (work under another name or insufficient evidence) in a job within reach.
- **Every note cites a requirement**, and at least one cited requirement fits the note type:
  - build → insufficient
  - reframe → partial or supported under another name
  - review → not_met / unknown / uncertain
- **Every resume id a note cites exists.**

## Run

```bash
cd src/recommender
uv run --extra dev pytest -q              # offline tests
uv run run_fixtures.py --offline          # 13 test resumes x 5 labeled jobs, matcher without LLM
uv run run_fixtures.py                    # uses the matcher's live results in ../matcher/out/fixtures

# one resume, from match.py outputs
uv run report.py --resume path/to/resume_profile.json --matches path/to/match_out/ \
                 --jd ../../data/labels/jd_requirements/ --out out/report.json
```

## Not in v0.1 (planned)

- **LLM wording for reframe notes.** The LLM rewrites only an existing bullet; code then rejects any new skill, number or employer that is not in the original.
- **RAG retrieval of jobs for a resume (pgvector / embeddings).** This replaces "match against every job".
- **A `strength` note type** for well-supported requirements to highlight. This would change the schema.
