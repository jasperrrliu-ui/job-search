import json

import pytest

pytest.importorskip("pydantic")

from job_tracker import careergraph_check as ck  # noqa: E402


def test_input_splits_links_and_pasted_descriptions():
    text = ("https://jobs.lever.co/acme/abc-123, https://example.com/job/9\n"
            "https://jobs.lever.co/acme/abc-123\n"
            "=== Data Scientist | Acme\nAbout the role\n- Python\n=== Untitled\n\n")
    links, pasted = ck.read_input(text)
    assert links == ["https://jobs.lever.co/acme/abc-123", "https://example.com/job/9"]
    assert [(p["title"], p["company"], p["text"]) for p in pasted] == [
        ("Data Scientist", "Acme", "About the role\n- Python")]


@pytest.mark.parametrize("url, expected", [
    ("https://boards.greenhouse.io/acme/jobs/123", ("greenhouse", ("acme", "123"))),
    ("https://job-boards.greenhouse.io/acme/jobs/123?gh_src=x", ("greenhouse", ("acme", "123"))),
    ("https://jobs.lever.co/acme/1f2e-33/apply", ("lever", ("acme", "1f2e-33"))),
    ("https://jobs.ashbyhq.com/acme/uuid-1", ("ashby", ("acme", "uuid-1"))),
    ("https://jobs.smartrecruiters.com/Acme/7444-data-scientist", ("smartrecruiters", ("Acme", "7444"))),
    ("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Boston/Data-Scientist_R1",
     ("workday", ("acme.wd5.myworkdayjobs.com", "/en-US/Careers/job/Boston/Data-Scientist_R1"))),
    ("https://www.linkedin.com/jobs/view/4012345678/", ("linkedin", ("4012345678",))),
    ("https://www.linkedin.com/jobs/collections/recommended/?currentJobId=4099999999", ("linkedin", ("4099999999",))),
    ("https://careers.acme.com/jobs/42", ("generic", ())),
])
def test_links_go_to_the_right_reader(monkeypatch, url, expected):
    calls = []
    for name in ("greenhouse", "lever", "ashby", "smartrecruiters", "workday", "linkedin"):
        monkeypatch.setattr(ck, f"_{name}", lambda *a, _n=name: calls.append((_n, a[:-1])) or {})
    monkeypatch.setattr(ck, "_generic", lambda u: calls.append(("generic", ())) or {})
    ck.read_link(url)
    assert calls == [expected]


def test_page_with_jobposting_data_is_read(monkeypatch):
    item = {"@context": "https://schema.org", "@type": "JobPosting", "title": "ML Engineer",
            "hiringOrganization": {"name": "Acme"},
            "jobLocation": [{"address": {"addressLocality": "Boston", "addressRegion": "MA"}}],
            "description": "&lt;p&gt;About&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;li&gt;SQL&lt;/li&gt;&lt;/ul&gt;"}
    page = f'<html><script type="application/ld+json">{json.dumps({"@graph": [item]})}</script></html>'
    monkeypatch.setattr(ck, "_get", lambda url, **kw: type("R", (), {"text": page})())
    posting = ck.read_link("https://careers.acme.com/jobs/42")
    assert (posting["title"], posting["company"], posting["location"]) == ("ML Engineer", "Acme", "Boston, MA")
    assert posting["text"] == "About\n- Python\n- SQL"


def test_short_pages_ask_for_a_paste(monkeypatch):
    monkeypatch.setattr(ck, "_get", lambda url, **kw: type("R", (), {"text": "<title>Jobs</title><div id=app></div>"})())
    with pytest.raises(LookupError, match="paste"):
        ck.read_link("https://careers.acme.com/jobs/42")


def test_job_record_is_valid_and_stable():
    from models import Job
    posting = {"title": "Senior Data Scientist", "company": "Acme", "location": None, "text": "x" * 300,
               "ats": "html", "source_job_id": "", "url": "https://careers.acme.com/jobs/42"}
    one, two = ck.to_job(posting, "2026-12-15"), ck.to_job(posting, "2026-12-16")
    assert one["job_id"] == two["job_id"] and one["role_family"] == "DS"
    Job.model_validate(one)


def test_scope_note_flags_senior_postings():
    assert ck.scope_note({}, {"recommendation_eligible": False, "required_min_years": 5}) == \
        "Asks for 5+ years of experience (above entry level)"
    assert ck.scope_note({}, {"recommendation_eligible": True}) is None
