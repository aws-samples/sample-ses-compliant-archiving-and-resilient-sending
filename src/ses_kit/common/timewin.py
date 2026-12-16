# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Time windows for scheduled exports.

A window is a whole local day. The end of the window is the local midnight, never
"now", so a cron that fires late (or at a different hour than the local calendar
day) still produces the same window and the same S3 prefix.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
MIN_SLICE = timedelta(minutes=1)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("naive datetime is not allowed; pass a timezone-aware value")
    return value.astimezone(UTC)


def _midnight(day, zone: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)


def local_midnight(now: datetime, tz: str) -> datetime:
    """Start of the local calendar day that contains ``now`` (returned in UTC)."""
    zone = ZoneInfo(tz)
    return _midnight(_utc(now).astimezone(zone).date(), zone)


def day_windows(cursor: datetime, now: datetime, tz: str, max_days: int = 31):
    """Whole local days from ``cursor`` that are finished at ``now``."""
    zone = ZoneInfo(tz)
    start_utc = _utc(cursor)
    day = start_utc.astimezone(zone).date()
    if _midnight(day, zone) != start_utc:
        raise ValueError("cursor is not on a local midnight")
    stop = local_midnight(now, tz)
    windows = []
    while len(windows) < max_days:
        nxt = day + timedelta(days=1)
        start, end = _midnight(day, zone), _midnight(nxt, zone)
        if end > stop:
            break
        windows.append((start, end))
        day = nxt
    return windows


def can_split(start: datetime, end: datetime) -> bool:
    return (end - start) > MIN_SLICE


def split_half(start: datetime, end: datetime):
    half = int((end - start).total_seconds() // 2)
    mid = start + timedelta(seconds=half)
    return (start, mid), (mid, end)


def local_day(day: str, tz: str):
    """The whole local day for a YYYYMMDD string, as a (start, end) pair in UTC."""
    if len(day) != 8 or not day.isdigit():
        raise ValueError("day must look like YYYYMMDD")
    parsed = datetime.strptime(day, "%Y%m%d").date()
    zone = ZoneInfo(tz)
    return _midnight(parsed, zone), _midnight(parsed + timedelta(days=1), zone)


def parse_local_day_arg(value: str) -> str:
    """argparse type for a YYYYMMDD local day: a clean usage error instead of a traceback."""
    try:
        local_day(value, "UTC")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))
    return value
