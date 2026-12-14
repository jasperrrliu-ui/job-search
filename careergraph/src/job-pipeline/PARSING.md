# Parsing step (`parse`)

Reads the queue `state` wrote (`runs/<run_id>/summary.json` -> `parse_queue.jsonl`) and parses
every job in its own killable worker process with a per-job deadline.

Per job:

1. **Cache.** Key = job ID + exact JD text hash + identity. The identity holds every setting
   that changes output: `PIPELINE_VERSION`, select / parser versions, thresholds, the guide and
   parser prompt hashes, the alias table hash, reasoning efforts, LLM model and endpoint, and
   the classifier model version. Same key -> reused, no classifier or LLM call.
2. **Classifier** (`classifier.py`): `GET /metadata` then `POST /predict` on the v5 service, with
   bounded retries, an optional backup URL, an ID token for private Cloud Run URLs, and a
   write-once score cache. The answer must contain exactly `cg_v5.prepare`'s lines.
3. **Select + parse** (`src/jd-parser/v6_pipeline.py`): middle band with the model's default
   reasoning effort, parser with `low`, temperature 0. A reply that is not a JSON object is
   asked once more; API errors retry with backoff inside the job deadline.
4. **Validate**: schema, identity, every quote verbatim in the JD, every skill name inside its quote.
5. **Store**: `result.json` (JDRequirements), `job_facts.json` (job facts, new skill-name
   candidates), `selection.json` (bands and per-line scores), `level.json`, every LLM request and
   response.

A failed job falls back to the newest valid parse of the identical JD text (`carried_forward`).
The run is **degraded** (not published) when more than 5% of jobs fail or more than 20% are carried
forward; the first 8 jobs are a smoke phase that stops a systematically failing batch early.
