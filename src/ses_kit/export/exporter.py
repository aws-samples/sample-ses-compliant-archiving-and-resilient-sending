# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Scheduled exporter: whole local days, oldest first, cursor moves only after success."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ses_kit.common.emf import emit_metrics
from ses_kit.common.timewin import day_windows, local_midnight
from ses_kit.export.planner import DONE, FAILED, Context, run_slice

logger = logging.getLogger(__name__)

_KEYS = {"name", "archive_id", "bucket", "prefix"}
_WHOLE = re.compile(r"^[0-9]+(\.0+)?$")


def whole_number(name: str, raw: str) -> int:
    """A setting read from the environment that must be a whole number.

    CloudFormation hands a Number parameter over as text and accepts 2.5 for it, so the text is
    checked here: "5" and "5.0" are fine, anything else stops the run with a message that names the setting.
    """
    raw = raw.strip()
    if not _WHOLE.match(raw):
        raise ValueError("%s must be a whole number, got %r" % (name, raw))
    return int(raw.split(".")[0])


def hours(name: str, raw: str) -> float:
    """A setting read from the environment that is a number of hours, fractions allowed (2.5 is two and a half hours)."""
    raw = raw.strip()
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise ValueError("%s must be a number of hours of zero or more, got %r" % (name, raw))
    return value


@dataclass(frozen=True)
class ArchiveConfig:
    name: str
    archive_id: str
    bucket: str
    prefix: str


def parse_archives(raw: str):
    data = json.loads(raw)
    if not isinstance(data, list) or not data:
        raise ValueError("ARCHIVES must be a non-empty JSON list")
    archives, names, ids = [], set(), set()
    for entry in data:
        if not isinstance(entry, dict):
            raise ValueError("each archive must be a JSON object")
        if set(entry) != _KEYS:
            raise ValueError("each archive needs exactly the keys %s" % sorted(_KEYS))
        if not all(isinstance(v, str) and v for v in entry.values()):
            raise ValueError("every archive value must be a non-empty string")
        if entry["name"] in names or entry["archive_id"] in ids:
            raise ValueError("archive name and archive_id must be unique")
        names.add(entry["name"])
        ids.add(entry["archive_id"])
        archives.append(ArchiveConfig(**entry))
    return archives


def s3_location(cfg, tz, day_start, day_end, start, end, suffix="") -> str:
    from zoneinfo import ZoneInfo

    day = day_start.astimezone(ZoneInfo(tz))
    base = "s3://%s/%s/%04d/%02d/%02d%s/" % (cfg.bucket, cfg.prefix.strip("/"), day.year, day.month, day.day, suffix)
    if (start, end) == (day_start, day_end):
        return base
    return "%sslice-%sZ-%sZ/" % (base, start.astimezone(timezone.utc).strftime("%H%M%S"),
                                 end.astimezone(timezone.utc).strftime("%H%M%S"))


def process_archive(cfg, *, api, store, now, tz, alert, sleep, clock, deadline, max_results,
                    lookback_days=1, namespace="", suffix="", settle_hours=2, counter=None) -> dict:
    """Export every finished local day, oldest first.

    A day is exported only when ``now >= day_end + settle_hours``: archiving is asynchronous, so
    the last messages of a day can still be on their way in just after midnight.
    """
    key = namespace + cfg.archive_id
    cursor = store.get_cursor(key)
    if cursor is None:
        # Persist the start so a failed first window is retried, not skipped, on the next run.
        cursor = local_midnight(now - timedelta(days=lookback_days), tz)
        store.set_cursor(key, cursor)
    windows = day_windows(cursor, now - timedelta(hours=settle_hours), tz, max_days=3660)
    completed, failed = 0, False
    for day_start, day_end in windows:
        ctx = Context(
            api=api, store=store, archive_key=key,
            uri_for=lambda s, e, ds=day_start, de=day_end: s3_location(cfg, tz, ds, de, s, e, suffix),
            max_results=max_results, alert=alert, sleep=sleep, clock=clock, deadline=deadline,
            exported_count=counter,
        )
        result = run_slice(ctx, day_start, day_end)
        if result != DONE:
            failed = result == FAILED
            break
        store.set_cursor(key, day_end)
        completed += 1
    return {"windows": len(windows), "completed": completed, "days_behind": len(windows) - completed, "failed": failed}


def run_all(archives, *, make_api, store, now, tz, alert, sleep, clock, deadline, max_results,
            lookback_days=1, settle_hours=2, emit=emit_metrics, counter=None) -> dict:
    """Process every archive. One archive failing never stops the others.

    The alert and the final error carry the exception type name only, never its message.
    """
    summary, failures = {}, []
    for cfg in archives:
        try:
            result = process_archive(
                cfg, api=make_api(cfg), store=store, now=now, tz=tz, alert=alert, sleep=sleep, clock=clock,
                deadline=deadline, max_results=max_results, lookback_days=lookback_days,
                settle_hours=settle_hours, counter=counter)
        except Exception as exc:  # one archive must not block the other
            logger.exception("export failed for archive %s", cfg.name)
            failures.append(cfg.name)
            summary[cfg.name] = {"error": type(exc).__name__}
            try:
                alert("Export for archive %s stopped with %s. Check the exporter logs." % (cfg.name, type(exc).__name__))
            except Exception as alert_exc:  # alerting must not stop the remaining archives either
                logger.warning("alert delivery failed for archive %s (%s)", cfg.name, type(alert_exc).__name__)
            continue
        emit("SesKit/Export", {"DaysBehind": (result["days_behind"], "Count")}, {"Archive": cfg.name})
        summary[cfg.name] = result
    if failures:
        raise RuntimeError("Export failed for archive(s): %s" % ", ".join(failures))
    return summary


def lambda_handler(event, context):
    import boto3

    from ses_kit.export.api import MailManagerExportApi
    from ses_kit.export.counter import S3ExportCounter
    from ses_kit.export.store import ExportStore

    sns, topic = boto3.client("sns"), os.environ["TOPIC_ARN"]

    def alert(text):
        sns.publish(TopicArn=topic, Subject="SES archive export needs attention", Message=text[:4000])

    return run_all(
        parse_archives(os.environ["ARCHIVES"]),
        make_api=lambda cfg: MailManagerExportApi(cfg.archive_id),
        store=ExportStore(os.environ["TABLE"]),
        now=datetime.now(timezone.utc),
        tz=os.environ.get("TIMEZONE", "Asia/Shanghai"),
        alert=alert, sleep=time.sleep, clock=time.monotonic,
        deadline=time.monotonic() + context.get_remaining_time_in_millis() / 1000.0 - 60,
        max_results=whole_number("MAX_RESULTS", os.environ.get("MAX_RESULTS", "250000")),
        lookback_days=whole_number("LOOKBACK_DAYS", os.environ.get("LOOKBACK_DAYS", "1")),
        settle_hours=hours("SETTLE_HOURS", os.environ.get("SETTLE_HOURS", "2")),
        counter=S3ExportCounter(s3=boto3.client("s3")),
    )
