"""Daily quality levels: green (use it), yellow (usable, some data is old), red (do not publish).

Thresholds come from the 2026-12-11 runs in GCP Cloud Shell: the four list-based ATS
(Greenhouse, Ashby, Lever, SmartRecruiters) polled 99.5% of 2,111 career pages both times;
Workday polled 76-80% of 191, failing mostly with HTTP 429, and is off by default.

Red  -> the state step writes its files for inspection, keeps ``state/current.json`` on the
        last good run and fails, so parsing and publishing do not run and the app keeps
        yesterday's release. Accept a reviewed run with CAREERGRAPH_ACCEPT_DEGRADED=<run_id>.
Yellow -> published; the reasons are in the daily report.

Parsing (failure rate > 5%, carried forward > 20%) and publishing (embedding failures > 5%,
fewer than half of the live release's jobs) keep their own red checks.
"""

from __future__ import annotations

import os

CORE_MIN_OK = 0.95                  # red below: our network or code is broken, not the companies
WORKDAY_WARN_OK = 0.60              # yellow below (only when Workday is enabled)
STALE_WARN_SHARE = 0.10             # yellow when more than 10% of live jobs could not be confirmed
STREAK_WARN = 3                     # yellow: a company has failed this many runs in a row
QUEUE_DROP_SHARE, QUEUE_DROP_MIN_PREVIOUS = 0.5, 20          # MS4
FAILED_JUMP_MIN, FAILED_JUMP_SHARE = 20, 0.25                # MS4, list-based ATS only
CLOSURE_SPIKE_MIN, CLOSURE_SPIKE_SHARE = 25, 0.25            # MS4
LEVEL_NAME = {"ok": "green", "warn": "yellow", "degraded": "red"}


class Degraded(RuntimeError):
    """The run's files were written, but the ledger pointer stayed on the last good run."""


def poll_counts(statuses: list[dict]) -> dict:
    """OK / not-OK counts for the list-based ATS ("core") and for Workday, separately."""
    groups = {"core": [s for s in statuses if s["provider"] != "workday"],
              "workday": [s for s in statuses if s["provider"] == "workday"]}
    return {name: {"companies": len(rows), "ok": sum(s["status"] == "ok" for s in rows),
                   "not_ok": sum(s["status"] != "ok" for s in rows)}
            for name, rows in groups.items()}


def _rate(group: dict) -> float | None:
    return group["ok"] / group["companies"] if group["companies"] else None


def evaluate(summary: dict, previous: dict | None) -> dict:
    checks = []

    def check(name, level, message, **values):
        checks.append({"check": name, "level": level, "message": message, **values})

    polls, life = summary["polls"], summary["lifecycle"]
    core_rate = _rate(polls["core"])
    if core_rate is not None and core_rate < CORE_MIN_OK:
        check("core_poll_rate", "degraded",
              f"Only {core_rate:.1%} of Greenhouse/Ashby/Lever/SmartRecruiters pages polled OK "
              f"(need {CORE_MIN_OK:.0%})", ok=polls["core"]["ok"], companies=polls["core"]["companies"])
    if previous:
        prev_queue = previous["lifecycle"]["parse_queue_count"]
        prev_failed = previous["polls"]["core"]["not_ok"]
        if prev_queue >= QUEUE_DROP_MIN_PREVIOUS and life["parse_queue_count"] < QUEUE_DROP_SHARE * prev_queue:
            check("queue_drop", "degraded", "Live jobs fell below half of the last run",
                  current=life["parse_queue_count"], previous=prev_queue)
        if polls["core"]["not_ok"] - prev_failed > max(FAILED_JUMP_MIN, FAILED_JUMP_SHARE * prev_failed):
            check("failed_jump", "degraded", "Many more list-based pages failed than in the last run",
                  current=polls["core"]["not_ok"], previous=prev_failed)
        if life["closed"] > max(CLOSURE_SPIKE_MIN, CLOSURE_SPIKE_SHARE * prev_queue):
            check("closure_spike", "degraded", "Unusually many jobs closed in one run",
                  current=life["closed"], previous_live=prev_queue)
    else:
        check("first_run", "warn", "First run: nothing to compare against")
    workday_rate = _rate(polls["workday"])
    if workday_rate is not None and workday_rate < WORKDAY_WARN_OK:
        check("workday_poll_rate", "warn", f"Workday polled OK for only {workday_rate:.0%}",
              ok=polls["workday"]["ok"], companies=polls["workday"]["companies"])
    live = life["parse_queue_count"]
    if live and life["stale"] > STALE_WARN_SHARE * live:
        check("stale_share", "warn", f"{life['stale']} live jobs ({life['stale'] / live:.0%}) could not be "
              "confirmed today", count=life["stale"])
    if summary["held_companies"]:
        check("closures_held", "warn", "Closures held for companies that lost most jobs at once",
              companies=summary["held_companies"])
    if summary["failing_companies"]:
        check("failing_companies", "warn", f"{len(summary['failing_companies'])} companies failed "
              f"{STREAK_WARN}+ runs in a row; their jobs close 7 days after last seen",
              companies=summary["failing_companies"])
    levels = {c["level"] for c in checks}
    status = "degraded" if "degraded" in levels else "warn" if "warn" in levels else "ok"
    return {"status": status, "level": LEVEL_NAME[status], "checks": checks}


def accepted(run_id: str) -> bool:
    return os.environ.get("CAREERGRAPH_ACCEPT_DEGRADED", "").strip() in {"1", "true", run_id}


def reasons(quality: dict) -> str:
    worst = [c["message"] for c in quality["checks"] if c["level"] == quality["status"]]
    return "; ".join(worst)
