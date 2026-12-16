# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ses_kit.export.verify import MailManagerSearchApi, compare, count_archive, count_objects

UTC = timezone.utc
START = datetime(2026, 5, 20, 16, 0, tzinfo=UTC)
END = START + timedelta(hours=24)


class FakeSearch:
    """Holds email timestamps; count() answers like the service: at most max_results rows."""

    def __init__(self, stamps):
        self.stamps, self.calls = stamps, 0

    def count(self, start, end, max_results):
        self.calls += 1
        return min(max_results, sum(1 for s in self.stamps if start <= s < end))


def spread(n):
    step = (END - START) / n
    return [START + step * i for i in range(n)]


def test_small_day_needs_one_search():
    search = FakeSearch(spread(400))
    result = count_archive(search, START, END)
    assert (result.total, result.capped_slices, search.calls) == (400, 0, 1)


def test_a_day_over_the_cap_is_split_until_every_slice_is_below_it():
    search = FakeSearch(spread(5000))
    result = count_archive(search, START, END)
    assert result.total == 5000 and result.capped_slices == 0 and search.calls > 1


def test_a_burst_inside_one_minute_is_reported_as_capped():
    burst = [START + timedelta(hours=3, seconds=i % 30) for i in range(1500)]
    result = count_archive(FakeSearch(burst), START, END)
    assert result.capped_slices >= 1 and result.total >= 1000


def test_compare_statuses():
    assert compare(100, 100, 0)["status"] == "ok"
    assert compare(100, 98, 0) == {"archive": 100, "s3": 98, "missing": 2, "extra": 0, "capped_slices": 0, "status": "missing"}
    assert compare(100, 103, 0)["status"] == "extra"
    assert compare(100, 100, 2)["status"] == "unknown_capped"


class FakeS3:
    def __init__(self, keys):
        self.keys = keys

    def list_objects_v2(self, Bucket, Prefix, **kwargs):
        wanted = [k for k in self.keys if k.startswith(Prefix)]
        start = int(kwargs.get("ContinuationToken", 0))
        page = wanted[start:start + 2]
        response = {"Contents": [{"Key": k} for k in page]}
        if start + 2 < len(wanted):
            response["IsTruncated"] = True
            response["NextContinuationToken"] = str(start + 2)
        return response


def test_count_objects_counts_only_the_suffix_across_pages():
    keys = ["p/2026/05/21/a.eml", "p/2026/05/21/a.json", "p/2026/05/21/b.eml",
            "p/2026/05/21/slice-1/c.eml", "p/2026/05/22/d.eml"]
    assert count_objects(FakeS3(keys), "amzn-s3-demo-bucket", "p/2026/05/21/") == 3
    assert count_objects(FakeS3(keys), "amzn-s3-demo-bucket", "p/2026/05/21/", suffix=".json") == 1


class FakeMailManager:
    def __init__(self, states, rows):
        self.states, self.rows, self.polls = list(states), rows, 0

    def start_archive_search(self, **kwargs):
        self.started = kwargs
        return {"SearchId": "s-1"}

    def get_archive_search(self, SearchId):
        self.polls += 1
        return {"Status": {"State": self.states.pop(0) if self.states else "COMPLETED"}}

    def get_archive_search_results(self, SearchId):
        return {"Rows": [{}] * self.rows}


def test_search_api_polls_until_completed_and_counts_rows():
    client = FakeMailManager(["QUEUED", "RUNNING"], rows=7)
    ticks = [0.0]
    api = MailManagerSearchApi("a-1", client=client, sleep=lambda s: ticks.__setitem__(0, ticks[0] + s), clock=lambda: ticks[0])
    assert api.count(START, END, 1000) == 7
    assert client.polls == 3
    assert client.started["MaxResults"] == 1000 and client.started["ArchiveId"] == "a-1"


def test_search_api_raises_on_failed_search_and_on_timeout():
    ticks = [0.0]
    sleep = lambda s: ticks.__setitem__(0, ticks[0] + s)
    with pytest.raises(RuntimeError):
        MailManagerSearchApi("a-1", client=FakeMailManager(["FAILED"], 0), sleep=sleep, clock=lambda: ticks[0]).count(START, END, 10)
    with pytest.raises(TimeoutError):
        MailManagerSearchApi("a-1", client=FakeMailManager(["RUNNING"] * 1000, 0), timeout=10, sleep=sleep,
                             clock=lambda: ticks[0]).count(START, END, 10)


def test_a_floor_slice_still_at_the_cap_is_reported_as_capped_not_dropped():
    start = START
    end = start + timedelta(minutes=1)
    burst = [start + timedelta(seconds=i % 60) for i in range(1500)]
    search = FakeSearch(burst)
    result = count_archive(search, start, end)
    assert (result.total, result.capped_slices, search.calls) == (1000, 1, 1)


def test_recursion_terminates_when_every_search_is_at_the_cap():
    class Saturated:
        calls = 0

        def count(self, start, end, max_results):
            self.calls += 1
            return max_results

    search = Saturated()
    result = count_archive(search, START, END)
    assert result.capped_slices > 0 and result.total == result.capped_slices * 1000
    assert search.calls < 10000


def test_compare_reports_capped_even_when_the_counts_match():
    assert compare(1000, 1000, 1)["status"] == "unknown_capped"


class MainFakes:
    """Stands in for boto3.Session so main() runs without AWS."""

    def __init__(self, archive_rows, keys):
        self.listed = []
        self.mail = FakeMailManager([], archive_rows)
        listed = self.listed

        class S3:
            def list_objects_v2(self, Bucket, Prefix, **kwargs):
                listed.append(Prefix)
                return {"Contents": [{"Key": Prefix + k} for k in keys]}

        self.s3 = S3()

    def session(self, region_name=None):
        fakes = self
        return SimpleNamespace(client=lambda name: fakes.mail if name == "mailmanager" else fakes.s3)


@pytest.mark.parametrize("rows,keys,code", [(2, ["a.eml", "b.eml"], 0), (3, ["a.eml"], 1), (1000, ["a.eml"], 2)])
def test_main_maps_the_status_to_an_exit_code(monkeypatch, capsys, rows, keys, code):
    import boto3

    from ses_kit.export import verify

    fakes = MainFakes(rows, keys)
    monkeypatch.setattr(boto3, "Session", fakes.session)
    argv = ["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "hk-customers/", "--date", "20260521"]
    assert verify.main(argv) == code
    assert "status" in capsys.readouterr().out
    assert fakes.listed == ["hk-customers/2026/05/21/"]


def test_main_checks_the_same_prefix_the_backfill_writes(monkeypatch):
    import boto3

    from ses_kit.common.timewin import local_day
    from ses_kit.export import verify
    from ses_kit.export.exporter import ArchiveConfig, s3_location

    fakes = MainFakes(0, [])
    monkeypatch.setattr(boto3, "Session", fakes.session)
    verify.main(["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "hk-customers", "--date", "20260521", "--fixed"])
    day_start, day_end = local_day("20260521", "Asia/Shanghai")
    cfg = ArchiveConfig("backfill", "a-1", "amzn-s3-demo-bucket", "hk-customers")
    written = s3_location(cfg, "Asia/Shanghai", day_start, day_end, day_start, day_end, ".fixed")
    assert written == "s3://amzn-s3-demo-bucket/" + fakes.listed[0]
    half = day_start + (day_end - day_start) / 2
    assert s3_location(cfg, "Asia/Shanghai", day_start, day_end, day_start, half, ".fixed").startswith(written)


def test_a_bad_date_is_a_usage_error_not_a_traceback(monkeypatch, capsys):
    import boto3

    from ses_kit.export import verify

    monkeypatch.setattr(boto3, "Session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AWS")))
    with pytest.raises(SystemExit) as caught:
        verify.main(["--archive-id", "a-1", "--bucket", "amzn-s3-demo-bucket", "--prefix", "p", "--date", "2026-05-21"])
    assert caught.value.code == 2
    assert "YYYYMMDD" in capsys.readouterr().err
