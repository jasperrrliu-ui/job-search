"""CLI entry points for each step of the daily job pipeline.

collect -> state -> parse -> publish-parsed, plus launch (Cloud Run job started by Cloud Scheduler).
"""

from __future__ import annotations

import argparse
import json
import os

from .collect import collect
from .launch import launch
from .parse_contract import PARSERS, ParseConfig
from .prepared_parsing import parse_prepared_run
from .release import publish_parsed
from .state import state
from .storage import ObjectStore


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--store", required=True, help="Local directory or gs://bucket/prefix")
    commands = cli.add_subparsers(dest="command", required=True)
    collect_cli = commands.add_parser("collect", help="Poll the career pages and keep today's target jobs")
    collect_cli.add_argument("--run-id", required=True)
    collect_cli.add_argument("--workers", type=int, default=6)
    collect_cli.add_argument("--limit", type=int, help="Only the first N companies (testing)")
    collect_cli.add_argument("--providers", help="Comma-separated ATS to poll (default: all but workday)")
    state_cli = commands.add_parser("state", help="Compare with the ledger and write the parse queue")
    state_cli.add_argument("--run-id", required=True)
    state_cli.add_argument("--accept-degraded", default="", help="'true' to promote a reviewed red run")
    launch_cli = commands.add_parser("launch")
    launch_cli.add_argument("--project", required=True)
    launch_cli.add_argument("--region", default="us-central1")
    launch_cli.add_argument("--model", required=True)
    launch_cli.add_argument("--template", required=True)
    launch_cli.add_argument("--pipeline-root", required=True)
    launch_cli.add_argument("--service-account", required=True)
    launch_cli.add_argument("--run-id")
    launch_cli.add_argument("--attempt", type=int, default=1, help="2, 3 ...: submit the same run again")
    launch_cli.add_argument("--accept-degraded", action="store_true", help="Accept a reviewed red run")
    launch_cli.add_argument("--providers", default=os.getenv("CAREERGRAPH_PROVIDERS", ""),
                            help="ATS to poll, comma-separated (default: all but workday)")
    parsing = commands.add_parser("parse")
    parsing.add_argument("--run-id", required=True)
    parsing.add_argument("--model", required=True)
    release_cli = commands.add_parser("publish-parsed",
        help="Publish an app release (jobs, JDRequirements, embeddings) from a parsing run")
    release_cli.add_argument("--parse-run-id", help="Use the latest finished execution of this parsing run")
    release_cli.add_argument("--summary-key", help="Exact parsing summary.json key (overrides --parse-run-id)")
    release_cli.add_argument("--project", help="GCP project for Vertex embeddings")
    release_cli.add_argument("--allow-degraded", action="store_true")
    release_cli.add_argument("--no-pointer", action="store_true", help="Write the release but do not move live/current.json")
    for command in [parsing, launch_cli]:
        command.add_argument("--classifier-url", default=os.getenv("CAREERGRAPH_CLASSIFIER_URL", ""))
        command.add_argument("--backup-url", default=os.getenv("CAREERGRAPH_CLASSIFIER_BACKUP_URL") or None)
    parsing.add_argument("--parse-run-id", help="Resume this frozen parsing run, even if endpoint metadata is unavailable")
    parsing.add_argument("--job-timeout", type=float, default=300)
    parsing.add_argument("--concurrency", type=int, default=8)
    parsing.add_argument("--max-attempts", type=int, default=3)
    parsing.add_argument("--classifier-timeout", type=float, default=30)
    parsing.add_argument("--llm-timeout", type=float, default=60)
    parsing.add_argument("--max-failure-rate", type=float, default=0.05)
    parsing.add_argument("--max-carry-rate", type=float, default=0.2)
    parsing.add_argument("--parser", choices=PARSERS, default="v6",
                         help="v6: v5 line classifier -> middle-band LLM -> parser v6.3")
    args = cli.parse_args()
    store = ObjectStore(args.store)
    if args.command == "collect":
        result = collect(store, args.run_id, workers=args.workers, limit=args.limit, providers=args.providers)
    elif args.command == "state":
        result = state(store, args.run_id, accept=args.accept_degraded.strip().lower() in {"true", "1", args.run_id})
    elif args.command == "launch":
        result = launch(store, project=args.project, region=args.region, model=args.model,
                        template_path=args.template, pipeline_root=args.pipeline_root,
                        service_account=args.service_account, run_id=args.run_id,
                        classifier_url=args.classifier_url, classifier_backup_url=args.backup_url,
                        attempt=args.attempt, accept_degraded=args.accept_degraded, providers=args.providers)
    elif args.command == "parse":
        config = ParseConfig(model=args.model,
            classifier_url=args.classifier_url, backup_url=args.backup_url or None,
            job_timeout=args.job_timeout, concurrency=args.concurrency,
            max_attempts=args.max_attempts,
            classifier_timeout=args.classifier_timeout, llm_timeout=args.llm_timeout,
            max_failure_rate=args.max_failure_rate, max_carry_rate=args.max_carry_rate,
            parser=args.parser)
        result = parse_prepared_run(store, config, run_id=args.run_id, parse_run_id=args.parse_run_id)
    elif args.command == "publish-parsed":
        if not (args.parse_run_id or args.summary_key):
            cli.error("publish-parsed needs --parse-run-id or --summary-key")
        result = publish_parsed(store, parse_run_id=args.parse_run_id, summary_key=args.summary_key,
                                project=args.project, allow_degraded=args.allow_degraded,
                                move_pointer=not args.no_pointer)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
