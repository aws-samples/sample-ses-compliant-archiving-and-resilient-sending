# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from ses_kit.send.bucket import RateController, TokenBucket


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_bucket_starts_full_and_refuses_when_empty():
    clock = FakeClock()
    bucket = TokenBucket(rate=10, clock=clock)
    assert all(bucket.try_take() for _ in range(10))
    assert not bucket.try_take()


def test_bucket_refills_with_time():
    clock = FakeClock()
    bucket = TokenBucket(rate=10, clock=clock)
    for _ in range(10):
        bucket.try_take()
    clock.advance(0.5)
    assert sum(bucket.try_take() for _ in range(10)) == 5


def test_bucket_never_exceeds_capacity():
    clock = FakeClock()
    bucket = TokenBucket(rate=10, clock=clock)
    clock.advance(60)
    assert bucket.available() == 10


def test_large_message_goes_into_debt_and_is_repaid_by_waiting():
    clock = FakeClock()
    bucket = TokenBucket(rate=10, clock=clock)
    assert bucket.try_take(25)
    assert bucket.available() < 0
    assert not bucket.try_take()
    wait = bucket.seconds_until_available()
    assert 1.5 < wait < 1.7
    clock.advance(wait + 0.01)
    assert bucket.try_take()


def test_average_rate_is_respected_over_a_run():
    clock = FakeClock()
    bucket = TokenBucket(rate=20, clock=clock)
    sent = 0
    for _ in range(1000):  # 10 virtual seconds in 10 ms steps
        clock.advance(0.01)
        while bucket.try_take():
            sent += 1
    assert 190 <= sent <= 230  # 10 s * 20/s plus the initial burst of 20


def test_set_rate_changes_refill_and_capacity():
    clock = FakeClock()
    bucket = TokenBucket(rate=10, clock=clock)
    bucket.set_rate(2)
    assert bucket.capacity == 2
    assert bucket.available() <= 2


def test_controller_halves_on_throttle_and_respects_floor():
    clock = FakeClock()
    ctrl = RateController(ceiling=40, floor=1, clock=clock)
    assert ctrl.rate == 40
    ctrl.on_throttle()
    assert ctrl.rate == 20
    for _ in range(10):
        ctrl.on_throttle()
    assert ctrl.rate == 1


def test_controller_recovers_additively_after_cooldown_only():
    clock = FakeClock()
    ctrl = RateController(ceiling=40, floor=1, cooldown=5, clock=clock)
    ctrl.on_throttle()
    ctrl.tick()
    assert ctrl.rate == 20  # inside the cool-down: no increase
    clock.advance(6)
    ctrl.tick()
    assert ctrl.rate == 22  # +5 percent of the ceiling
    for _ in range(100):
        clock.advance(1)
        ctrl.tick()
    assert ctrl.rate == 40  # never above the ceiling


def test_controller_lowering_the_ceiling_clamps_the_rate():
    ctrl = RateController(ceiling=40, clock=FakeClock())
    ctrl.set_ceiling(10)
    assert ctrl.rate == 10
