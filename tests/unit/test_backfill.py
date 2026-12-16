# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from types import SimpleNamespace

import pytest

from ses_kit.export.backfill import backfill_day, main, parse_args
from ses_kit.export.exporter import ArchiveConfig
from ses_kit.export.planner import DONE, FAILED, PENDING

CFG = ArchiveConfig("hk", "a-1", "amzn-s3-demo-bucket", "hk-customers")


class FakeStore:
    def __init__(self):
        self.slices = {}

    def get_slice(self, archive_key, key):
        return self.slices.get((archive_key, key))

    def put_slice(self, archive_key, key, item):
        self.slices[(archive_key, key)] = dict(item)


class FakeApi:
    def __init__(self, outcomes):
        self.outcomes, self.started = list(outcomes), []

    def start(self, start, end, s3_uri, max_results):
        self.started.append(s3_uri)
        return "e%d" % len(self.started)

    def status(self, export_id):
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        return ("COMPLETED", None) if outcome == "ok" else ("FAILED", outcome)


def run(outcomes, **kw):
    ticks, alerts = [0.0], []
    store, api = FakeStore(), FakeApi(outcomes)
    result = backfill_day(
        CFG, api, store, "20260521", "Asia/Shanghai", alerts.append,
        sleep=lambda s: ticks.__setitem__(0, ticks[0] + s), clock=lambda: ticks[0], max_results=50000, **kw)
    return result, api, store, alerts


def test_writes_only_under_the_fixed_prefix_and_namespaces_state():
    result, api, store, _ = run(["ok"])
    assert result == DONE
    assert api.started == ["s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/"]
    assert {key[0] for key in store.slices} == {"fixed:1:a-1"}


def test_the_counter_splits_a_truncated_backfill_day():
    ticks, alerts = [0.0], []
    store, api = FakeStore(), FakeApi([])
    result = backfill_day(
        CFG, api, store, "20260521", "Asia/Shanghai", alerts.append, sleep=lambda s: None,
        clock=lambda: ticks[0], max_results=5, counter=lambda uri, export_id: 5 if export_id == "e1" else 1)
    assert result == DONE and len(api.started) == 3 and alerts == []


def test_a_new_run_id_starts_fresh_state_in_the_same_prefix():
    ticks, alerts = [0.0], []
    store, api = FakeStore(), FakeApi([])
    for run_id in ("1", "2"):
        result = backfill_day(
            CFG, api, store, "20260521", "Asia/Shanghai", alerts.append, sleep=lambda s: None,
            clock=lambda: ticks[0], max_results=50000, run_id=run_id)
        assert result == DONE
    assert api.started == ["s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/"] * 2
    assert {key[0] for key in store.slices} == {"fixed:1:a-1", "fixed:2:a-1"}


def test_the_same_run_id_does_not_export_twice():
    ticks = [0.0]
    store, api = FakeStore(), FakeApi([])
    for _ in range(2):
        backfill_day(CFG, api, store, "20260521", "Asia/Shanghai", lambda text: None, sleep=lambda s: None,
                     clock=lambda: ticks[0], max_results=50000, run_id="7")
    assert len(api.started) == 1


def test_retries_a_transient_failure_until_done():
    result, api, _, _ = run(["Internal error", "ok"])
    assert result == DONE and len(api.started) == 2


def test_reports_failed_when_the_slice_cannot_be_exported():
    result, _, _, alerts = run(["Too many messages match the search filter."] * 40)
    assert result == FAILED and alerts


def test_arguments_require_yes_or_dry_run_and_a_valid_date():
    base = ["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "p", "--table", "t", "--date", "20260521"]
    with pytest.raises(SystemExit):
        parse_args(base)
    with pytest.raises(SystemExit):
        parse_args(["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "p", "--table", "t", "--date", "2026-05-21", "--yes"])
    assert parse_args(base + ["--dry-run"]).dry_run is True
    assert parse_args(base + ["--yes"]).yes is True


def test_a_split_day_still_lands_under_the_fixed_prefix():
    result, api, _, _ = run(["Too many messages match the search filter.", "ok", "ok"])
    assert result == DONE and len(api.started) == 3
    assert api.started[0] == "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/"
    assert all(uri.startswith("s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/slice-") for uri in api.started[1:])
    assert api.started[1:] == [
        "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/slice-160000Z-040000Z/",
        "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/slice-040000Z-160000Z/",
    ]


def test_state_never_touches_the_scheduled_exporters_cursor_namespace():
    _, _, store, _ = run(["ok"])
    assert {key[0] for key in store.slices} == {"fixed:1:a-1"}


def test_running_again_after_success_starts_nothing_new():
    ticks, alerts = [0.0], []
    store, api = FakeStore(), FakeApi(["ok"])
    args = (CFG, api, store, "20260521", "Asia/Shanghai", alerts.append)
    kw = dict(sleep=lambda s: ticks.__setitem__(0, ticks[0] + s), clock=lambda: ticks[0], max_results=50000)
    assert backfill_day(*args, **kw) == DONE
    assert backfill_day(*args, **kw) == DONE
    assert len(api.started) == 1


def test_dry_run_prints_the_target_and_never_builds_a_client(monkeypatch, capsys):
    import boto3

    def forbidden(*args, **kwargs):
        raise AssertionError("dry run must not create AWS clients")

    monkeypatch.setattr(boto3, "Session", forbidden)
    code = main(["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "hk-customers",
                 "--table", "t", "--date", "20260521", "--dry-run"])
    assert code == 0
    assert "s3://amzn-s3-demo-bucket/hk-customers/2026/05/21.fixed/" in capsys.readouterr().out


def test_main_without_yes_or_dry_run_exits_before_touching_aws(monkeypatch):
    import boto3

    monkeypatch.setattr(boto3, "Session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AWS")))
    with pytest.raises(SystemExit):
        main(["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "p", "--table", "t", "--date", "20260521"])


class StuckApi(FakeApi):
    def status(self, export_id):
        return "PROCESSING", None


def test_waiting_gives_up_when_the_budget_is_spent_and_does_not_spin():
    ticks, sleeps = [0.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        assert len(sleeps) < 50, "the wait loop is spinning"
        ticks[0] += seconds

    store, api = FakeStore(), StuckApi([])
    result = backfill_day(CFG, api, store, "20260521", "Asia/Shanghai", lambda text: None,
                          sleep=sleep, clock=lambda: ticks[0], max_results=50000, wait_seconds=20.0)
    assert result == PENDING
    assert len(api.started) == 1 and 0 < len(sleeps) < 10 and ticks[0] >= 20.0
    record = store.get_slice("fixed:1:a-1", next(key for _, key in store.slices))
    assert record["status"] == "SUBMITTED"


class MainWiring:
    """Stands in for boto3.Session, the API wrapper, the store and backfill_day."""

    def __init__(self, monkeypatch, result):
        import boto3

        from ses_kit.export import api, backfill, store

        self.clients, self.published, self.call = [], [], {}
        wiring = self

        def session(region_name=None):
            wiring.call["region"] = region_name
            return SimpleNamespace(client=lambda name: wiring.clients.append(name) or SimpleNamespace(
                publish=lambda **kwargs: wiring.published.append(kwargs)))

        def fake_backfill(cfg, api_, store_, day, tz, alert, **kwargs):
            wiring.call.update(day=day, tz=tz, kwargs=kwargs)
            alert("slice failed")
            return result

        monkeypatch.setattr(boto3, "Session", session)
        monkeypatch.setattr(api, "MailManagerExportApi", lambda archive_id, client=None: "api")
        monkeypatch.setattr(store, "ExportStore", lambda table, ddb=None: "store")
        monkeypatch.setattr(backfill, "backfill_day", fake_backfill)


ARGS = ["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "hk-customers",
        "--table", "t", "--date", "20260521", "--yes"]


@pytest.mark.parametrize("result,code", [(DONE, 0), (FAILED, 1), (PENDING, 1)])
def test_yes_runs_the_backfill_and_maps_the_result_to_an_exit_code(monkeypatch, capsys, result, code):
    wiring = MainWiring(monkeypatch, result)
    assert main(ARGS) == code
    captured = capsys.readouterr()
    assert "result: %s" % result in captured.out and "ALERT: slice failed" in captured.err
    assert wiring.call["day"] == "20260521" and wiring.call["kwargs"]["wait_seconds"] == 3600.0
    assert wiring.clients == ["mailmanager", "dynamodb", "s3"] and wiring.published == []


def test_the_failure_alert_goes_to_the_topic_when_one_is_given(monkeypatch):
    wiring = MainWiring(monkeypatch, FAILED)
    topic = "arn:aws:sns:ap-southeast-1:123456789012:example-topic"
    main(ARGS + ["--topic-arn", topic, "--region", "ap-southeast-1"])
    assert wiring.published[0]["TopicArn"] == topic and wiring.call["region"] == "ap-southeast-1"


def test_run_id_defaults_to_one_and_is_passed_on(monkeypatch):
    wiring = MainWiring(monkeypatch, DONE)
    main(ARGS)
    assert wiring.call["kwargs"]["run_id"] == "1"
    main(ARGS + ["--run-id", "retry-2"])
    assert wiring.call["kwargs"]["run_id"] == "retry-2"


@pytest.mark.parametrize("bad", ["", "a b", "a:b", "a/b", "x_y", "\u00e9"])
def test_run_id_accepts_only_letters_digits_and_hyphens(bad):
    with pytest.raises(SystemExit):
        parse_args(ARGS + ["--run-id", bad])


def test_the_help_explains_that_a_repeat_run_shares_the_prefix(capsys):
    with pytest.raises(SystemExit):
        parse_args(["-h"])
    text = " ".join(capsys.readouterr().out.split())
    assert "same prefix" in text and "versioning" in text


def test_wait_seconds_is_passed_on_and_must_be_positive(monkeypatch):
    wiring = MainWiring(monkeypatch, DONE)
    main(ARGS + ["--wait-seconds", "90"])
    assert wiring.call["kwargs"]["wait_seconds"] == 90.0
    for bad in ("0", "-5", "abc", "nan", "inf"):
        with pytest.raises(SystemExit):
            parse_args(ARGS + ["--wait-seconds", bad])


def test_a_bad_date_is_a_usage_error_not_a_traceback(capsys):
    with pytest.raises(SystemExit) as caught:
        parse_args(["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "p", "--table", "t", "--date", "2026-05-21", "--yes"])
    assert caught.value.code == 2
    assert "YYYYMMDD" in capsys.readouterr().err


def test_max_results_defaults_to_the_service_maximum_and_is_bounded():
    assert parse_args(ARGS).max_results == 250000
    assert parse_args(ARGS + ["--max-results", "250000"]).max_results == 250000
    assert parse_args(ARGS + ["--max-results", "1"]).max_results == 1
    for bad in ("0", "-1", "250001", "abc"):
        with pytest.raises(SystemExit):
            parse_args(ARGS + ["--max-results", bad])


def test_main_passes_a_counter_to_the_backfill(monkeypatch):
    from ses_kit.export.counter import S3ExportCounter

    wiring = MainWiring(monkeypatch, DONE)
    main(ARGS)
    assert isinstance(wiring.call["kwargs"]["counter"], S3ExportCounter)
    assert wiring.call["kwargs"]["max_results"] == 250000
