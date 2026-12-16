# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Re-export one local day into a separate ".fixed" prefix, leaving the original data alone.

Compare the two prefixes, then promote the fixed one yourself. This tool never deletes
or overwrites anything.
"""
from __future__ import annotations

import argparse
import re
import sys
import time

from ses_kit.common.timewin import local_day, parse_local_day_arg
from ses_kit.export.exporter import ArchiveConfig, s3_location
from ses_kit.export.planner import DONE, PENDING, Context, run_slice

MAX_RESULTS_LIMIT = 250000  # largest MaxResults StartArchiveExport accepts (measured on one run in 2026-12)


def backfill_day(cfg, api, store, day, tz, alert, sleep, clock, max_results,
                 wait_seconds=3600.0, suffix=".fixed", run_id="1", counter=None) -> str:
    start, end = local_day(day, tz)
    give_up = clock() + wait_seconds
    ctx = Context(
        api=api, store=store, archive_key="fixed:%s:%s" % (run_id, cfg.archive_id),
        uri_for=lambda s, e: s3_location(cfg, tz, start, end, s, e, suffix),
        max_results=max_results, alert=alert, sleep=sleep, clock=clock, deadline=give_up,
        exported_count=counter,
    )
    while True:
        result = run_slice(ctx, start, end)
        if result != PENDING or clock() >= give_up:
            return result
        sleep(30)


def _positive_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of seconds")
    if not 0 < seconds < float("inf"):
        raise argparse.ArgumentTypeError("must be greater than 0")
    return seconds


def _max_results(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer from 1 to %d" % MAX_RESULTS_LIMIT)
    if not 1 <= number <= MAX_RESULTS_LIMIT:
        raise argparse.ArgumentTypeError("must be an integer from 1 to %d" % MAX_RESULTS_LIMIT)
    return number


def _run_id(value):
    if not re.fullmatch(r"[A-Za-z0-9-]+", value):
        raise argparse.ArgumentTypeError("use letters, digits and hyphens only")
    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Re-export one local day into the .fixed prefix.")
    parser.add_argument("--archive-id", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--table", required=True, help="DynamoDB table that holds exporter state")
    parser.add_argument("--date", required=True, type=parse_local_day_arg, help="local day, YYYYMMDD")
    parser.add_argument("--tz", default="Asia/Shanghai")
    parser.add_argument("--max-results", type=_max_results, default=MAX_RESULTS_LIMIT,
                        help="MaxResults for the export, 1 to %d (default %d)" % (MAX_RESULTS_LIMIT, MAX_RESULTS_LIMIT))
    parser.add_argument("--wait-seconds", type=_positive_seconds, default=3600.0,
                        help="stop waiting for the export after this many seconds (default 3600)")
    parser.add_argument("--run-id", type=_run_id, default="1",
                        help="name of this run (letters, digits, hyphens; default 1). Use a new value to repeat a "
                             "day that is already DONE. A repeat run writes into the same prefix (the .fixed prefix of "
                             "the day) and S3 versioning keeps the earlier versions of any object it replaces")
    parser.add_argument("--region", default=None)
    parser.add_argument("--topic-arn", default=None, help="SNS topic for failures (optional)")
    parser.add_argument("--dry-run", action="store_true", help="print where the export would go and stop")
    parser.add_argument("--yes", action="store_true", help="really start the export")
    args = parser.parse_args(argv)
    if not (args.dry_run or args.yes):
        parser.error("pass --dry-run to see the plan or --yes to run it")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    cfg = ArchiveConfig("backfill", args.archive_id, args.bucket, args.prefix)
    start, end = local_day(args.date, args.tz)
    target = s3_location(cfg, args.tz, start, end, start, end, ".fixed")
    print("window %s to %s (UTC) -> %s" % (start.isoformat(), end.isoformat(), target))
    if args.dry_run:
        return 0
    import boto3

    from ses_kit.export.api import MailManagerExportApi
    from ses_kit.export.counter import S3ExportCounter
    from ses_kit.export.store import ExportStore

    session = boto3.Session(region_name=args.region)
    sns = session.client("sns") if args.topic_arn else None

    def alert(text):
        print("ALERT:", text, file=sys.stderr)
        if sns:
            sns.publish(TopicArn=args.topic_arn, Subject="SES archive backfill failed", Message=text[:4000])

    result = backfill_day(
        cfg, MailManagerExportApi(args.archive_id, client=session.client("mailmanager")),
        ExportStore(args.table, ddb=session.client("dynamodb")), args.date, args.tz, alert,
        sleep=time.sleep, clock=time.monotonic, max_results=args.max_results,
        wait_seconds=args.wait_seconds, run_id=args.run_id,
        counter=S3ExportCounter(s3=session.client("s3")))
    print("result:", result)
    return 0 if result == DONE else 1


if __name__ == "__main__":
    sys.exit(main())
