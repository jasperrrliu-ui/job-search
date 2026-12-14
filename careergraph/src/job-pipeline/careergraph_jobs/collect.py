"""Step 1 of the daily pipeline: poll every company's careers API, keep our jobs, fetch their JDs.

Five applicant-tracking systems (ATS) are supported. Greenhouse, Ashby and Lever return
the JD with the listing; SmartRecruiters and Workday need one more request per job, so
those requests are made only for jobs that pass the quick filter.

Quick filter (title and location only, before any JD request):
  * role: DA / DS / MLE / DE from the title (``role_of``)
  * not senior: no senior / staff / lead / manager ... and no level numbers like III or L5
  * in the US: at least one of the job's locations is in the US (unknown is dropped)
  * posted within the last year (when the ATS gives a date)
A job is kept only when its JD has at least ``MIN_JD_CHARS`` characters.

Output, under ``daily/<run_id>/``:
  * ``jobs.jsonl``      one row per kept job, with the raw JD text and its fingerprint
  * ``companies.json``  one status per career page: ok / empty / partial / failed
  * ``summary.json``    counts; written last, so its presence means the step finished

``job_id`` = provider + company token + the ATS's own job ID (never the company name,
which the ATS may rewrite). ``jd_hash`` is a fingerprint of the normalized title + JD:
formatting-only edits keep it, real edits change it (decision C2).
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .storage import ObjectStore, jsonl

COLLECT_VERSION = "collect-v1"
# Workday is off by default: 6% of jobs (39 of 652 on 2026-12-11), 20% of its companies hit
# HTTP 429 from GCP, and its search-only listing can miss open jobs, which would close them
# on the wrong day. Turn it on with CAREERGRAPH_PROVIDERS or --providers.
DEFAULT_PROVIDERS = ("greenhouse", "ashby", "lever", "smartrecruiters")
COMPANIES = Path(__file__).resolve().parents[3] / "data" / "companies.json"
MIN_JD_CHARS = 300
USER_AGENT = "careergraph-course-project/0.1"

# ---------------------------------------------------------------- requests

_local = threading.local()


def _session():
    import requests

    if not hasattr(_local, "session"):
        _local.session = requests.Session()
        _local.session.headers["User-Agent"] = USER_AGENT
    return _local.session


def fetch(method: str, url: str, **kw):
    """Up to 3 tries. 429 and 5xx wait (5 s, then 10 s; Retry-After up to 60 s); other 4xx fail at once."""
    import requests

    error = "no response"
    for attempt in range(3):
        status, response = None, None
        try:
            response = _session().request(method, url, timeout=30, **kw)
            status = response.status_code
        except requests.RequestException as exc:
            error = type(exc).__name__
        if status == 200:
            return response.json()
        if status is not None:
            error = f"HTTP {status}"
            if status != 429 and status < 500:
                break
        if attempt < 2:
            wait = 5 * 2 ** attempt
            if status == 429:
                after = response.headers.get("Retry-After", "")
                wait = min(60, max(wait, int(after) if after.isdigit() else 0))
            time.sleep(wait)
    raise RuntimeError(error)


# ---------------------------------------------------------------- text and fingerprints

def to_text(value: str | None) -> str:
    """HTML to plain text, keeping line breaks and turning list items into '- ' lines."""
    s = html.unescape(value or "")
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|ul|ol|h\d)>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t\xa0]+", " ", s)).strip()


def normalize(text: str) -> str:
    """Text used only for the fingerprint: case, quotes, dashes, bullets and spacing do not count."""
    s = unicodedata.normalize("NFKC", html.unescape(text)).lower()
    s = s.translate(str.maketrans("‘’“”‐‑‒–—", "''\"\"-----"))
    return re.sub(r"\s+", " ", re.sub(r"(?m)^\s*[-*•▪●◦·]\s*", "", s)).strip()


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def jd_hash(title: str, text: str) -> str:
    return sha(normalize(title + "\n" + text))


def company_code(company: dict) -> str:
    if company["provider"] == "workday":
        return f"workday:{company['host']}/{company['tenant']}/{company['site']}"
    return f"{company['provider']}:{company['token']}"


def job_id(company: dict, source_job_id: str) -> str:
    return "job_" + sha(f"{company_code(company)}:{source_job_id}")[:20]


# ---------------------------------------------------------------- the five ATS

def _job(id, title, locations, url, posted=None, country=None, jd=None, path=None):
    return dict(id=str(id), title=(title or "").strip(), locations=[x for x in locations if x], url=url,
                posted=str(posted)[:10] if posted else None, country=country, jd=jd, path=path)


def list_greenhouse(c):
    d = fetch("GET", f"https://boards-api.greenhouse.io/v1/boards/{c['token']}/jobs?content=true")
    return [_job(j["id"], j["title"], [(j.get("location") or {}).get("name")], j["absolute_url"],
                 j.get("first_published"), jd=to_text(j.get("content"))) for j in d["jobs"]]


def list_ashby(c):
    d = fetch("GET", f"https://api.ashbyhq.com/posting-api/job-board/{c['token']}")
    return [_job(j["id"], j["title"],
                 [j.get("location")] + [x.get("location") for x in j.get("secondaryLocations") or []],
                 j["jobUrl"], j.get("publishedAt"), jd=to_text(j.get("descriptionHtml"))) for j in d["jobs"]]


def list_lever(c):
    d = fetch("GET", f"https://api.lever.co/v0/postings/{c['token']}?mode=json")
    out = []
    for j in d:
        cat = j.get("categories") or {}
        posted = (datetime.fromtimestamp(j["createdAt"] / 1000, tz=timezone.utc).date()
                  if j.get("createdAt") else None)
        # The requirement lists live in "lists"; the old tracker missed them.
        parts = [j.get("descriptionPlain") or ""]
        parts += [x.get("text", "") + "\n" + to_text(x.get("content")) for x in j.get("lists") or []]
        parts.append(j.get("additionalPlain") or "")
        out.append(_job(j["id"], j["text"], cat.get("allLocations") or [cat.get("location")],
                        j["hostedUrl"], posted, jd="\n".join(parts).strip()))
    return out


def list_smartrecruiters(c):
    out, offset = [], 0
    while True:
        d = fetch("GET", f"https://api.smartrecruiters.com/v1/companies/{c['token']}/postings",
                  params={"limit": 100, "offset": offset})
        for j in d["content"]:
            loc = j.get("location") or {}
            place = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
            out.append(_job(j["id"], j["name"], [place],
                            f"https://jobs.smartrecruiters.com/{c['token']}/{j['id']}",
                            j.get("releasedDate"), country=loc.get("country")))
        offset += len(d["content"])
        if not d["content"] or offset >= d["totalFound"]:
            return out


def jd_smartrecruiters(c, j):
    d = fetch("GET", f"https://api.smartrecruiters.com/v1/companies/{c['token']}/postings/{j['id']}")
    sections = ((d.get("jobAd") or {}).get("sections") or {}).values()
    j["jd"] = "\n".join(x.get("title", "") + "\n" + to_text(x.get("text")) for x in sections)


# Workday can only be searched. Four terms, up to 10 pages of 20 each, 1 s pause per request.
WORKDAY_TERMS = ["data scientist", "data engineer", "data analyst", "machine learning"]
WORKDAY_MAX_PAGES = 10
WORKDAY_PAUSE = 1.0


def list_workday(c):
    api = f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}"
    found, errors = {}, []
    for term in WORKDAY_TERMS:
        try:
            total = None
            for page in range(WORKDAY_MAX_PAGES):
                d = fetch("POST", api + "/jobs", json={"appliedFacets": {}, "limit": 20,
                                                       "offset": page * 20, "searchText": term})
                time.sleep(WORKDAY_PAUSE)
                rows = d.get("jobPostings") or []
                total = d.get("total") if total is None else total     # only page 1 has a reliable total
                for r in rows:
                    if r.get("title") and r.get("externalPath"):
                        p = r["externalPath"]
                        found[p] = _job(p, r["title"], [r.get("locationsText")],
                                        f"https://{c['host']}/{c['site']}{p}", path=p)
                if len(rows) < 20 or (page + 1) * 20 >= (total or 0):
                    break
        except RuntimeError as exc:
            errors.append(f"{term}: {exc}")
            if "429" in str(exc):
                break                       # rate-limited: stop knocking on this company's door
    if errors and not found:
        raise RuntimeError(errors[0])
    return list(found.values()), errors


def jd_workday(c, j):
    d = fetch("GET", f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}{j['path']}")["jobPostingInfo"]
    time.sleep(WORKDAY_PAUSE)
    j["jd"] = to_text(d.get("jobDescription"))
    j["posted"] = d.get("startDate")
    j["locations"] = [x for x in [d.get("location")] + (d.get("additionalLocations") or []) if x] or j["locations"]
    j["country"] = (d.get("country") or {}).get("descriptor")


LIST = dict(greenhouse=list_greenhouse, ashby=list_ashby, lever=list_lever,
            smartrecruiters=list_smartrecruiters, workday=list_workday)
JD = dict(smartrecruiters=jd_smartrecruiters, workday=jd_workday)

# ---------------------------------------------------------------- quick filter

SENIOR = re.compile(r"\b(senior|sr|staff|principal|lead|manager|director|head|vp|vice president|architect|supervisor)\b", re.I)
TOO_SENIOR = re.compile(r"\b(iii|iv|v|[3-9]|l[4-9]|distinguished|fellow|expert|president|mgr)\b", re.I)
INTERN = re.compile(r"\b(intern|interns|internship|co-?op)\b", re.I)
ROLE = [
    ("MLE", re.compile(r"\b(machine learning|ml)\s+engineer", re.I)),
    ("DE", re.compile(r"\bdata\s+engineer", re.I)),
    ("DS", re.compile(r"\bdata\s+scien(tist|ce)", re.I)),
    ("DA", re.compile(r"\bdata\s+(analyst|analytics)", re.I)),
]
# Intern titles the main patterns miss, e.g. "Machine Learning Intern", "Data & Analytics Intern".
ROLE_INTERN = [
    ("MLE", re.compile(r"\b(machine learning|ml)\b", re.I)),
    ("DA", re.compile(r"\bdata\s*(&|and)\s*analytics\b", re.I)),
]
NOT_OURS = re.compile(r"\b(research|researcher|scientist|software|hardware|compilers?|firmware)\b", re.I)


def role_of(title: str) -> str | None:
    for name, pattern in ROLE:
        if pattern.search(title):
            return name
    if INTERN.search(title) and not NOT_OURS.search(title):
        for name, pattern in ROLE_INTERN:
            if pattern.search(title):
                return name
    return None


def too_senior(title: str) -> bool:
    return bool(SENIOR.search(title) or TOO_SENIOR.search(title))


STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
          "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC").split()
US_WORD = re.compile(r"\b(united states( of america)?|usa|u\.s\.a?|us|puerto rico)\b", re.I)
US_STATE = re.compile(r"(^|[,\s\-(/])(" + "|".join(STATES) + r")\b(?!\w)")
US_NAME = re.compile(r"\b(alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new (hampshire|jersey|mexico|york)|nyc|north carolina|ohio|oklahoma|oregon|pennsylvania|rhode island|tennessee|texas|utah|vermont|virginia|washington|wisconsin|wyoming|san francisco|sf|bay area|seattle|boston|chicago|austin|dallas|houston|denver|atlanta|los angeles|palo alto|mountain view|menlo park|sunnyvale|san mateo|foster city|redwood city|san diego|philadelphia|pittsburgh|miami|phoenix|detroit|nashville|charlotte|brooklyn|cambridge, ma|cupertino|bellevue|santa clara|lehi)\b", re.I)
NON_US = re.compile(r"\b(canada|toronto|vancouver|montreal|ottawa|uk|united kingdom|england|london|ireland|dublin|germany|berlin|munich|france|paris|spain|madrid|barcelona|italy|milan|netherlands|amsterdam|sweden|stockholm|poland|warsaw|krakow|portugal|lisbon|switzerland|zurich|czech|prague|serbia|belgrade|hungary|budapest|romania|bucharest|greece|athens|austria|vienna|norway|denmark|finland|israel|tel aviv|turkey|uae|dubai|qatar|india|bengaluru|bangalore|hyderabad|chennai|pune|mumbai|gurgaon|gurugram|noida|delhi|china|beijing|shanghai|shenzhen|hong kong|taiwan|taipei|japan|tokyo|korea|seoul|singapore|malaysia|penang|vietnam|indonesia|jakarta|philippines|manila|thailand|australia|sydney|melbourne|new zealand|brazil|sao paulo|são paulo|mexico city|guadalajara|monterrey|mexico|argentina|buenos aires|colombia|bogota|chile|santiago|costa rica|emea|apac|latam|europe)\b", re.I)


def place_in_us(place: str) -> bool | None:
    """True = in the US, False = not, None = cannot tell (e.g. "Remote")."""
    if US_WORD.search(place):
        return True
    if NON_US.search(re.sub(r"new mexico|dublin, (ca|oh)", "", place, flags=re.I)):
        return False
    if US_STATE.search(place) or US_NAME.search(place):
        return True
    return None


def job_in_us(j: dict) -> bool | None:
    if j.get("country"):
        one = j["country"].strip().lower()
        if one in ("us", "usa", "united states", "united states of america"):
            return True
        if not j["locations"] or len(j["locations"]) == 1:
            return False
    parts = [p for loc in j["locations"] for p in re.split(r"[;|]", loc)]
    seen = [place_in_us(p) for p in parts if p.strip()]
    if True in seen:
        return True
    return False if seen and None not in seen else None


# ---------------------------------------------------------------- one company

def collect_company(c: dict, today: date) -> tuple[dict, list[dict], Counter]:
    """(status, kept job rows, filter funnel) for one career page. Never raises."""
    code = company_code(c)
    funnel = Counter()
    status = {"code": code, "name": c["name"], "provider": c["provider"], "status": "ok",
              "listed": 0, "kept": 0, "errors": []}
    kept = []
    one_year_ago = (today - timedelta(days=365)).isoformat()
    try:
        listed = LIST[c["provider"]](c)
        if c["provider"] == "workday":
            listed, partial = listed
            if partial:
                status["status"], status["errors"] = "partial", partial[:5]
        status["listed"] = len(listed)
        if not listed and status["status"] == "ok":
            status["status"] = "empty"
        for j in listed:
            funnel["listed"] += 1
            role = role_of(j["title"])
            if not role:
                continue
            funnel["role"] += 1
            if too_senior(j["title"]):
                continue
            funnel["not_senior"] += 1
            if job_in_us(j) is not True or (j["posted"] and j["posted"] < one_year_ago):
                continue
            funnel["us_recent"] += 1
            if c["provider"] in JD:
                try:
                    JD[c["provider"]](c, j)
                except RuntimeError as exc:
                    status["errors"].append(f"jd {j['id']}: {exc}"[:200])
                    funnel["jd_failed"] += 1
                    continue
                if job_in_us(j) is False:      # the detail page can reveal a non-US location
                    continue
            text = (j["jd"] or "").strip()
            if len(text) < MIN_JD_CHARS:
                funnel["jd_too_short"] += 1
                continue
            funnel["kept"] += 1
            kept.append({
                "job_id": job_id(c, j["id"]), "company": c["name"], "company_code": code,
                "provider": c["provider"], "source_job_id": j["id"], "title": j["title"],
                "role_family": role, "intern": bool(INTERN.search(j["title"])),
                "location": " | ".join(j["locations"]) or None, "url": j["url"],
                "posted_at": j["posted"], "description_text": text,
                "jd_hash": jd_hash(j["title"], text),
            })
    except Exception as exc:  # one broken career page must not stop the other 2,000
        status["status"], status["errors"] = "failed", [f"{type(exc).__name__}: {exc}"[:200]]
    status["kept"] = len(kept)
    return status, kept, funnel


# ---------------------------------------------------------------- the step

WORKDAY_WORKERS = 2        # Workday rate-limits by IP; other ATS take `workers` at once
RETRY_COOL_DOWN = 60       # seconds to wait before retrying the rate-limited Workday companies


def _rate_limited(status: dict) -> bool:
    return status["status"] in {"failed", "partial"} and any("429" in e for e in status["errors"])


def _poll(companies: list[dict], today: date, workers: int) -> list[tuple]:
    """Poll everything, then retry rate-limited Workday companies once, one at a time.

    Results keep the order of ``companies`` so the output does not depend on timing.
    """
    workday = [i for i, c in enumerate(companies) if c["provider"] == "workday"]
    others = [i for i, c in enumerate(companies) if c["provider"] != "workday"]
    results: list[tuple | None] = [None] * len(companies)
    with ThreadPoolExecutor(workers) as pool, ThreadPoolExecutor(WORKDAY_WORKERS) as slow:
        futures = {i: (slow if i in set(workday) else pool).submit(collect_company, companies[i], today)
                   for i in workday + others}
        for i, future in futures.items():
            results[i] = future.result()
    retry = [i for i in workday if _rate_limited(results[i][0])]
    if retry:
        time.sleep(RETRY_COOL_DOWN)
        for i in retry:
            again = collect_company(companies[i], today)
            if len(again[1]) >= len(results[i][1]):
                again[0]["retried"] = True
                results[i] = again
    return results

def load_companies(store: ObjectStore, path: str | None = None) -> list[dict]:
    """``config/companies.json`` in the store wins over the copy shipped with the code."""
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    if store.exists("config/companies.json"):
        return store.read_json("config/companies.json")
    return json.loads(COMPANIES.read_text(encoding="utf-8"))


def run_date(run_id: str) -> date:
    match = re.fullmatch(r"run_(\d{4}-\d{2}-\d{2})(?:[_-][A-Za-z0-9_-]+)?", run_id)
    if not match:
        raise ValueError(f"Run ID must look like run_YYYY-MM-DD: {run_id}")
    return date.fromisoformat(match.group(1))


def enabled_providers(value: str | None = None) -> tuple[str, ...]:
    value = value if value is not None else os.environ.get("CAREERGRAPH_PROVIDERS", "")
    names = tuple(p.strip() for p in value.split(",") if p.strip()) or DEFAULT_PROVIDERS
    unknown = set(names) - set(LIST)
    if unknown:
        raise ValueError(f"Unknown providers: {sorted(unknown)}")
    return names


def collect(store: ObjectStore, run_id: str, *, companies: list[dict] | None = None,
            workers: int = 6, limit: int | None = None, providers: str | None = None) -> dict:
    prefix = f"daily/{run_id}"
    if store.exists(f"{prefix}/summary.json"):     # finished already: a retried task must not re-poll
        return store.read_json(f"{prefix}/summary.json")
    today = run_date(run_id)
    companies = companies if companies is not None else load_companies(store)
    enabled = enabled_providers(providers)
    skipped = sum(c["provider"] not in enabled for c in companies)
    companies = [c for c in companies if c["provider"] in enabled]
    if limit:
        companies = companies[:limit]
    codes = [company_code(c) for c in companies]
    if len(set(codes)) != len(codes):
        raise ValueError("Duplicate company in companies.json")
    started = time.time()
    results = _poll(companies, today, workers)

    statuses, rows, funnel, seen = [], [], Counter(), set()
    for status, kept, counts in results:
        statuses.append(status)
        funnel.update(counts)
        for row in sorted(kept, key=lambda r: r["job_id"]):
            # The same JD posted twice by one company (e.g. one per city) is one job.
            key = (row["company_code"], row["jd_hash"])
            if key in seen:
                funnel["duplicate"] += 1
                continue
            seen.add(key)
            rows.append(row)
    if len({r["job_id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate job ID after collection")

    jobs_data = jsonl(rows)
    store.write_bytes(f"{prefix}/jobs.jsonl", jobs_data, create_only=False)
    store.write_json(f"{prefix}/companies.json", statuses, create_only=False)
    by_status = Counter(s["status"] for s in statuses)
    retried = [s for s in statuses if s.get("retried")]
    summary = {
        "run_id": run_id, "collect_version": COLLECT_VERSION, "date": today.isoformat(),
        "providers": list(enabled), "companies_skipped": skipped,
        "companies": len(statuses), "company_status": dict(sorted(by_status.items())),
        "by_provider": {p: dict(Counter(s["status"] for s in statuses if s["provider"] == p))
                        for p in sorted({s["provider"] for s in statuses})},
        "funnel": {k: funnel[k] for k in ("listed", "role", "not_senior", "us_recent", "jd_failed",
                                          "jd_too_short", "kept", "duplicate")},
        "workday_retried": len(retried), "workday_retry_ok": sum(s["status"] == "ok" for s in retried),
        "jobs": len(rows), "roles": dict(sorted(Counter(r["role_family"] for r in rows).items())),
        "jobs_key": f"{prefix}/jobs.jsonl", "jobs_sha256": sha(jobs_data.decode()),
        "companies_key": f"{prefix}/companies.json",
        "seconds": round(time.time() - started),
    }
    if not rows:
        raise ValueError("Collection kept no jobs; refusing to continue")
    store.write_json(f"{prefix}/summary.json", summary, create_only=False)
    return summary
