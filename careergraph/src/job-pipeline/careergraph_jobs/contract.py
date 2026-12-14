"""Tracker handoff and exact-text versioning. JD text is never rewritten."""

from __future__ import annotations

import hashlib
import json
import re


ATS_NAMES = {
    "greenhouse", "greenhouse_html", "lever", "ashby", "workday", "oracle_hcm", "icims_jibe",
    "smartrecruiters", "phenom_html", "html",
}


def sha256(value: bytes | str) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def stable_id(row: dict) -> str:
    company = str(row["company"]).strip()
    source = str(row.get("source_ats") or row.get("provider") or "html").strip().lower()
    source_job_id = str(row.get("source_job_id") or row.get("requisition_id") or row.get("source_listing_id") or "").strip()
    if not company or not source_job_id:
        raise ValueError("Tracker row has no stable company and source job ID")
    return "job_" + sha256(json.dumps([company.casefold(), source, source_job_id], ensure_ascii=False))[:20]


def careergraph_role(title: str) -> str | None:
    title = title.casefold()
    if re.search(r"machine learning|\bml engineer|\bai engineer", title):
        return "MLE"
    if re.search(r"data engineer|analytics engineer", title):
        return "DE"
    if re.search(r"data scientist|applied scientist", title):
        return "DS"
    if re.search(r"data analyst|business intelligence|\bbi analyst", title):
        return "DA"
    return None


def careergraph_level(title: str) -> str | None:
    title = title.casefold()
    if re.search(r"intern|internship|co-?op", title):
        return "intern"
    if re.search(r"new grad|new graduate|recent graduate|early career|entry.level", title):
        return "new_grad"
    if re.search(r"campus|university graduate", title):
        return "campus"
    return None


def adapt(row: dict, snapshot_id: str) -> dict:
    """Map metadata to CareerGraph while retaining the exact source description."""
    description = row.get("description")
    if not isinstance(description, str):
        raise ValueError("Tracker description must be a string")
    title = str(row["title"])
    status = str(row.get("status", "OPEN")).upper()
    if status not in {"OPEN", "CLOSED"}:
        raise ValueError(f"Unsupported tracker status: {status}")
    ats = str(row.get("source_ats") or row.get("provider") or "html").lower()
    if ats not in ATS_NAMES:
        ats = "html"
    source_job_id = str(row.get("source_job_id") or row.get("requisition_id") or row.get("source_listing_id") or "")
    if not source_job_id:
        raise ValueError("Missing source job ID")
    metadata = {"title": title, "location": row.get("location"), "status": status,
                "role_family": row.get("role_family") or careergraph_role(title),
                "level": row.get("level") or careergraph_level(title),
                "official_url": row["official_url"]}
    if metadata["role_family"] not in {None, "DA", "DS", "MLE", "DE"}:
        raise ValueError("Invalid role_family")
    if metadata["level"] not in {None, "intern", "campus", "new_grad"}:
        raise ValueError("Invalid level")
    return {
        "job_id": stable_id(row), "snapshot_id": snapshot_id,
        "source": {"ats": ats, "source_job_id": source_job_id,
                   "source_listing_id": row.get("source_listing_id"), "url": row["official_url"]},
        "company": row["company"], "title": title, "location": row.get("location"),
        "role_family": metadata["role_family"], "level": metadata["level"],
        "first_seen_at": row.get("first_seen_at"), "posted_at": row.get("official_created_at"),
        "description_text": description, "content_hash": "sha256:" + sha256(description),
        "metadata_hash": sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False)),
        "source_status": status,
    }


def diff(previous: dict[str, dict], current: dict[str, dict], *, successful_companies: set[str]) -> list[dict]:
    changes = []
    for job_id, job in sorted(current.items()):
        old = previous.get(job_id)
        if old is None:
            action = "new"
        elif old["source_status"] == "CLOSED" and job["source_status"] == "OPEN":
            action = "reopened"
        elif old["source_status"] == "OPEN" and job["source_status"] == "CLOSED":
            action = "closed" if job["company"] in successful_companies else "source_unverified"
        elif old["content_hash"] != job["content_hash"]:
            action = "jd_changed"
        elif old["metadata_hash"] != job["metadata_hash"]:
            action = "metadata_changed"
        else:
            action = "unchanged"
        changes.append({"job_id": job_id, "action": action, "jd_hash": job["content_hash"]})
    for job_id, old in sorted(previous.items()):
        if job_id not in current:
            action = "closed" if old["company"] in successful_companies else "source_unverified"
            changes.append({"job_id": job_id, "action": action, "jd_hash": old["content_hash"]})
    return changes
