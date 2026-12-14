"""Step 2 of the daily pipeline: compare today's jobs with the ledger and write the parse queue.

The ledger (``state/<run_id>/ledger.jsonl``, current one named by ``state/current.json``)
holds every job that is still live. For each job:

  * seen today, fingerprint new        -> ``new``        (parse)
  * seen today, fingerprint changed    -> ``changed``    (parse again)
  * seen today, fingerprint unchanged  -> ``unchanged``  (keep yesterday's exact text, so the
    parse cache keyed by job ID + text hash is reused and no LLM call is made)
  * not seen, its company polled OK    -> ``missing`` the first time, ``closed`` after the
    second consecutive run without it (decision C4)
  * not seen, its company failed, came back empty or only partly (Workday rate limits)
    -> kept as ``stale`` for up to ``STALE_DAYS`` days after it was last seen, then closed

Before closing anything, a company whose live jobs fell by more than half in one run (and by
at least ``HOLD_MIN_LOST``) is treated like a failed poll: an API that suddenly returns a
fraction of its board is far more likely than half of a company's data jobs closing at once.

Each company's failure streak (consecutive runs not polled OK) is kept in
``state/<run_id>/health.json``; the quality level of the run comes from ``quality.py``.
A red run writes its files but does not move ``state/current.json`` and fails the step.

Every live job goes into ``runs/<run_id>/parse_queue.jsonl`` in the app's Job shape, and
``runs/<run_id>/summary.json`` points at it; the parse step reads exactly these two files.
"""

from __future__ import annotations

from collections import Counter
from datetime import date

from .collect import run_date
from .contract import careergraph_level, sha256
from .quality import STREAK_WARN, Degraded, accepted, evaluate, poll_counts, reasons
from .storage import ObjectStore, jsonl, read_jsonl

STATE_VERSION = "state-v1"
POINTER = "state/current.json"
CLOSE_AFTER_MISSES = 2
STALE_DAYS = 7
HOLD_SHARE, HOLD_MIN_LOST = 0.5, 5


StateDegraded = Degraded     # name used by callers and tests


def held_companies(previous: dict[str, dict], today_rows: list[dict], company_status: dict[str, str]) -> list[str]:
    """Companies polled OK whose live jobs fell by more than half: hold their closures today."""
    before = Counter(r["company_code"] for r in previous.values())
    now = Counter(r["company_code"] for r in today_rows)
    return sorted(code for code, n in before.items()
                  if company_status.get(code) == "ok" and n - now[code] >= HOLD_MIN_LOST
                  and now[code] < HOLD_SHARE * n)


def health(previous: dict | None, statuses: list[dict], day: str) -> dict:
    """Consecutive runs each polled company has not been OK (companies not polled today drop out)."""
    previous = previous or {}
    out = {}
    for s in statuses:
        before = previous.get(s["code"], {"fail_streak": 0, "last_ok": None})
        ok = s["status"] == "ok"
        out[s["code"]] = {"name": s["name"], "fail_streak": 0 if ok else before["fail_streak"] + 1,
                          "last_ok": day if ok else before["last_ok"], "status": s["status"]}
    return dict(sorted(out.items()))


QUEUE_FIELDS = ("job_id", "snapshot_id", "source", "company", "title", "location", "role_family", "level",
                "first_seen_at", "posted_at", "description_text", "content_hash")


def _previous(store: ObjectStore, run_id: str) -> tuple[str | None, dict[str, dict]]:
    meta_key = f"state/{run_id}/meta.json"
    if store.exists(meta_key):          # retry of this run: compare with the same ledger as before
        previous_run_id = store.read_json(meta_key)["previous_run_id"]
    else:
        pointer = store.read_json(POINTER) if store.exists(POINTER) else None
        previous_run_id = pointer["run_id"] if pointer else None
        if previous_run_id and previous_run_id >= run_id:
            raise ValueError(f"Ledger is already at {previous_run_id}; refusing to rewind to {run_id}")
        store.write_json(meta_key, {"run_id": run_id, "previous_run_id": previous_run_id,
                                    "state_version": STATE_VERSION}, create_only=False)
    if previous_run_id is None:
        return None, {}
    rows = read_jsonl(store.read_bytes(f"state/{previous_run_id}/ledger.jsonl"))
    return previous_run_id, {row["job_id"]: row for row in rows}


def update(previous: dict[str, dict], today_rows: list[dict], company_status: dict[str, str],
           today: date) -> tuple[list[dict], list[dict], Counter]:
    """(ledger, closed, change counts). Pure function: same inputs, same output."""
    day = today.isoformat()
    ledger, closed, changes = [], [], Counter()
    seen = set()
    for row in today_rows:
        seen.add(row["job_id"])
        before = previous.get(row["job_id"])
        entry = {k: v for k, v in row.items() if k != "description_text"}
        if before is None:
            change, text, first_seen = "new", row["description_text"], day
        elif before["jd_hash"] == row["jd_hash"]:
            # Formatting-only edits: keep the exact text that was parsed, so its parse is reused.
            change, text, first_seen = "unchanged", before["description_text"], before["first_seen_at"]
        else:
            change, text, first_seen = "changed", row["description_text"], before["first_seen_at"]
        changes[change] += 1
        ledger.append({**entry, "description_text": text, "content_hash": "sha256:" + sha256(text),
                       "first_seen_at": first_seen, "last_seen_at": day, "missed_runs": 0,
                       "status": "open", "change": change})
    for job_id, before in previous.items():
        if job_id in seen:
            continue
        polled_ok = company_status.get(before["company_code"]) == "ok"
        if polled_ok:
            missed = before["missed_runs"] + 1
            if missed >= CLOSE_AFTER_MISSES:
                changes["closed"] += 1
                closed.append({**before, "closed_on": day, "closed_reason": "not_listed"})
                continue
            changes["missing"] += 1
            ledger.append({**before, "missed_runs": missed, "status": "missing", "change": "missing"})
        else:
            if (today - date.fromisoformat(before["last_seen_at"])).days > STALE_DAYS:
                changes["closed"] += 1
                closed.append({**before, "closed_on": day, "closed_reason": "company_not_polled"})
                continue
            changes["stale"] += 1
            ledger.append({**before, "status": "stale", "change": "stale"})
    ledger.sort(key=lambda r: r["job_id"])
    closed.sort(key=lambda r: r["job_id"])
    return ledger, closed, changes


def queue_row(row: dict, snapshot_id: str) -> dict:
    """One ledger row in the app's Job shape (plus lifecycle fields the parser ignores)."""
    level = "intern" if row.get("intern") else careergraph_level(row["title"])
    job = {"job_id": row["job_id"], "snapshot_id": snapshot_id,
           "source": {"ats": row["provider"], "source_job_id": row["source_job_id"], "url": row["url"]},
           "company": row["company"], "title": row["title"], "location": row["location"],
           "role_family": row["role_family"], "level": level,
           "first_seen_at": row["first_seen_at"], "posted_at": row["posted_at"],
           "description_text": row["description_text"], "content_hash": row["content_hash"]}
    assert tuple(job) == QUEUE_FIELDS
    return {**job, "lifecycle_status": row["status"], "change": row["change"]}


def state(store: ObjectStore, run_id: str, accept: bool = False) -> dict:
    """``accept``: promote this run even if it is red (after a person reviewed it)."""
    summary_key = f"runs/{run_id}/summary.json"
    if store.exists(summary_key):
        summary = store.read_json(summary_key)       # retry: decide again only whether to promote
        pointer = store.read_json(POINTER) if store.exists(POINTER) else {}
        if pointer.get("run_id") == run_id:
            return summary
        if summary["quality"]["status"] == "degraded" and not (accept or accepted(run_id)):
            raise StateDegraded(_degraded_message(run_id, summary))
        return _promote(store, run_id, summary)
    today = run_date(run_id)
    previous_run_id, previous = _previous(store, run_id)
    collected = store.read_json(f"daily/{run_id}/summary.json")
    raw = store.read_bytes(collected["jobs_key"])
    if sha256(raw.decode()) != collected["jobs_sha256"]:
        raise ValueError("Collected jobs changed after collection")
    today_rows = read_jsonl(raw)
    statuses = store.read_json(collected["companies_key"])
    company_status = {s["code"]: s["status"] for s in statuses}
    if not any(s == "ok" for s in company_status.values()):
        raise ValueError("No company was polled successfully; refusing to update the ledger")
    held = held_companies(previous, today_rows, company_status)
    company_status = {**company_status, **{code: "held" for code in held}}

    ledger, closed, changes = update(previous, today_rows, company_status, today)
    snapshot_id = f"snap_{today.isoformat()}"
    queue = [queue_row(row, snapshot_id) for row in ledger]

    previous_health_key = f"state/{previous_run_id}/health.json" if previous_run_id else None
    previous_health = (store.read_json(previous_health_key)
                       if previous_health_key and store.exists(previous_health_key) else None)
    company_health = health(previous_health, statuses, today.isoformat())
    failing = [{"code": code, "name": h["name"], "fail_streak": h["fail_streak"], "last_ok": h["last_ok"]}
               for code, h in company_health.items() if h["fail_streak"] >= STREAK_WARN]
    store.write_json(f"state/{run_id}/health.json", company_health, create_only=False)
    ledger_key, closed_key = f"state/{run_id}/ledger.jsonl", f"state/{run_id}/closed.jsonl"
    queue_key = f"runs/{run_id}/parse_queue.jsonl"
    ledger_data, closed_data, queue_data = jsonl(ledger), jsonl(closed), jsonl(queue)
    store.write_bytes(ledger_key, ledger_data, create_only=False)
    store.write_bytes(closed_key, closed_data, create_only=False)
    store.write_bytes(queue_key, queue_data, create_only=False)
    summary = {
        "run_id": run_id, "state_version": STATE_VERSION, "as_of": today.isoformat(),
        "previous_run_id": previous_run_id, "collect_summary_key": f"daily/{run_id}/summary.json",
        "company_status": collected["company_status"], "collected_jobs": len(today_rows),
        "polls": poll_counts(statuses), "held_companies": held, "failing_companies": failing,
        "change_counts": dict(sorted(changes.items())),
        "lifecycle": {"open": sum(r["status"] == "open" for r in ledger),
                      "missing": sum(r["status"] == "missing" for r in ledger),
                      "stale": sum(r["status"] == "stale" for r in ledger),
                      "closed": len(closed), "parse_queue_count": len(queue)},
        "role_counts": dict(sorted(Counter(r["role_family"] for r in queue).items())),
        "parse_queue_key": queue_key, "ledger_key": ledger_key, "closed_key": closed_key,
        "artifact_sha256": {"parse_queue": sha256(queue_data), "job_ledger": sha256(ledger_data)},
    }
    previous_summary_key = f"runs/{previous_run_id}/summary.json" if previous_run_id else None
    previous_summary = (store.read_json(previous_summary_key)
                        if previous_summary_key and store.exists(previous_summary_key) else None)
    summary["quality"] = evaluate(summary, previous_summary)
    store.write_json(summary_key, summary, create_only=False)
    store.write_json(f"runs/{run_id}/report.json", {
        "run_id": run_id, "level": summary["quality"]["level"],
        "line": f"{summary['quality']['level'].upper()} {run_id}: state only; {reasons(summary['quality'])}"},
        create_only=False)   # publish replaces this with the full line
    if summary["quality"]["status"] == "degraded" and not (accept or accepted(run_id)):
        raise StateDegraded(_degraded_message(run_id, summary))
    return _promote(store, run_id, summary)


def _degraded_message(run_id: str, summary: dict) -> str:
    return (f"{run_id} is red and the ledger was not moved ({reasons(summary['quality'])}). Review "
            f"runs/{run_id}/summary.json, then set CAREERGRAPH_ACCEPT_DEGRADED={run_id} to accept it.")


def _promote(store: ObjectStore, run_id: str, summary: dict) -> dict:
    # Last: tomorrow's run compares with this ledger only once everything above exists.
    store.compare_and_swap_json(POINTER, {"run_id": run_id, "ledger_key": summary["ledger_key"]},
                                store.generation(POINTER))
    return summary
