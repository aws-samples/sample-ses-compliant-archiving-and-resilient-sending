# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from datetime import datetime, timedelta, timezone

import pytest

from ses_kit.export.planner import DONE, FAILED, PENDING, Context, is_too_many, run_slice, slice_key

UTC = timezone.utc
START = datetime(2026, 5, 20, 16, 0, tzinfo=UTC)
END = START + timedelta(hours=24)
TOO_MANY = "Too many messages match the search filter. Restrict the export by updating the filter."


class FakeStore:
    def __init__(self):
        self.items = {}

    def get_slice(self, archive_key, key):
        return self.items.get((archive_key, key))

    def put_slice(self, archive_key, key, item):
        self.items[(archive_key, key)] = dict(item)


class FakeApi:
    """outcomes are consumed one per start(): 'ok', 'hang', or ('fail', message)."""

    def __init__(self, outcomes):
        self.outcomes, self.started, self.by_id = list(outcomes), [], {}
        self.status_calls = 0

    def start(self, start, end, s3_uri, max_results):
        export_id = "e%d" % len(self.started)
        self.started.append((start, end, s3_uri, max_results))
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        self.by_id[export_id] = outcome
        return export_id

    def status(self, export_id):
        self.status_calls += 1
        if self.status_calls > 1000:
            raise AssertionError("status polled more than 1000 times: the poll loop does not stop")
        outcome = self.by_id[export_id]
        if outcome == "ok":
            return "COMPLETED", None
        if outcome == "hang":
            return "PROCESSING", None
        if outcome == "cancel":
            return "CANCELLED", None
        if outcome == "weird":
            return "QUEUED_FOR_REVIEW", None
        return "FAILED", outcome[1]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def make(outcomes, deadline=1000.0, store=None):
    clock, alerts = Clock(), []
    store = store or FakeStore()
    api = FakeApi(outcomes)
    ctx = Context(
        api=api, store=store, archive_key="a-1",
        uri_for=lambda s, e: "s3://amzn-s3-demo-bucket/p/%s/" % slice_key(s, e).replace("/", "_"),
        max_results=50000, alert=alerts.append, sleep=clock.sleep, clock=clock, deadline=deadline,
    )
    return ctx, api, store, alerts


def test_slice_key_is_utc_and_sortable():
    assert slice_key(START, END) == "20260520T160000Z/20260521T160000Z"


def test_is_too_many_matches_the_observed_message():
    assert is_too_many(TOO_MANY)
    assert not is_too_many("Access denied")
    assert not is_too_many(None)


def test_one_slice_completes():
    ctx, api, store, _ = make(["ok"])
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 1 and api.started[0][3] == 50000
    assert store.items[("a-1", slice_key(START, END))]["status"] == "COMPLETED"


def test_slice_key_normalises_other_offsets_to_utc():
    plus8 = timezone(timedelta(hours=8))
    assert slice_key(START.astimezone(plus8), END.astimezone(plus8)) == slice_key(START, END)


def test_a_completed_slice_is_not_exported_again():
    store = FakeStore()
    store.put_slice("a-1", slice_key(START, END), {"status": "COMPLETED", "attempts": 0})
    ctx, api, _, _ = make([], store=store)
    assert run_slice(ctx, START, END) == DONE
    assert api.started == [] and api.status_calls == 0


def test_a_submitted_record_is_resumed_not_resubmitted():
    store = FakeStore()
    store.put_slice("a-1", slice_key(START, END), {"status": "SUBMITTED", "export_id": "e9", "attempts": 0})
    ctx, api, _, _ = make([], store=store)
    api.by_id["e9"] = "ok"
    assert run_slice(ctx, START, END) == DONE
    assert api.started == []


def test_too_many_messages_splits_in_half_and_completes():
    ctx, api, store, alerts = make([("fail", TOO_MANY), "ok", "ok"])
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 3
    middle = START + timedelta(hours=12)
    assert (api.started[1][0], api.started[1][1]) == (START, middle)
    assert (api.started[2][0], api.started[2][1]) == (middle, END)
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SPLIT"
    assert alerts == []


def test_split_state_resumes_without_redoing_the_finished_half():
    store = FakeStore()
    middle = START + timedelta(hours=12)
    store.put_slice("a-1", slice_key(START, END), {"status": "SPLIT", "attempts": 0})
    store.put_slice("a-1", slice_key(START, middle), {"status": "COMPLETED", "attempts": 0})
    ctx, api, _, _ = make(["ok"], store=store)
    assert run_slice(ctx, START, END) == DONE
    assert [(s, e) for s, e, _, _ in api.started] == [(middle, END)]


def test_gives_up_at_one_minute_and_alerts():
    three_minutes_end = START + timedelta(minutes=3)
    ctx, api, store, alerts = make([("fail", TOO_MANY)] * 10)
    assert run_slice(ctx, START, three_minutes_end) == FAILED
    assert len(alerts) == 1 and "20260520T160000Z" in alerts[0]
    statuses = {v["status"] for v in store.items.values()}
    assert "FAILED_FINAL" in statuses


def test_a_failed_final_slice_stays_failed():
    store = FakeStore()
    store.put_slice("a-1", slice_key(START, END), {"status": "FAILED_FINAL", "attempts": 3})
    ctx, api, _, _ = make([], store=store)
    assert run_slice(ctx, START, END) == FAILED
    assert api.started == []


def test_other_failures_retry_on_later_invocations_then_give_up():
    ctx, api, store, alerts = make([("fail", "Access denied")] * 3)
    assert run_slice(ctx, START, END) == PENDING
    assert store.items[("a-1", slice_key(START, END))]["attempts"] == 1
    assert run_slice(ctx, START, END) == PENDING
    assert alerts == []
    assert run_slice(ctx, START, END) == FAILED
    assert len(alerts) == 1 and len(api.started) == 3


def test_out_of_time_returns_pending_and_keeps_the_record():
    ctx, api, store, _ = make(["hang"], deadline=12.0)
    assert run_slice(ctx, START, END) == PENDING
    record = store.items[("a-1", slice_key(START, END))]
    assert record["status"] == "SUBMITTED" and record["export_id"] == "e0"


def test_a_failed_half_stops_the_other_half_from_starting():
    ctx, api, _, _ = make([("fail", TOO_MANY), ("fail", TOO_MANY), "ok"])
    end = START + timedelta(minutes=2)
    assert run_slice(ctx, START, end) == FAILED
    assert len(api.started) == 2


def test_a_pending_half_keeps_the_parent_pending_even_if_the_other_half_is_done():
    store = FakeStore()
    middle = START + timedelta(hours=12)
    store.put_slice("a-1", slice_key(START, END), {"status": "SPLIT", "attempts": 0})
    store.put_slice("a-1", slice_key(middle, END), {"status": "COMPLETED", "attempts": 0})
    ctx, api, store, _ = make(["hang"], deadline=12.0, store=store)
    assert run_slice(ctx, START, END) == PENDING
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SPLIT"
    assert store.items[("a-1", slice_key(START, middle))]["status"] == "SUBMITTED"
    api.by_id["e0"] = "ok"
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 1


def test_split_with_a_hung_first_half_resumes_without_a_new_export():
    ctx, api, store, _ = make([("fail", TOO_MANY), "hang", "ok"], deadline=12.0)
    assert run_slice(ctx, START, END) == PENDING
    assert len(api.started) == 2
    middle = START + timedelta(hours=12)
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SPLIT"
    assert store.items[("a-1", slice_key(START, middle))]["status"] == "SUBMITTED"
    api.by_id["e1"] = "ok"
    ctx.deadline = 1000.0
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 3
    assert [(s, e) for s, e, _, _ in api.started][1:] == [(START, middle), (middle, END)]


def test_no_new_export_starts_after_the_deadline():
    ctx, api, store, _ = make(["ok"], deadline=10.0)
    ctx.clock = lambda: 10.0
    assert run_slice(ctx, START, END) == PENDING
    assert api.started == [] and api.status_calls == 0
    assert ("a-1", slice_key(START, END)) not in store.items


def test_an_empty_error_still_gives_a_readable_alert():
    ctx, _, _, alerts = make([("fail", "")] * 3)
    ctx.max_attempts = 1
    assert run_slice(ctx, START, END) == FAILED
    assert "no error message" in alerts[0] and ": . " not in alerts[0]


def test_a_cancelled_export_is_a_retriable_failure():
    ctx, api, store, alerts = make(["cancel"] * 3)
    assert run_slice(ctx, START, END) == PENDING
    assert run_slice(ctx, START, END) == PENDING
    assert alerts == []
    assert run_slice(ctx, START, END) == FAILED
    assert len(api.started) == 3
    record = store.items[("a-1", slice_key(START, END))]
    assert record["status"] == "FAILED_FINAL" and record["error"] == "no error message"
    assert "no error message" in alerts[0]


def test_an_unknown_state_is_treated_as_in_progress():
    ctx, api, store, alerts = make(["weird"], deadline=12.0)
    assert run_slice(ctx, START, END) == PENDING
    assert alerts == []
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SUBMITTED"
    assert len(api.started) == 1


def test_a_done_first_half_with_a_pending_second_half_keeps_the_parent_pending():
    store = FakeStore()
    middle = START + timedelta(hours=12)
    store.put_slice("a-1", slice_key(START, END), {"status": "SPLIT", "attempts": 0})
    store.put_slice("a-1", slice_key(START, middle), {"status": "COMPLETED", "attempts": 0})
    ctx, api, store, _ = make(["hang"], deadline=12.0, store=store)
    assert run_slice(ctx, START, END) == PENDING
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SPLIT"
    assert store.items[("a-1", slice_key(middle, END))]["status"] == "SUBMITTED"
    assert [(s, e) for s, e, _, _ in api.started] == [(middle, END)]


def test_a_submitted_record_still_resolves_when_the_deadline_has_already_passed():
    store = FakeStore()
    store.put_slice("a-1", slice_key(START, END), {"status": "SUBMITTED", "export_id": "e9", "attempts": 0})
    ctx, api, store, _ = make([], deadline=10.0, store=store)
    ctx.clock = lambda: 500.0
    api.by_id["e9"] = "ok"
    assert run_slice(ctx, START, END) == DONE
    assert store.items[("a-1", slice_key(START, END))]["status"] == "COMPLETED"
    assert api.started == []


def test_a_submitted_record_that_is_still_running_after_the_deadline_stays_pending():
    store = FakeStore()
    store.put_slice("a-1", slice_key(START, END), {"status": "SUBMITTED", "export_id": "e9", "attempts": 0})
    ctx, api, store, _ = make([], deadline=10.0, store=store)
    ctx.clock = lambda: 500.0
    api.by_id["e9"] = "hang"
    assert run_slice(ctx, START, END) == PENDING
    assert api.status_calls == 1


class FakeCounter:
    """Answers like the S3 listing: the .eml count of one export id (default 0)."""

    def __init__(self, counts):
        self.counts, self.calls = dict(counts), []

    def __call__(self, uri, export_id):
        self.calls.append((uri, export_id))
        value = self.counts.get(export_id, 0)
        if isinstance(value, Exception):
            raise value
        return value


def test_a_count_below_max_results_is_complete():
    ctx, api, store, alerts = make(["ok"])
    ctx.max_results = 1000
    ctx.exported_count = FakeCounter({"e0": 999})
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 1 and alerts == []
    assert store.items[("a-1", slice_key(START, END))]["status"] == "COMPLETED"
    assert ctx.exported_count.calls == [(api.started[0][2], "e0")]


def test_a_truncated_export_is_split_and_the_halves_complete():
    ctx, api, store, alerts = make(["ok", "ok", "ok"])
    ctx.max_results = 1000
    ctx.exported_count = FakeCounter({"e0": 1001})
    assert run_slice(ctx, START, END) == DONE
    middle = START + timedelta(hours=12)
    assert [(s, e) for s, e, _, _ in api.started] == [(START, END), (START, middle), (middle, END)]
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SPLIT"
    assert alerts == []


def test_a_count_of_exactly_max_results_is_treated_as_truncated():
    ctx, api, store, _ = make(["ok", "ok", "ok"])
    ctx.max_results = 1000
    ctx.exported_count = FakeCounter({"e0": 1000})
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 3
    assert store.items[("a-1", slice_key(START, END))]["status"] == "SPLIT"


def test_a_truncated_half_is_split_again():
    ctx, api, store, _ = make(["ok"] * 5)
    ctx.max_results = 10
    ctx.exported_count = FakeCounter({"e0": 11, "e1": 11})
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 5


def test_a_truncated_floor_slice_fails_final_with_the_documented_alert():
    end = START + timedelta(minutes=1)
    ctx, api, store, alerts = make(["ok"])
    ctx.max_results = 5
    ctx.exported_count = FakeCounter({"e0": 6})
    assert run_slice(ctx, START, end) == FAILED
    record = store.items[("a-1", slice_key(START, end))]
    assert record["status"] == "FAILED_FINAL"
    expected = "export of %s hit MaxResults (5 messages) and the range cannot be split further" % slice_key(START, end)
    assert record["error"] == expected
    assert len(alerts) == 1 and expected in alerts[0]
    assert len(api.started) == 1


def test_without_a_counter_a_completed_export_is_done_as_before():
    ctx, api, store, alerts = make(["ok"])
    assert ctx.exported_count is None
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 1 and alerts == []


def test_a_counter_that_raises_propagates_and_keeps_the_record_resumable():
    ctx, api, store, _ = make(["ok"])
    ctx.exported_count = FakeCounter({"e0": RuntimeError("list failed")})
    with pytest.raises(RuntimeError, match="list failed"):
        run_slice(ctx, START, END)
    record = store.items[("a-1", slice_key(START, END))]
    assert record["status"] == "SUBMITTED" and record["export_id"] == "e0"
    ctx.exported_count = FakeCounter({"e0": 3})
    assert run_slice(ctx, START, END) == DONE
    assert len(api.started) == 1
