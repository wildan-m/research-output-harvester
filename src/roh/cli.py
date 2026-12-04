"""Command line: ``roh --config FILE <command>``.

Commands
    run         every stage in order: openalex, repository, crossref, link
    openalex    scan the OpenAlex works snapshot (incremental by partition date)
    oai         harvest the institutional repository over OAI-PMH (incremental by datestamp)
    crossref    scan the Crossref public data file and look up new DOIs in the REST API
    link        rebuild works from the stored records
    report      print the quality report of the last run (or of --run N)
    review      list record pairs waiting for a decision
    decide      record a decision on a pair: accept or reject
    migrate     apply database migrations (the other commands do this too)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence

from .config import ConfigError, Settings, load_settings
from .pipeline import Pipeline
from .store import Store

_STAGE_COMMANDS = {
    "openalex": ["openalex"],
    "oai": ["repository"],
    "crossref": ["crossref"],
    "link": ["link"],
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="roh",
        description="Research Output Harvester: deduplicated publication register.",
    )
    parser.add_argument("--config", "-c", required=True, help="institution YAML file")
    parser.add_argument(
        "--database-url",
        help="PostgreSQL URL (default: storage.database_url, then $DATABASE_URL)",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="log progress")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run every stage")
    run.add_argument("--full", action="store_true", help="ignore watermarks and read everything")
    run.add_argument(
        "--stages",
        default="openalex,repository,crossref,link",
        help="comma-separated subset of: openalex, repository, crossref, link",
    )
    for name, helptext in (
        ("openalex", "scan the OpenAlex snapshot"),
        ("oai", "harvest the repository over OAI-PMH"),
        ("crossref", "scan the Crossref data file and look up new DOIs"),
    ):
        stage = commands.add_parser(name, help=helptext)
        stage.add_argument("--full", action="store_true", help="ignore the watermark")
    commands.add_parser("link", help="rebuild works from stored records")

    report = commands.add_parser("report", help="print a run's quality report")
    report.add_argument("--run", type=int, help="run id (default: the latest with a report)")
    report.add_argument("--format", choices=("markdown", "json"), default="markdown")

    review = commands.add_parser("review", help="list pairs waiting for a decision")
    review.add_argument("--limit", type=int, default=50)

    decide = commands.add_parser("decide", help="accept or reject a pair")
    decide.add_argument("left", help="record id, e.g. openalex:W9000000007")
    decide.add_argument(
        "right", help="record id, e.g. repository:oai:repository.harrowfield.test:1006"
    )
    decide.add_argument("decision", choices=("accept", "reject"))
    decide.add_argument("--by", help="who decided (stored with the decision)")

    commands.add_parser("migrate", help="apply database migrations")
    return parser


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _database_url(args: argparse.Namespace, settings: Settings) -> str:
    url = args.database_url or settings.database_url or os.environ.get("DATABASE_URL")
    if not url:
        raise ConfigError(
            "no database: pass --database-url, set storage.database_url or $DATABASE_URL"
        )
    return url


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load_settings(args.config)
        url = _database_url(args, settings)
    except ConfigError as exc:
        print(f"roh: {exc}", file=sys.stderr)
        return 2

    with Store(url) as store:
        applied = store.migrate()
        if args.command == "migrate":
            print("applied: " + ", ".join(applied) if applied else "schema is up to date")
            return 0

        if args.command in ("run", *_STAGE_COMMANDS):
            if args.command == "run":
                stages = [s.strip() for s in args.stages.split(",") if s.strip()]
            else:
                stages = _STAGE_COMMANDS[args.command]
            full = getattr(args, "full", False)
            run_id, report, _markdown = Pipeline(settings, store).run(stages, full=full)
            active = report["register"]["works"]["active"]
            waiting = report["register"]["review_open"]
            print(
                f"run {run_id} succeeded: {_count(active, 'work')} in the register, "
                f"{_count(waiting, 'pair')} open for review"
            )
            for note in report["warnings"]:
                print(f"warning: {note}")
            folder = settings.work_dir / "reports"
            print(f"report: {folder / f'run-{run_id:04d}.md'}")
            return 0

        if args.command == "report":
            stored = store.stored_report(args.run)
            if stored is None:
                print("roh: no report stored yet", file=sys.stderr)
                return 1
            _run_id, report, markdown = stored
            if args.format == "json":
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                print(markdown)
            return 0

        if args.command == "review":
            pairs = store.review_queue(args.limit)
            if not pairs:
                print("no pairs waiting for review")
            for pair in pairs:
                print(f"{pair['score']:.3f}  {pair['left']}  <->  {pair['right']}")
                print(f"       {pair['left_title']}")
                print(f"       {pair['right_title']}")
                print(f"       {json.dumps(pair['detail'], ensure_ascii=False)}")
            return 0

        if args.command == "decide":
            decision = "accepted" if args.decision == "accept" else "rejected"
            store.decide(args.left, args.right, decision, args.by)
            print(f"{decision}; the next link run applies it")
            return 0
    return 1  # pragma: no cover - argparse requires a known command


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
