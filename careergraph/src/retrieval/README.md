# Candidate retrieval

The fixed 239-job snapshot has precomputed `gemini-embedding-001` document vectors in `data/processed/job_embeddings.jsonl`. `retrieve.py` compares each new resume query vector to the hard-filtered pool by exact cosine. For each selected role family it takes 30% of that pool, capped at 20 jobs; BM25 reranks the top twice that many with reciprocal rank fusion. The selected IDs go to the existing matcher. No alias normalization occurs in this stage; original JD quotes and resume evidence remain available for detailed matching.

When `job.json` or saved JD parses change, run this from the repository root after updating the parse snapshot:

```powershell
uv run --project src/api-service python src/retrieval/retrieve.py prepare
```

Preparation reuses job vectors whose snapshot ID and embedding-text hash still match, and calls Vertex only for changed or new jobs. It writes the new index atomically. A user request refuses missing or stale vectors; it never silently matches against an outdated index. Use `GCP_PROJECT_ID` and Google Application Default Credentials for the embedding API.

## Chunk context with pgvector

The `rag` branch adds a second retrieval step **after** the existing job shortlist.
The saved job vectors, Gemini model, resume query text, role/level filters,
per-role candidate counts, cosine scores, and BM25/reciprocal-rank ordering are
unchanged. The same query vector retrieves up to two original-JD passages per
selected job from pgvector. No second resume embedding call is made.

`chunk_store.py` slices the original descriptions into 1,500-character windows
with 200-character overlap. The 239-job snapshot produces 1,038 chunks. Each
row retains exact source text, character offsets, job/snapshot IDs, source hash,
embedding title, model, region, dimensions, and chunk version. Chunk embeddings
use the existing Vertex `gemini-embedding-001` model with 768 dimensions and
`RETRIEVAL_DOCUMENT`; old Ollama embeddings are not compatible or reused.
Exact cosine search is sufficient for this corpus; no approximate index is used.

The matcher still receives **every parsed requirement** for each selected job.
A separate `context.json` supplies the retrieved passages, validated against the
original job text before they reach the judge. Passages can clarify employer
wording; they cannot introduce requirements or serve as evidence of candidate
skills. The judge's citation checks still accept only resume evidence IDs.
Adding context can change semantic judgments, even though the shortlist is fixed.

### Prepare and run with Docker Desktop

Complete the root README's own-project GCP/ADC setup first. These commands work
in PowerShell and macOS shells from this branch's repository root:

```sh
docker compose -f compose.yaml -f compose.local.yaml -f compose.rag.yaml run --build --rm api python src/retrieval/retrieve.py prepare-rag
docker compose -f compose.yaml -f compose.local.yaml -f compose.rag.yaml up -d --build
```

The first command starts PostgreSQL and embeds the source chunks using your own
GCP project. It makes paid Vertex calls for new/changed chunks; allow several
minutes on the first run. It never rewrites `job_embeddings.jsonl`. Preparation
commits one complete job at a time; rerun after interruption to reuse completed
jobs. Unchanged chunks require no model calls. Run only one preparation writer
at a time. If jobs or titles change, rerun preparation before matching.

The second command starts the normal application at `http://127.0.0.1:8080`.
Choose the synthetic sample resume for a shareable example. The saved run has
`retrieval.json` (unchanged candidate ranking plus chunk context), `context.json`,
`shortlist.jsonl` (complete parsed JDs), per-job matches, and the final report.
These stay in the ignored runtime volume; user resume text is not published.

PostgreSQL is reachable only inside the Compose network. Its fixed password is
for this local demo, not a public database deployment. `rag-data` retains the
chunk index; normal `down` preserves it. `down -v` deletes the index and saved
runs. Use the same Compose project name across preparation and app startup.

Omitting `compose.rag.yaml` retains the original job-only retrieval path, with
no PostgreSQL dependency. RAG and job-only saved runs are not replayed across
modes. If RAG is enabled and the chunk index is missing/stale, matching fails
visibly with preparation instructions; there is no silent fallback.

For a host Python run, set `RETRIEVAL_DATABASE_URL` to a PostgreSQL database with
pgvector available and use the API's locked environment. Preparation is
`python src/retrieval/retrieve.py prepare-rag`. The matcher also accepts
`--context path/to/context.json` for explicit CLI handoffs.

### Verification

The API tests compare RAG and baseline shortlist results exactly and assert one
query embedding call. Real database tests cover reuse, incomplete/stale indexes,
source integrity, scoped cosine search, and interrupted replacement. The full
snapshot handoff test passes complete selected JDs through the matcher and
recommender. Set `RETRIEVAL_TEST_DATABASE_URL` to run these tests against a real
pgvector instance; each test creates and removes only its own isolated schema.
CI provides that database automatically.

These tests use deterministic vectors and disable live matching. They verify
integration and preservation of behavior, not semantic retrieval quality. A
live Gemini/model demonstration requires your configured GCP project.
