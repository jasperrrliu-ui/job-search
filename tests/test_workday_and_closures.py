import unittest
from pathlib import Path
from unittest import mock

from job_tracker import adapters
from job_tracker.adapters import (
    discover_workday_jobs,
    enrich_workday_jobs,
    workday_listing_job,
)
from job_tracker.database import (
    MISSES_TO_CLOSE,
    connect,
    init_schema,
    reconcile_workday_discovery,
    sync_companies,
    upsert_jobs,
)

COMPANY = {
    "name": "Acme",
    "priority": "neutral",
    "active": True,
    "source": {
        "provider": "workday",
        "host": "acme.wd1.myworkdayjobs.com",
        "tenant": "acme",
        "site": "External",
    },
}


def posting(number: int, title: str = "Data Scientist") -> dict:
    return {"title": title, "externalPath": f"/job/NYC/R{number}", "locationsText": "New York"}


def detail(number: int) -> dict:
    return {
        "jobPostingInfo": {
            "jobReqId": f"R{number}",
            "title": "Data Scientist",
            "location": "New York",
            "jobDescription": "<p>Requirements</p><ul><li>SQL</li></ul>" + "x" * 200,
            "timeType": "Full time",
            "startDate": "2026-11-20",
        }
    }


def database():
    connection = connect(Path(":memory:"))
    init_schema(connection)
    sync_companies(connection, [COMPANY])
    return connection


def statuses(connection) -> dict:
    return {
        row["requisition_id"]: row["status"]
        for row in connection.execute("SELECT requisition_id, status FROM jobs")
    }


class WorkdayEnrichmentTests(unittest.TestCase):
    def test_enrichment_accepts_listing_records_from_reconcile(self):
        listing = workday_listing_job(COMPANY, posting(1))
        with mock.patch.object(adapters, "_get_json", return_value=detail(1)) as get:
            jobs = enrich_workday_jobs(COMPANY, [listing])
        get.assert_called_once_with(
            "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/job/NYC/R1"
        )
        self.assertEqual(jobs[0]["source_listing_id"], "/job/NYC/R1")
        self.assertEqual(jobs[0]["requisition_id"], "R1")
        self.assertTrue(jobs[0]["description"].startswith("Employment type: Full time."))

    def test_enrichment_still_accepts_raw_postings(self):
        with mock.patch.object(adapters, "_get_json", return_value=detail(2)):
            jobs = enrich_workday_jobs(COMPANY, [posting(2)])
        self.assertEqual(jobs[0]["source_listing_id"], "/job/NYC/R2")

    def test_one_failed_detail_request_skips_only_that_listing(self):
        listings = [workday_listing_job(COMPANY, posting(n)) for n in (1, 2)]
        responses = [OSError("timeout"), detail(2)]
        with mock.patch.object(adapters, "_get_json", side_effect=responses):
            jobs = enrich_workday_jobs(COMPANY, listings)
        self.assertEqual([job["requisition_id"] for job in jobs], ["R2"])

    def test_all_failed_detail_requests_fail_the_company(self):
        listing = workday_listing_job(COMPANY, posting(1))
        with mock.patch.object(adapters, "_get_json", side_effect=OSError("down")):
            with self.assertRaises(RuntimeError):
                enrich_workday_jobs(COMPANY, [listing])

    def test_enriched_job_updates_its_listing_row_instead_of_duplicating_it(self):
        connection = database()
        listing = workday_listing_job(COMPANY, posting(1))
        upsert_jobs(connection, "Acme", [listing], baseline=True, close_missing=False)
        with mock.patch.object(adapters, "_get_json", return_value=detail(1)):
            enriched = enrich_workday_jobs(COMPANY, [listing])
        upsert_jobs(connection, "Acme", enriched, baseline=False, close_missing=False)
        rows = connection.execute(
            "SELECT requisition_id, source_listing_id, description FROM jobs"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["requisition_id"], "R1")
        self.assertEqual(rows[0]["source_listing_id"], "/job/NYC/R1")
        self.assertGreater(len(rows[0]["description"]), 100)
        # Enriched: the next discovery no longer queues it.
        self.assertEqual(reconcile_workday_discovery(connection, "Acme", [listing]), [])


class WorkdayDiscoveryTests(unittest.TestCase):
    def run_discovery(self, pages_by_offset: dict) -> tuple[list, list]:
        calls = []

        def fake_post(url, payload):
            calls.append(payload)
            if payload["searchText"] != adapters.ATS_SEARCH_TERMS[0]:
                return {"total": 0, "jobPostings": []}
            return pages_by_offset.get(payload["offset"], {"total": 0, "jobPostings": []})

        with mock.patch.object(adapters, "_post_json", side_effect=fake_post):
            found = discover_workday_jobs(COMPANY)
        return found, calls

    def test_later_pages_reporting_total_zero_do_not_stop_the_scan(self):
        size = adapters.WORKDAY_PAGE_SIZE
        pages = {
            0: {"total": 45, "jobPostings": [posting(n) for n in range(size)]},
            size: {"total": 0, "jobPostings": [posting(n) for n in range(size, 2 * size)]},
            2 * size: {"total": 0, "jobPostings": [posting(n) for n in range(2 * size, 45)]},
        }
        found, _ = self.run_discovery(pages)
        self.assertEqual(len(found), 45)

    def test_postings_without_title_or_path_are_skipped(self):
        pages = {0: {"total": 3, "jobPostings": [
            posting(1), {"externalPath": "/job/x"}, {"title": "Data Scientist"},
        ]}}
        found, _ = self.run_discovery(pages)
        self.assertEqual([p["externalPath"] for p in found], ["/job/NYC/R1"])


class ClosureDebounceTests(unittest.TestCase):
    def job(self, number: int) -> dict:
        return {
            "requisition_id": f"G{number}",
            "title": "Data Analyst",
            "location": "Remote",
            "official_url": f"https://example.test/{number}",
            "description": "JD",
        }

    def test_job_closes_only_after_consecutive_missed_polls(self):
        connection = database()
        upsert_jobs(connection, "Acme", [self.job(1), self.job(2)], baseline=True)
        for _ in range(MISSES_TO_CLOSE - 1):
            upsert_jobs(connection, "Acme", [self.job(1)], baseline=False)
            self.assertEqual(statuses(connection)["G2"], "OPEN")
        upsert_jobs(connection, "Acme", [self.job(1)], baseline=False)
        self.assertEqual(statuses(connection)["G2"], "CLOSED")

    def test_a_sighting_resets_the_missed_count(self):
        connection = database()
        upsert_jobs(connection, "Acme", [self.job(1), self.job(2)], baseline=True)
        upsert_jobs(connection, "Acme", [self.job(1)], baseline=False)
        upsert_jobs(connection, "Acme", [self.job(1), self.job(2)], baseline=False)
        upsert_jobs(connection, "Acme", [self.job(1)], baseline=False)
        self.assertEqual(statuses(connection)["G2"], "OPEN")

    def test_workday_discovery_uses_the_same_debounce(self):
        connection = database()
        listings = [workday_listing_job(COMPANY, posting(n)) for n in (1, 2)]
        upsert_jobs(connection, "Acme", listings, baseline=True, close_missing=False)
        reconcile_workday_discovery(connection, "Acme", listings[:1])
        self.assertEqual(statuses(connection)["/job/NYC/R2"], "OPEN")
        reconcile_workday_discovery(connection, "Acme", listings[:1])
        self.assertEqual(statuses(connection)["/job/NYC/R2"], "CLOSED")


if __name__ == "__main__":
    unittest.main()
