# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from datetime import datetime, timedelta, timezone

import pytest

from ses_kit.common.timewin import (
    MIN_SLICE,
    can_split,
    day_windows,
    local_midnight,
    split_half,
)

UTC = timezone.utc
SHANGHAI = "Asia/Shanghai"


def test_local_midnight_ignores_run_time():
    early = local_midnight(datetime(2026, 5, 21, 0, 0, tzinfo=UTC), SHANGHAI)
    late = local_midnight(datetime(2026, 5, 21, 15, 59, tzinfo=UTC), SHANGHAI)
    assert early == late == datetime(2026, 5, 20, 16, 0, tzinfo=UTC)


def test_day_windows_returns_only_finished_local_days():
    cursor = datetime(2026, 5, 19, 16, 0, tzinfo=UTC)  # 2026-05-20 00:00 local
    now = datetime(2026, 5, 21, 0, 3, tzinfo=UTC)  # 2026-05-21 08:03 local
    assert day_windows(cursor, now, SHANGHAI) == [
        (datetime(2026, 5, 19, 16, 0, tzinfo=UTC), datetime(2026, 5, 20, 16, 0, tzinfo=UTC))
    ]


def test_day_windows_catches_up_several_days():
    cursor = datetime(2026, 5, 17, 16, 0, tzinfo=UTC)
    now = datetime(2026, 5, 21, 1, 0, tzinfo=UTC)
    windows = day_windows(cursor, now, SHANGHAI)
    assert len(windows) == 3
    assert windows[0][0] == cursor
    assert windows[-1][1] == local_midnight(now, SHANGHAI)
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))


def test_day_windows_empty_when_cursor_is_current():
    now = datetime(2026, 5, 21, 3, 0, tzinfo=UTC)
    assert day_windows(local_midnight(now, SHANGHAI), now, SHANGHAI) == []


def test_day_windows_handles_a_23_hour_dst_day():
    zone = "America/New_York"
    cursor = datetime(2026, 3, 8, 5, 0, tzinfo=UTC)  # 2026-03-08 00:00 EST
    now = datetime(2026, 3, 9, 12, 0, tzinfo=UTC)
    (start, end), = day_windows(cursor, now, zone)
    assert end - start == timedelta(hours=23)
    assert end == datetime(2026, 3, 9, 4, 0, tzinfo=UTC)  # 00:00 EDT


def test_day_windows_rejects_cursor_not_on_local_midnight():
    with pytest.raises(ValueError):
        day_windows(datetime(2026, 5, 20, 3, 0, tzinfo=UTC), datetime(2026, 5, 22, tzinfo=UTC), SHANGHAI)


def test_naive_datetimes_are_rejected():
    with pytest.raises(ValueError):
        local_midnight(datetime(2026, 5, 21, 0, 0), SHANGHAI)


def test_can_split_stops_at_one_minute():
    start = datetime(2026, 5, 20, 16, 0, tzinfo=UTC)
    assert not can_split(start, start + MIN_SLICE)
    assert can_split(start, start + MIN_SLICE + timedelta(seconds=1))


def test_split_half_covers_the_range_without_gap():
    start = datetime(2026, 5, 19, 16, 0, tzinfo=UTC)
    end = start + timedelta(hours=24)
    (a0, a1), (b0, b1) = split_half(start, end)
    assert (a0, b1) == (start, end)
    assert a1 == b0 == start + timedelta(hours=12)


def test_split_half_uses_whole_seconds():
    start = datetime(2026, 5, 19, 16, 0, tzinfo=UTC)
    (_, mid), _ = split_half(start, start + timedelta(seconds=121))
    assert mid == start + timedelta(seconds=60)


def test_local_day_returns_the_whole_local_day_in_utc():
    from ses_kit.common.timewin import local_day

    assert local_day("20260521", SHANGHAI) == (
        datetime(2026, 5, 20, 16, 0, tzinfo=UTC), datetime(2026, 5, 21, 16, 0, tzinfo=UTC))


@pytest.mark.parametrize("bad", ["2026-05-21", "20261301", "abc", ""])
def test_local_day_rejects_bad_input(bad):
    from ses_kit.common.timewin import local_day

    with pytest.raises(ValueError):
        local_day(bad, SHANGHAI)


def test_parse_local_day_arg_accepts_a_good_day_and_rejects_a_bad_one_cleanly():
    import argparse

    from ses_kit.common.timewin import parse_local_day_arg

    assert parse_local_day_arg("20260521") == "20260521"
    for bad in ("2026-05-21", "20261301", "abc", ""):
        with pytest.raises(argparse.ArgumentTypeError):
            parse_local_day_arg(bad)


def test_the_fall_back_day_in_new_york_is_25_hours_long():
    from ses_kit.common.timewin import local_day

    start, end = local_day("20261101", "America/New_York")
    assert end - start == timedelta(hours=25)
    assert start == datetime(2026, 11, 1, 4, 0, tzinfo=UTC) and end == datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    windows = day_windows(start, datetime(2026, 11, 2, 12, 0, tzinfo=UTC), "America/New_York")
    assert windows == [(start, end)]
