# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Compare what the archive holds for a day with what reached S3.

The archive search returns at most 1000 rows per call and does not page, so a busy day
is counted by splitting it in halves until every slice returns fewer rows than the cap.
A slice that still hits the cap at one minute is reported as capped: its count is then a
lower bound and the result is "unknown_capped", never a silent pass. A message sitting
exactly on a split point can be counted twice, so a small "extra" is not a failure.
Repeated exports and exports of adjacent ranges (the range end is inclusive, so a boundary message
is exported by both) can also make S3 hold more .eml objects than the archive: the status "extra"
is never a failure.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from ses_kit.common.timewin import can_split, local_day, parse_local_day_arg, split_half


@dataclass
class CountResult:
    total: int
    capped_slices: int


def count_archive(search, start, end, max_results: int = 1000) -> CountResult:
    found = search.count(start, end, max_results)
    if found < max_results:
        return CountResult(found, 0)
    if not can_split(start, end):
        return CountResult(found, 1)
    (a0, a1), (b0, b1) = split_half(start, end)
    first = count_archive(search, a0, a1, max_results)
    second = count_archive(search, b0, b1, max_results)
    return CountResult(first.total + second.total, first.capped_slices + second.capped_slices)


class MailManagerSearchApi:
    def __init__(self, archive_id, client=None, poll_seconds=2.0, timeout=300.0, sleep=time.sleep, clock=time.monotonic):
        if client is None:
            import boto3

            client = boto3.client("mailmanager")
        self._archive_id, self._client = archive_id, client
        self._poll, self._timeout, self._sleep, self._clock = poll_seconds, timeout, sleep, clock

    def count(self, start, end, max_results) -> int:
        search_id = self._client.start_archive_search(
            ArchiveId=self._archive_id, FromTimestamp=start, ToTimestamp=end, MaxResults=max_results)["SearchId"]
        give_up = self._clock() + self._timeout
        while True:
            state = self._client.get_archive_search(SearchId=search_id)["Status"]["State"]
            if state == "COMPLETED":
                return len(self._client.get_archive_search_results(SearchId=search_id)["Rows"])
            if state in ("FAILED", "CANCELLED"):
                raise RuntimeError("archive search %s ended in state %s" % (search_id, state))
            if self._clock() >= give_up:
                raise TimeoutError("archive search %s did not finish in %ss" % (search_id, self._timeout))
            self._sleep(self._poll)


def count_objects(s3, bucket: str, prefix: str, suffix: str = ".eml") -> int:
    total, extra = 0, {}
    while True:
        response = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **extra)
        total += sum(1 for item in response.get("Contents", []) if item["Key"].endswith(suffix))
        if not response.get("IsTruncated"):
            return total
        extra = {"ContinuationToken": response["NextContinuationToken"]}


def compare(archive_total: int, s3_total: int, capped_slices: int) -> dict:
    if capped_slices:
        status = "unknown_capped"
    elif s3_total < archive_total:
        status = "missing"
    elif s3_total > archive_total:
        status = "extra"
    else:
        status = "ok"
    return {
        "archive": archive_total, "s3": s3_total,
        "missing": max(0, archive_total - s3_total), "extra": max(0, s3_total - archive_total),
        "capped_slices": capped_slices, "status": status,
    }


_EXIT = {"ok": 0, "extra": 0, "missing": 1, "unknown_capped": 2}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Compare one local day in a Mail Manager archive with its S3 export.")
    parser.add_argument("--archive-id", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", required=True, help="export prefix, for example hk-customers")
    parser.add_argument("--date", required=True, type=parse_local_day_arg, help="local day, YYYYMMDD")
    parser.add_argument("--tz", default="Asia/Shanghai")
    parser.add_argument("--region", default=None)
    parser.add_argument("--fixed", action="store_true", help="check the .fixed backfill prefix instead")
    parser.add_argument("--object-suffix", default=".eml", help="one object per email carries this suffix")
    args = parser.parse_args(argv)
    start, end = local_day(args.date, args.tz)
    local = start.astimezone(ZoneInfo(args.tz))
    import boto3

    session = boto3.Session(region_name=args.region)
    counted = count_archive(MailManagerSearchApi(args.archive_id, client=session.client("mailmanager")), start, end)
    day_prefix = "%s/%04d/%02d/%02d%s/" % (args.prefix.strip("/"), local.year, local.month, local.day, ".fixed" if args.fixed else "")
    result = compare(counted.total, count_objects(session.client("s3"), args.bucket, day_prefix, args.object_suffix), counted.capped_slices)
    print(json.dumps(result, indent=2))
    return _EXIT[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
