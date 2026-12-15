"""Check job postings you found yourself against your resume, on demand.

    python -m job_tracker.careergraph_check --input urls.txt [--dry-run]

The input holds job links (one or more per line, or separated by spaces or commas) and,
optionally, pasted job descriptions: a block that starts with a line "=== Title | Company"
and runs until the next "===" line or the end. Paste a description when a site cannot be
read (LinkedIn usually cannot).

Each posting goes through the same CareerGraph steps as the daily search: line classifier ->
LLM selection -> parser v6 -> level -> matcher -> recommender. Unlike the daily search there
is no role or level filter: a senior or out-of-scope posting is still checked, and the email
says what it requires.

Links are read from the ATS APIs when the host is Greenhouse, Lever, Ashby, SmartRecruiters
or Workday; any other page is read from its schema.org JobPosting data, or from the page
text as a last resort. LinkedIn job pages are tried through their public guest view.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import careergraph_search as cg

JD_PARSER = cg.CG / "src" / "jd-parser"
if str(JD_PARSER) not in sys.path:
    sys.path.insert(0, str(JD_PARSER))

ROLE_FAMILIES = ("DS", "MLE", "DE", "DA")
LEVELS = ("intern", "campus", "new_grad")
URL = re.compile(r"https?://[^\s,<>\"')]+")
PASTE = re.compile(r"(?m)^===\s*(.*)$")


# ---------------------------------------------------------------- input

def read_input(text: str) -> tuple[list[str], list[dict]]:
    """(links, pasted postings). Pasted blocks start with '=== Title | Company'."""
    parts = PASTE.split(text)
    head, blocks = parts[0], parts[1:]
    pasted = []
    for header, body in zip(blocks[0::2], blocks[1::2]):
        title, _, company = header.partition("|")
        body = body.strip("\n")
        if body.strip():
            pasted.append({"title": title.strip() or "Untitled posting", "company": company.strip() or "Unknown",
                           "location": None, "text": body.strip(), "ats": "html", "source_job_id": "",
                           "url": ""})
    links = list(dict.fromkeys(m.group(0).rstrip(".;") for m in URL.finditer(head)))
    return links, pasted


# ---------------------------------------------------------------- reading a link

def _get(url: str, **kw):
    from careergraph_jobs.collect import _session
    response = _session().get(url, timeout=30, **kw)
    response.raise_for_status()
    return response


def _posting(title, company, location, text, ats, source_job_id, url) -> dict:
    from careergraph_jobs.collect import to_text
    text = to_text(text) if "<" in (text or "") else (text or "").strip()
    return {"title": (title or "").strip() or "Untitled posting", "company": (company or "").strip() or "Unknown",
            "location": location or None, "text": text, "ats": ats, "source_job_id": str(source_job_id or ""),
            "url": url}


def _greenhouse(board: str, job: str, url: str) -> dict:
    from careergraph_jobs.collect import fetch
    d = fetch("GET", f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job}")
    return _posting(d.get("title"), d.get("company_name") or board, (d.get("location") or {}).get("name"),
                    html.unescape(d.get("content") or ""), "greenhouse", job, url)


def _lever(company: str, job: str, url: str) -> dict:
    from careergraph_jobs.collect import fetch, to_text
    d = fetch("GET", f"https://api.lever.co/v0/postings/{company}/{job}")
    parts = [d.get("descriptionPlain") or ""]
    parts += [x.get("text", "") + "\n" + to_text(x.get("content")) for x in d.get("lists") or []]
    parts.append(d.get("additionalPlain") or "")
    return _posting(d.get("text"), company, (d.get("categories") or {}).get("location"),
                    "\n".join(parts), "lever", job, url)


def _ashby(org: str, job: str, url: str) -> dict:
    from careergraph_jobs.collect import fetch
    d = fetch("GET", f"https://api.ashbyhq.com/posting-api/job-board/{org}")
    for j in d.get("jobs") or []:
        if j.get("id") == job:
            return _posting(j.get("title"), org, j.get("location"), j.get("descriptionHtml") or "",
                            "ashby", job, url)
    raise LookupError("posting not on the Ashby board (closed?)")


def _smartrecruiters(company: str, job: str, url: str) -> dict:
    from careergraph_jobs.collect import fetch, to_text
    d = fetch("GET", f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{job}")
    loc = d.get("location") or {}
    sections = ((d.get("jobAd") or {}).get("sections") or {}).values()
    text = "\n".join(x.get("title", "") + "\n" + to_text(x.get("text")) for x in sections)
    return _posting(d.get("name"), (d.get("company") or {}).get("name") or company,
                    ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x),
                    text, "smartrecruiters", job, url)


def _workday(host: str, path: str, url: str) -> dict:
    from careergraph_jobs.collect import fetch
    parts = [p for p in path.split("/") if p]
    if parts and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):        # optional language segment
        parts = parts[1:]
    if "job" not in parts or parts.index("job") == 0:
        raise LookupError("not a Workday job link")
    site, rest = parts[0], "/".join(parts[parts.index("job"):])
    tenant = host.split(".")[0]
    d = fetch("GET", f"https://{host}/wday/cxs/{tenant}/{site}/{rest}")["jobPostingInfo"]
    return _posting(d.get("title"), tenant, d.get("location"), d.get("jobDescription") or "",
                    "workday", d.get("jobReqId") or rest, url)


def _oracle(host: str, site: str, job: str, url: str) -> dict:
    """Oracle Recruiting Cloud (e.g. jpmc.fa.oraclecloud.com): public requisition details API."""
    from careergraph_jobs.collect import fetch
    d = fetch("GET", f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails",
              params={"expand": "all", "onlyData": "true", "finder": f'ById;Id="{job}",siteNumber={site}'})
    items = d.get("items") or []
    if not items:
        raise LookupError("requisition not found (closed?)")
    r = items[0]
    text = "\n".join(r.get(k) or "" for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                              "ExternalQualificationsStr", "CorporateDescriptionStr"))
    return _posting(r.get("Title"), host.split(".")[0], r.get("PrimaryLocation"), text, "oracle_hcm", job, url)


def _eightfold(host: str, job: str, domain: str, url: str) -> dict:
    """Eightfold career sites (PayPal, Qualcomm, ...): the site's own job API."""
    from careergraph_jobs.collect import fetch
    d = fetch("GET", f"https://{host}/api/apply/v2/jobs/{job}", params={"domain": domain})
    places = d.get("locations") or [d.get("location")]
    return _posting(d.get("name"), domain.split(".")[0], " | ".join(p for p in places if p),
                    d.get("job_description") or "", "html", job, url)


def _json_ld(page: str) -> dict | None:
    for raw in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page):
        try:
            data = json.loads(raw.strip())
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if item.get("@type") == "JobPosting" or "JobPosting" in (item.get("@type") or []):
                    return item
                stack.extend(item.get("@graph") or [])
            elif isinstance(item, list):
                stack.extend(item)
    return None


def _place(item: dict) -> str | None:
    places = item.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    names = []
    for p in places:
        a = (p or {}).get("address") or {}
        if isinstance(a, dict):
            names.append(", ".join(x for x in (a.get("addressLocality"), a.get("addressRegion")) if x))
    return " | ".join(n for n in names if n) or None


def _linkedin(job: str, url: str) -> dict:
    page = _get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job}").text
    body = re.search(r'(?is)<div[^>]*show-more-less-html__markup[^>]*>(.*?)</div>', page)
    if not body:
        raise LookupError("LinkedIn did not return the description; paste it instead")
    title = re.search(r'(?is)<h2[^>]*top-card-layout__title[^>]*>(.*?)</h2>', page)
    company = re.search(r'(?is)topcard__org-name-link[^>]*>(.*?)</a>', page)
    place = re.search(r'(?is)topcard__flavor--bullet[^>]*>(.*?)</span>', page)
    clean = lambda m: html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else None
    return _posting(clean(title), clean(company), clean(place), body.group(1), "html", job, url)


def _generic(url: str, shown_url: str | None = None) -> dict:
    page = _get(url).text
    url = shown_url or url
    item = _json_ld(page)
    if item and item.get("description"):
        org = item.get("hiringOrganization") or {}
        return _posting(item.get("title"), org.get("name") if isinstance(org, dict) else org, _place(item),
                        html.unescape(item["description"]), "html", "", url)
    body = re.sub(r"(?is)<(script|style|nav|header|footer|noscript)[^>]*>.*?</\1>", "", page)
    title = re.search(r'(?is)<meta[^>]+property="og:title"[^>]+content="([^"]+)"', page) \
        or re.search(r"(?is)<title>(.*?)</title>", page)
    posting = _posting(html.unescape(title.group(1)) if title else None, urlsplit(url).hostname, None,
                       body, "html", "", url)
    if len(posting["text"]) < 400:
        raise LookupError("page has too little text (rendered by JavaScript?); paste the description")
    return posting


def read_link(url: str) -> dict:
    """One posting from a link: the ATS API when the host is known, else the page itself."""
    parts = urlsplit(url)
    host, path = (parts.hostname or "").lower(), parts.path
    segments = [s for s in path.split("/") if s]
    query = parse_qs(parts.query)
    if host.endswith("greenhouse.io") and "jobs" in segments:
        i = segments.index("jobs")
        return _greenhouse(segments[i - 1] if i else query.get("for", [""])[0], segments[i + 1], url)
    if host.endswith("greenhouse.io") and "for" in query and "token" in query:
        return _greenhouse(query["for"][0], query["token"][0], url)
    if host == "jobs.lever.co" and len(segments) >= 2:
        return _lever(segments[0], segments[1], url)
    if host == "jobs.ashbyhq.com" and len(segments) >= 2:
        return _ashby(segments[0], segments[1], url)
    if host == "jobs.smartrecruiters.com" and len(segments) >= 2:
        return _smartrecruiters(segments[0], segments[1].split("-")[0], url)
    if host.endswith("myworkdayjobs.com"):
        return _workday(host, path, url)
    if host.endswith("oraclecloud.com"):
        m = re.search(r"/sites/([^/]+)/(?:job|jobs/preview)/(\d+)", path)
        if m:
            return _oracle(host, m.group(1), m.group(2), url)
    if "eightfold.ai" in host or "pid" in query or re.search(r"/careers/job/\d+", path):
        job = query.get("pid", [None])[0] or next((m.group(1) for m in [re.search(r"/careers/job/(\d+)", path)] if m), None)
        if job:
            domain = query.get("domain", [None])[0] or host.split(".")[0] + ".com"
            if "eightfold.ai" not in host and "domain" not in query:
                domain = ".".join(host.split(".")[-2:])
            return _eightfold(host, job, domain, url)
    if host.endswith("icims.com") and "/jobs/" in path:
        base = url.split("?")[0].rstrip("/")
        return _generic(base + ("" if base.endswith("/job") else "/job") + "?in_iframe=1", url)
    if host.endswith("linkedin.com"):
        job = query.get("currentJobId", [None])[0] or next(
            (m.group(1) for m in [re.search(r"(\d{6,})", path)] if m), None)
        if job:
            return _linkedin(job, url)
    return _generic(url)


# ---------------------------------------------------------------- parsing one posting

def make_ask(model: str, effort: str | None, tries: int = 2):
    """messages -> dict, with the same request settings as the pipeline's parse worker."""
    from llm_client import _create_with_backoff, chat_client, parse_json

    def ask(messages):
        extra = {"reasoning_effort": effort} if effort else {}
        for _ in range(tries):
            response = _create_with_backoff(chat_client(timeout=180), model=model, messages=messages,
                                            temperature=0, max_tokens=int(os.getenv("LLM_MAX_TOKENS", "8192")),
                                            **extra)
            try:
                value = parse_json(response.choices[0].message.content or "")
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
        raise ValueError("LLM reply was not a JSON object")
    return ask


def to_job(posting: dict, day: str) -> dict:
    from careergraph_jobs.collect import jd_hash
    from careergraph_jobs.contract import careergraph_role
    key = posting["url"] or posting["title"] + "|" + posting["company"] + "|" + posting["text"][:500]
    return {"job_id": "manual_" + hashlib.sha256(key.encode()).hexdigest()[:20],
            "snapshot_id": f"snap_{day}_manual",
            "source": {"ats": posting["ats"], "source_job_id": posting["source_job_id"] or "manual",
                       "source_listing_id": None, "url": posting["url"] or "(pasted)"},
            "company": posting["company"], "title": posting["title"], "location": posting["location"],
            "role_family": careergraph_role(posting["title"]) or "DS", "level": "new_grad",
            "first_seen_at": None, "posted_at": None, "description_text": posting["text"],
            "content_hash": jd_hash(posting["title"], posting["text"])}


def parse(job: dict, store) -> tuple[dict, dict]:
    """(jd_requirements row, level) for one posting."""
    import v6_pipeline
    from careergraph_jobs.classifier import ClassifierClient
    from careergraph_jobs.dedupe import dedupe_skills
    from careergraph_jobs.parse_level import infer_level
    from models import Job

    scored = ClassifierClient(store, cg.env("CAREERGRAPH_CLASSIFIER_URL")).classify(job["description_text"])
    model = cg.env("OPENAI_MODEL")
    out = v6_pipeline.run(job, scored.predictions, make_ask(model, v6_pipeline.SELECT_EFFORT),
                          make_ask(model, v6_pipeline.PARSER_EFFORT))
    jdreq = out["jdreq"]
    level = infer_level(job["title"], jdreq)
    job["level"] = level["level"] or "new_grad"
    Job.model_validate(job)
    row, _ = dedupe_skills(jdreq.model_dump())
    return row, level


# ---------------------------------------------------------------- run

def scope_note(job: dict, level: dict) -> str | None:
    if not level["recommendation_eligible"]:
        years = level.get("required_min_years")
        return f"Asks for {years:g}+ years of experience (above entry level)" if years else "Above entry level"
    return None


def check(text: str, dry_run: bool) -> int:
    links, pasted = read_input(text)
    if not links and not pasted:
        raise SystemExit("No links or pasted descriptions found")
    st = cg.store()
    day = datetime.now(cg.TIMEZONE).date().isoformat()
    jobs, rows, notes, failed = {}, [], {}, []
    postings = []
    for url in links:
        try:
            postings.append(read_link(url))
        except Exception as exc:              # one bad link must not stop the others
            failed.append(f"{url}\n  could not read: {type(exc).__name__}: {str(exc)[:160]}")
    postings += pasted
    for posting in postings:
        label = posting["url"] or f"{posting['title']} | {posting['company']} (pasted)"
        if len(posting["text"]) < 200:
            failed.append(f"{label}\n  description too short to check; paste it instead")
            continue
        job = to_job(posting, day)
        try:
            row, level = parse(job, st)
        except Exception as exc:
            failed.append(f"{label}\n  could not parse: {type(exc).__name__}: {str(exc)[:160]}")
            continue
        jobs[job["job_id"]] = job
        rows.append(row)
        note = scope_note(job, level)
        if note:
            notes[job["job_id"]] = note
        print(f"parsed {job['company']} | {job['title']}: {len(row['requirements'])} requirements", flush=True)

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        heading = f"CareerGraph check, {day}: {len(jobs)} of {len(links) + len(pasted)} postings checked"
        if jobs:
            release = {"jobs": folder / "jobs.json", "jds": folder / "jd_requirements.jsonl"}
            release["jobs"].write_text(json.dumps(list(jobs.values()), ensure_ascii=False), encoding="utf-8")
            release["jds"].write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                                      encoding="utf-8")
            profile = cg.resume_profile(st, folder)
            report = cg.match(list(jobs), release, profile, folder,
                              preferences={"role_families": list(ROLE_FAMILIES), "levels": list(LEVELS)})
            for entry in report["jobs"]:
                if entry["job_id"] in notes:
                    entry.setdefault("notes", []).insert(0, {"type": "scope", "text": notes[entry["job_id"]]})
            body = cg.render(report, jobs, heading, None)
        else:
            body = heading + "\n"
        if failed:
            body += "\n== Not checked\n\n" + "\n".join(f"- {f}" for f in failed) + "\n"
    print(body)
    if not dry_run:
        cg.send(f"CareerGraph check: {len(jobs)} postings ({day})", body)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", type=Path, help="file with links and pasted descriptions (default: stdin)")
    ap.add_argument("--dry-run", action="store_true", help="print the email instead of sending it")
    args = ap.parse_args()
    text = args.input.read_text(encoding="utf-8") if args.input else sys.stdin.read()
    return check(text, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
