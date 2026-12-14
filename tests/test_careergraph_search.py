import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("pydantic")

from job_tracker import careergraph_search as cg  # noqa: E402


def test_run_ids_sort_after_setup_on_the_same_day():
    noon_utc = datetime(2026, 12, 14, 17, 0, tzinfo=timezone.utc)   # 12:00 in New York
    setup, morning, afternoon = (cg.run_id_for(s, noon_utc) for s in ("setup", "morning", "afternoon"))
    assert setup == "run_2026-12-14_00setup"
    assert setup < morning < afternoon


def _store(tmp_path: Path):
    from careergraph_jobs.storage import ObjectStore
    return ObjectStore(str(tmp_path))


def test_new_jobs_are_new_or_changed_and_unsent(tmp_path):
    st = _store(tmp_path)
    rows = [{"job_id": "a", "lifecycle_status": "open", "change": "new"},
            {"job_id": "b", "lifecycle_status": "open", "change": "changed"},
            {"job_id": "c", "lifecycle_status": "open", "change": "changed"},
            {"job_id": "d", "lifecycle_status": "open", "change": "unchanged"},
            {"job_id": "e", "lifecycle_status": "missing", "change": "new"},
            {"job_id": "f", "lifecycle_status": "open", "change": "new", "title": "Data\u2028Scientist"}]
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    assert "\u2028" in text  # JD text can hold Unicode line separators inside a JSON string
    st.write_bytes("runs/r/parse_queue.jsonl", text.encode())
    st.write_json("runs/r/summary.json", {"parse_queue_key": "runs/r/parse_queue.jsonl"})
    assert cg.new_job_ids(st, "r", sent={"c": {}}) == {"a", "b", "f"}


def test_email_groups_by_action():
    job = {"company": "Acme", "title": "Data Scientist", "location": "Boston, MA", "level": "new_grad",
           "source": {"url": "https://example.com/1"}}
    report = {"jobs": [{"job_id": "j2", "action": "build", "match_score": 0.3, "required_coverage": 0.2,
                        "eligibility": "met", "notes": [{"type": "build", "text": "SQL: missing"}]},
                       {"job_id": "j1", "action": "apply", "match_score": 0.9, "required_coverage": 1.0,
                        "eligibility": "met", "notes": []}],
              "show_on_resume": [], "to_build": [{"name": "SQL", "jobs": [{"job_id": "j2"}]}]}
    body = cg.render(report, {"j1": job, "j2": job}, "Heading", "GREEN run")
    assert body.index("== Apply (1)") < body.index("== Build experience first (1)")
    assert "match 90%" in body and "https://example.com/1" in body and "- SQL (1 jobs)" in body
