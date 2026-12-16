# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from ses_kit.export.exporter import ArchiveConfig, parse_archives, process_archive, run_all, s3_location
from ses_kit.export.planner import slice_key

UTC = timezone.utc
TZ = "Asia/Shanghai"
CFG = ArchiveConfig("hk", "a-1", "amzn-s3-demo-bucket", "hk-customers")
DAY_START = datetime(2026, 5, 20, 16, 0, tzinfo=UTC)  # 2026-05-21 00:00 local
DAY_END = DAY_START + timedelta(hours=24)


class FakeStore:
    def __init__(self, cursor=None):
        self.cursor, self.slices = cursor, {}

    def get_cursor(self, archive_key):
        return self.cursor

    def set_cursor(self, archive_key, value):
        self.cursor = value

    def get_slice(self, archive_key, key):
        return self.slices.get((archive_key, key))

    def put_slice(self, archive_key, key, item):
        self.slices[(archive_key, key)] = dict(item)


class FakeApi:
    def __init__(self, outcomes=()):
        self.outcomes, self.started = list(outcomes), []

    def start(self, start, end, s3_uri, max_results):
        self.started.append((start, end, s3_uri))
        return "e%d" % len(self.started)

    def status(self, export_id):
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        return ("COMPLETED", None) if outcome == "ok" else ("FAILED", outcome)


def run(store, api, now, alert=None, **kw):
    ticks = [0.0]
    kw.setdefault("settle_hours", 0)  # the settle delay has its own tests below
    return process_archive(
        CFG, api=api, store=store, now=now, tz=TZ, alert=alert or (lambda text: None),
        sleep=lambda s: ticks.__setitem__(0, ticks[0] + s), clock=lambda: ticks[0], deadline=1e9,
        **{"max_results": 50000, **kw})


def test_s3_location_whole_day_and_slice_and_fixed():
    assert s3_location(CFG, TZ, DAY_START, DAY_END, DAY_START, DAY_END) == "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21/"
    half = DAY_START + timedelta(hours=12)
    assert s3_location(CFG, TZ, DAY_START, DAY_END, half, DAY_END) == (
        "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21/slice-040000Z-160000Z/")
    assert s3_location(CFG, TZ, DAY_START, DAY_END, DAY_START, DAY_END, suffix=".fixed") == (
        "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/")


def test_first_run_defaults_to_yesterday_and_moves_the_cursor():
    store, api = FakeStore(), FakeApi()
    now = datetime(2026, 5, 21, 16, 30, tzinfo=UTC)  # 2026-05-22 00:30 local
    result = run(store, api, now)
    assert result == {"windows": 1, "completed": 1, "days_behind": 0, "failed": False}
    assert api.started[0][:2] == (DAY_START, DAY_END)
    assert store.cursor == DAY_END


def test_a_window_that_ended_one_hour_ago_waits_for_a_two_hour_settle_delay():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    now = DAY_END + timedelta(hours=1)
    result = run(store, api, now, settle_hours=2)
    assert result == {"windows": 0, "completed": 0, "days_behind": 0, "failed": False}
    assert api.started == [] and store.cursor == DAY_START


def test_the_same_window_is_exported_with_no_settle_delay():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    result = run(store, api, DAY_END + timedelta(hours=1), settle_hours=0)
    assert result["completed"] == 1 and api.started[0][:2] == (DAY_START, DAY_END)


def test_the_window_is_exported_once_the_settle_delay_has_passed():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    run(store, api, DAY_END + timedelta(hours=2), settle_hours=2)
    assert api.started[0][:2] == (DAY_START, DAY_END)


def test_the_settle_delay_defaults_to_two_hours():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    ticks = [0.0]
    kwargs = dict(
        api=api, store=store, tz=TZ, alert=lambda text: None, sleep=lambda s: None, clock=lambda: ticks[0],
        deadline=1e9, max_results=1000)
    process_archive(CFG, now=DAY_END + timedelta(minutes=119), **kwargs)
    assert api.started == []
    process_archive(CFG, now=DAY_END + timedelta(minutes=120), **kwargs)
    assert len(api.started) == 1


def test_days_behind_counts_only_windows_that_are_old_enough():
    store, api = FakeStore(cursor=DAY_START), FakeApi(["internal error"])
    now = DAY_END + timedelta(days=1, hours=1)  # the second day ended one hour ago: still settling
    result = run(store, api, now, settle_hours=2)
    assert result["windows"] == 1 and result["days_behind"] == 1


def test_the_first_run_start_is_not_shifted_by_the_settle_delay():
    store, api = FakeStore(), FakeApi()
    run(store, api, datetime(2026, 5, 21, 16, 30, tzinfo=UTC) + timedelta(hours=1), settle_hours=2)
    assert store.cursor == DAY_START  # now - 1 day is still 2026-05-21 local: the window is not due yet


def test_a_late_run_still_exports_the_same_day_window():
    now = datetime(2026, 5, 22, 3, 0, tzinfo=UTC)  # 11:00 local, hours after the usual time
    api = FakeApi()
    run(FakeStore(cursor=DAY_START), api, now)
    assert api.started[0][:2] == (DAY_START, DAY_END)


def test_catches_up_several_days_in_order():
    api, store = FakeApi(), FakeStore(cursor=DAY_START)
    now = datetime(2026, 5, 24, 1, 0, tzinfo=UTC)
    result = run(store, api, now)
    assert result["completed"] == 3 and result["days_behind"] == 0
    assert [s for s, _, _ in api.started] == [DAY_START + timedelta(days=i) for i in range(3)]


def test_nothing_to_do_before_the_day_is_over():
    api, store = FakeApi(), FakeStore(cursor=DAY_END)
    result = run(store, api, datetime(2026, 5, 21, 20, 0, tzinfo=UTC))
    assert result["windows"] == 0 and api.started == []


def test_a_failed_day_blocks_the_cursor_and_reports_days_behind():
    alerts = []
    api = FakeApi(["Too many messages match the search filter."] * 20)
    store = FakeStore(cursor=DAY_START)
    result = run(store, api, datetime(2026, 5, 23, 1, 0, tzinfo=UTC), alert=alerts.append)
    assert result["failed"] is True and result["completed"] == 0 and result["days_behind"] == 2
    assert store.cursor == DAY_START and alerts


def test_namespace_keeps_backfill_state_apart():
    store, api = FakeStore(cursor=None), FakeApi()
    run(store, api, datetime(2026, 5, 21, 16, 30, tzinfo=UTC), namespace="fixed:", suffix=".fixed")
    assert all(k[0].startswith("fixed:") for k in store.slices)
    assert api.started[0][2].endswith("/2026/05/21.fixed/")


def test_parse_archives_accepts_a_list_and_rejects_unknown_keys():
    raw = json.dumps([{"name": "hk", "archive_id": "a-1", "bucket": "amzn-s3-demo-bucket", "prefix": "p"}])
    assert parse_archives(raw) == [ArchiveConfig("hk", "a-1", "amzn-s3-demo-bucket", "p")]
    with pytest.raises(ValueError):
        parse_archives(json.dumps([{"name": "hk", "archive_id": "a-1", "bucket": "amzn-s3-demo-bucket", "prefix": "p", "extra": 1}]))
    with pytest.raises(ValueError):
        parse_archives(json.dumps([{"name": "hk"}]))
    with pytest.raises(ValueError):
        parse_archives("{}")


def test_a_passed_deadline_is_pending_not_failed_and_keeps_the_cursor():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    result = process_archive(
        CFG, api=api, store=store, now=datetime(2026, 5, 23, 1, 0, tzinfo=UTC), tz=TZ,
        alert=lambda text: None, sleep=lambda s: None, clock=lambda: 10.0, deadline=10.0, max_results=50000)
    assert result == {"windows": 2, "completed": 0, "days_behind": 2, "failed": False}
    assert store.cursor == DAY_START and api.started == []


def test_a_transient_failure_is_pending_and_keeps_the_cursor():
    store, api = FakeStore(cursor=DAY_START), FakeApi(["internal error"])
    result = run(store, api, datetime(2026, 5, 22, 1, 0, tzinfo=UTC))
    assert result["failed"] is False and result["days_behind"] == 1
    assert store.cursor == DAY_START


def _two_archives():
    return [ArchiveConfig("sg", "a-sg", "amzn-s3-demo-bucket", "p"), ArchiveConfig("hk", "a-hk", "amzn-s3-demo-bucket", "p")]


def _run_all(archives, make_api, store, alerts, metrics, **kw):
    kw.setdefault("settle_hours", 0)
    return run_all(
        archives, make_api=make_api, store=store, now=datetime(2026, 5, 21, 16, 30, tzinfo=UTC), tz=TZ,
        alert=alerts.append, sleep=lambda s: None, clock=lambda: 0.0, deadline=1e9, max_results=50000,
        emit=lambda ns, m, d: metrics.append((ns, m, d)), **kw)


def test_run_all_returns_the_summary_and_emits_one_metric_per_archive():
    store, alerts, metrics = FakeStore(), [], []
    summary = _run_all(_two_archives(), lambda cfg: FakeApi(), store, alerts, metrics)
    assert set(summary) == {"sg", "hk"} and summary["hk"]["days_behind"] == 0
    assert [m[2] for m in metrics] == [{"Archive": "sg"}, {"Archive": "hk"}] and alerts == []


def test_one_archive_raising_does_not_stop_the_other_and_the_run_still_fails():
    class Boom(Exception):
        pass

    class BrokenApi(FakeApi):
        def start(self, start, end, s3_uri, max_results):
            raise Boom("customer@example.com should never be echoed")

    apis = {"a-sg": BrokenApi(), "a-hk": FakeApi()}
    store, alerts, metrics = FakeStore(), [], []
    with pytest.raises(RuntimeError) as caught:
        _run_all(_two_archives(), lambda cfg: apis[cfg.archive_id], store, alerts, metrics)
    assert apis["a-hk"].started, "the second archive must still be processed"
    assert [m[2] for m in metrics] == [{"Archive": "hk"}]
    assert len(alerts) == 1 and "Boom" in alerts[0] and "sg" in alerts[0]
    assert "customer@example.com" not in alerts[0] + str(caught.value)
    assert "sg" in str(caught.value) and "hk" not in str(caught.value)


def test_a_failing_alert_does_not_stop_the_run():
    apis = {"a-hk": FakeApi()}
    store, metrics = FakeStore(), []

    def make_api(cfg):
        if cfg.archive_id == "a-sg":
            raise KeyError("x")
        return apis[cfg.archive_id]

    def bad_alert(text):
        raise OSError("sns down")

    with pytest.raises(RuntimeError):
        run_all(_two_archives(), make_api=make_api, store=store, now=datetime(2026, 5, 21, 16, 30, tzinfo=UTC),
                tz=TZ, alert=bad_alert, sleep=lambda s: None, clock=lambda: 0.0, deadline=1e9, max_results=1,
                settle_hours=0, emit=lambda ns, m, d: metrics.append(d))
    assert apis["a-hk"].started and store.cursor == DAY_END
    assert metrics == [{"Archive": "hk"}]


def test_the_traceback_is_logged_while_alert_and_error_stay_free_of_the_message(caplog):
    class BrokenApi(FakeApi):
        def start(self, start, end, s3_uri, max_results):
            raise ValueError("customer@example.com should never be echoed")

    store, alerts = FakeStore(), []
    with caplog.at_level(logging.ERROR, logger="ses_kit.export.exporter"):
        with pytest.raises(RuntimeError) as caught:
            _run_all(_two_archives()[:1], lambda cfg: BrokenApi(), store, alerts, [])
    records = [r for r in caplog.records if r.exc_info]
    assert len(records) == 1 and records[0].exc_info[0] is ValueError
    assert "sg" in records[0].getMessage()
    assert "customer@example.com" not in alerts[0] + str(caught.value)
    assert str(caught.value) == "Export failed for archive(s): sg"


def test_first_run_that_is_pending_retries_the_earliest_day_on_the_next_run():
    store = FakeStore()
    first_now = datetime(2026, 5, 21, 16, 30, tzinfo=UTC)  # 2026-05-22 00:30 local
    result = run(store, FakeApi(["internal error"]), first_now)
    assert result["completed"] == 0 and result["failed"] is False
    assert store.cursor == DAY_START
    second = FakeApi()
    run(store, second, first_now + timedelta(days=1))
    assert second.started[0][:2] == (DAY_START, DAY_END)
    assert store.cursor == DAY_START + timedelta(days=2)


def test_first_run_that_fails_for_good_keeps_blocking_the_original_day():
    store = FakeStore()
    first_now = datetime(2026, 5, 21, 16, 30, tzinfo=UTC)
    result = run(store, FakeApi(["Too many messages match the search filter."] * 20), first_now)
    assert result["failed"] is True and result["completed"] == 0
    assert store.cursor == DAY_START
    second, alerts = FakeApi(), []
    result = run(store, second, first_now + timedelta(days=1), alert=alerts.append)
    assert result["failed"] is True and result["windows"] == 2 and result["days_behind"] == 2
    assert second.started == [] and store.cursor == DAY_START


def test_first_run_with_a_passed_deadline_still_persists_the_start():
    store, api = FakeStore(), FakeApi()
    result = process_archive(
        CFG, api=api, store=store, now=datetime(2026, 5, 21, 16, 30, tzinfo=UTC), tz=TZ,
        alert=lambda text: None, sleep=lambda s: None, clock=lambda: 10.0, deadline=10.0, max_results=50000, settle_hours=0)
    assert result["completed"] == 0 and result["days_behind"] == 1 and api.started == []
    assert store.cursor == DAY_START


def test_a_long_backlog_is_reported_in_full():
    cursor = DAY_START
    store, api = FakeStore(cursor=cursor), FakeApi()
    now = cursor + timedelta(days=40, hours=3)
    result = process_archive(
        CFG, api=api, store=store, now=now, tz=TZ, alert=lambda text: None, sleep=lambda s: None,
        clock=lambda: 10.0, deadline=10.0, max_results=50000)
    assert result == {"windows": 40, "completed": 0, "days_behind": 40, "failed": False}
    assert store.cursor == cursor and api.started == []


def test_partial_progress_keeps_the_cursor_at_the_last_finished_day():
    class SecondDayFails(FakeApi):
        def status(self, export_id):
            if len(self.started) >= 2:
                return ("FAILED", "Too many messages match the search filter.")
            return ("COMPLETED", None)

    store, alerts = FakeStore(cursor=DAY_START), []
    result = run(store, SecondDayFails(), datetime(2026, 5, 23, 1, 0, tzinfo=UTC), alert=alerts.append)
    assert result == {"windows": 2, "completed": 1, "days_behind": 1, "failed": True}
    assert store.cursor == DAY_END


def test_a_slice_crossing_utc_midnight_has_a_distinct_utc_marked_name():
    start, end = DAY_START + timedelta(hours=4), DAY_START + timedelta(hours=12)  # 20:00Z to 04:00Z next day
    crossing = s3_location(CFG, TZ, DAY_START, DAY_END, start, end)
    assert crossing == "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21/slice-200000Z-040000Z/"
    assert crossing != s3_location(CFG, TZ, DAY_START, DAY_END, end, DAY_END)


def _archive(**over):
    entry = {"name": "hk", "archive_id": "a-1", "bucket": "amzn-s3-demo-bucket", "prefix": "p"}
    entry.update(over)
    return entry


@pytest.mark.parametrize("entries", [
    ["hk"],
    [_archive(name=1)],
    [_archive(name="")],
    [_archive(bucket=None)],
    [_archive(prefix="")],
    [_archive(), _archive(archive_id="a-2")],
    [_archive(), _archive(name="sg")],
])
def test_parse_archives_rejects_bad_entries(entries):
    with pytest.raises(ValueError):
        parse_archives(json.dumps(entries))


def test_a_failing_alert_is_logged_by_type_name_only(caplog):
    import logging

    def bad_alert(text):
        raise OSError("sns down for customer@example.com")

    def make_api(cfg):
        raise KeyError("x")

    with caplog.at_level(logging.WARNING, logger="ses_kit.export.exporter"):
        with pytest.raises(RuntimeError):
            run_all(_two_archives()[:1], make_api=make_api, store=FakeStore(), now=datetime(2026, 5, 21, 16, 30, tzinfo=UTC),
                    tz=TZ, alert=bad_alert, sleep=lambda s: None, clock=lambda: 0.0, deadline=1e9, max_results=1,
                    emit=lambda ns, m, d: None)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == ["alert delivery failed for archive sg (OSError)"]
    assert not warnings[0].exc_info and "customer@example.com" not in caplog.text.split("alert delivery")[1]


def test_run_all_passes_the_settle_delay_on():
    store, alerts, metrics = FakeStore(cursor=DAY_START), [], []
    api = FakeApi()
    now = DAY_END + timedelta(hours=1)
    kw = dict(make_api=lambda cfg: api, store=store, now=now, tz=TZ, alert=alerts.append, sleep=lambda s: None,
              clock=lambda: 0.0, deadline=1e9, max_results=1000, emit=lambda ns, m, d: metrics.append(d))
    run_all([ArchiveConfig("sg", "a-sg", "amzn-s3-demo-bucket", "p")], settle_hours=2, **kw)
    assert api.started == []
    run_all([ArchiveConfig("sg", "a-sg", "amzn-s3-demo-bucket", "p")], settle_hours=0, **kw)
    assert len(api.started) == 1


class _Context:
    @staticmethod
    def get_remaining_time_in_millis():
        return 900000


def _call_handler(monkeypatch, env):
    import boto3

    from ses_kit.export import exporter as exporter_module

    captured = {}
    monkeypatch.setattr(boto3, "client", lambda *a, **k: object())
    monkeypatch.setattr(exporter_module, "ExportStore", lambda table: ("store", table), raising=False)
    monkeypatch.setattr(exporter_module, "run_all", lambda archives, **kw: captured.update(kw) or {})
    monkeypatch.setenv("TOPIC_ARN", "arn:aws:sns:ap-southeast-1:123456789012:example")
    monkeypatch.setenv("TABLE", "example-table")
    monkeypatch.setenv("ARCHIVES", json.dumps([{"name": "hk", "archive_id": "a-1", "bucket": "amzn-s3-demo-bucket", "prefix": "p"}]))
    for key in ("SETTLE_HOURS", "MAX_RESULTS", "LOOKBACK_DAYS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    exporter_module.lambda_handler({}, _Context())
    return captured


def test_lambda_handler_reads_settle_hours_and_max_results_from_the_environment(monkeypatch):
    kw = _call_handler(monkeypatch, {"SETTLE_HOURS": "5", "MAX_RESULTS": "777"})
    assert kw["settle_hours"] == 5 and kw["max_results"] == 777


def test_lambda_handler_accepts_a_fractional_settle_delay(monkeypatch):
    kw = _call_handler(monkeypatch, {"SETTLE_HOURS": "2.5"})
    assert kw["settle_hours"] == 2.5 and isinstance(kw["settle_hours"], float)


def test_lambda_handler_accepts_whole_numbers_written_with_a_decimal_point(monkeypatch):
    kw = _call_handler(monkeypatch, {"LOOKBACK_DAYS": "5.0", "MAX_RESULTS": "1000.0"})
    assert kw["lookback_days"] == 5 and isinstance(kw["lookback_days"], int)
    assert kw["max_results"] == 1000 and isinstance(kw["max_results"], int)


@pytest.mark.parametrize("name", ["LOOKBACK_DAYS", "MAX_RESULTS"])
@pytest.mark.parametrize("value", ["2.5", "abc", "", "1e3", "5.0.0"])
def test_lambda_handler_rejects_a_fractional_or_malformed_whole_number(monkeypatch, name, value):
    with pytest.raises(ValueError, match=name + " must be a whole number"):
        _call_handler(monkeypatch, {name: value})


@pytest.mark.parametrize("value", ["abc", "", "nan", "inf", "-1"])
def test_lambda_handler_rejects_a_bad_settle_delay(monkeypatch, value):
    with pytest.raises(ValueError, match="SETTLE_HOURS must be a number of hours"):
        _call_handler(monkeypatch, {"SETTLE_HOURS": value})


def test_a_fractional_settle_delay_holds_a_day_for_two_and_a_half_hours():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    run(store, api, DAY_END + timedelta(hours=2, minutes=29), settle_hours=2.5)
    assert api.started == []
    run(store, api, DAY_END + timedelta(hours=2, minutes=30), settle_hours=2.5)
    assert api.started[0][:2] == (DAY_START, DAY_END)


def test_lambda_handler_defaults_are_two_hours_and_the_service_maximum(monkeypatch):
    kw = _call_handler(monkeypatch, {})
    assert kw["settle_hours"] == 2 and kw["max_results"] == 250000


def test_lambda_handler_builds_an_s3_counter_and_passes_it_on(monkeypatch):
    from ses_kit.export.counter import S3ExportCounter

    kw = _call_handler(monkeypatch, {})
    assert isinstance(kw["counter"], S3ExportCounter)


def test_process_archive_splits_a_truncated_day_with_the_counter():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    seen = []

    def counter(uri, export_id):
        seen.append((uri, export_id))
        return 5 if export_id == "e1" else 1

    result = run(store, api, DAY_END + timedelta(hours=1), counter=counter, max_results=5)
    assert result["completed"] == 1 and len(api.started) == 3
    assert seen[0] == ("s3://amzn-s3-demo-bucket/hk-customers/2026/05/21/", "e1")


def test_process_archive_without_a_counter_never_splits_a_completed_day():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    run(store, api, DAY_END + timedelta(hours=1))
    assert len(api.started) == 1


def test_run_all_passes_the_counter_on():
    store, api = FakeStore(cursor=DAY_START), FakeApi()
    kw = dict(make_api=lambda cfg: api, store=store, now=DAY_END + timedelta(hours=1), tz=TZ,
              alert=lambda text: None, sleep=lambda s: None, clock=lambda: 0.0, deadline=1e9, max_results=3,
              settle_hours=0, emit=lambda ns, m, d: None)
    run_all([ArchiveConfig("sg", "a-sg", "amzn-s3-demo-bucket", "p")], counter=lambda uri, export_id: 3 if export_id == "e1" else 1, **kw)
    assert len(api.started) == 3
