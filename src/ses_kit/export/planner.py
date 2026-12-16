# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Export one time range, splitting it in half whenever the service says it is too big.

State lives in a store keyed by (archive, slice) so an invocation that runs out of
time, or crashes, resumes instead of starting over. A slice is never skipped: it ends
either COMPLETED or FAILED_FINAL (which raises an alert and blocks the cursor).

The service does not report an export that stopped at MaxResults as a failure, so when a counter
is given the planner counts the exported messages and splits the range if the count reached MaxResults.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
from typing import Callable

from ses_kit.common.timewin import can_split, split_half

DONE, PENDING, FAILED = "done", "pending", "failed"
TOO_MANY_MARKERS = ("too many messages",)
_TERMINAL_FAILURES = ("FAILED", "CANCELLED")


def slice_key(start, end) -> str:
    fmt = "%Y%m%dT%H%M%SZ"
    utc = timezone.utc
    return "%s/%s" % (start.astimezone(utc).strftime(fmt), end.astimezone(utc).strftime(fmt))


def is_too_many(message) -> bool:
    text = (message or "").lower()
    return any(marker in text for marker in TOO_MANY_MARKERS)


@dataclass
class Context:
    api: object
    store: object
    archive_key: str
    uri_for: Callable
    max_results: int
    alert: Callable
    sleep: Callable
    clock: Callable
    deadline: float
    poll_seconds: float = 5.0
    max_attempts: int = 3
    # (uri, export_id) -> number of .eml objects the service wrote. None means no check.
    exported_count: Callable | None = None


def _save(ctx, key, record):
    ctx.store.put_slice(ctx.archive_key, key, record)


def _fail_final(ctx, key, record, reason):
    record.update(status="FAILED_FINAL", error=(reason or "no error message")[:300])
    _save(ctx, key, record)
    ctx.alert(
        "Export slice %s failed permanently for archive %s: %s. "
        "The cursor will not move until this slice is fixed. Delete its record to retry."
        % (key, ctx.archive_key, record["error"])
    )
    return FAILED


def _truncated(ctx, start, end, record) -> bool:
    """True when the service stopped at MaxResults.

    Measured: with more matches than MaxResults the export still ends COMPLETED, without an error,
    holding MaxResults + 1 messages. A count at or above MaxResults is therefore never trusted.
    An exception from the counter propagates: the record stays SUBMITTED and the next run checks again.
    """
    if ctx.exported_count is None:
        return False
    return ctx.exported_count(ctx.uri_for(start, end), record["export_id"]) >= ctx.max_results


def run_slice(ctx: Context, start, end) -> str:
    key = slice_key(start, end)
    record = ctx.store.get_slice(ctx.archive_key, key) or {"status": "NEW", "attempts": 0}
    status = record["status"]
    if status == "COMPLETED":
        return DONE
    if status == "FAILED_FINAL":
        return FAILED
    if status == "SPLIT":
        return _run_halves(ctx, start, end)
    if not record.get("export_id"):
        if ctx.clock() >= ctx.deadline:
            return PENDING
        record["export_id"] = ctx.api.start(start, end, ctx.uri_for(start, end), ctx.max_results)
        record["status"] = "SUBMITTED"
        _save(ctx, key, record)
    while True:
        state, error = ctx.api.status(record["export_id"])
        if state == "COMPLETED":
            if _truncated(ctx, start, end, record):
                # The objects of the truncated export stay in S3: they are a duplicate source, never deleted.
                if not can_split(start, end):
                    return _fail_final(ctx, key, record, (
                        "export of %s hit MaxResults (%d messages) and the range cannot be split further"
                        % (key, ctx.max_results)))
                record["status"] = "SPLIT"
                _save(ctx, key, record)
                return _run_halves(ctx, start, end)
            record["status"] = "COMPLETED"
            _save(ctx, key, record)
            return DONE
        if state in _TERMINAL_FAILURES:
            if is_too_many(error):
                if not can_split(start, end):
                    return _fail_final(ctx, key, record, error)
                record["status"] = "SPLIT"
                _save(ctx, key, record)
                return _run_halves(ctx, start, end)
            record["attempts"] = record.get("attempts", 0) + 1
            if record["attempts"] >= ctx.max_attempts:
                return _fail_final(ctx, key, record, error)
            record.update(status="NEW", export_id=None)
            _save(ctx, key, record)
            return PENDING
        if ctx.clock() >= ctx.deadline:
            return PENDING
        ctx.sleep(ctx.poll_seconds)


def _run_halves(ctx, start, end) -> str:
    (a_start, a_end), (b_start, b_end) = split_half(start, end)
    first = run_slice(ctx, a_start, a_end)
    if first == FAILED:
        return FAILED
    second = run_slice(ctx, b_start, b_end)
    if second == FAILED:
        return FAILED
    return DONE if first == second == DONE else PENDING
