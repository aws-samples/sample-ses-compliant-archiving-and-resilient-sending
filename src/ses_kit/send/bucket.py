# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Token bucket and an additive-increase / multiplicative-decrease rate controller."""
from __future__ import annotations

import time


class TokenBucket:
    """Refills at ``rate`` tokens per second up to ``capacity``.

    ``try_take(n)`` succeeds while at least one token is available and then removes
    ``n`` tokens, which may leave the bucket in debt. A message with many recipients
    therefore never starves, and the long-run average still equals ``rate``.
    """

    def __init__(self, rate: float, burst: float | None = None, clock=time.monotonic):
        self._clock = clock
        self.rate = float(rate)
        self.capacity = float(burst if burst is not None else max(rate, 1.0))
        self.tokens = self.capacity
        self._last = clock()

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self._last) * self.rate)
        self._last = now

    def available(self) -> float:
        self._refill()
        return self.tokens

    def try_take(self, n: int = 1) -> bool:
        self._refill()
        if self.tokens < 1:
            return False
        self.tokens -= n
        return True

    def seconds_until_available(self) -> float:
        self._refill()
        if self.tokens >= 1:
            return 0.0
        return (1.0 - self.tokens) / self.rate

    def set_rate(self, rate: float) -> None:
        self._refill()
        self.rate = float(rate)
        self.capacity = max(self.rate, 1.0)
        self.tokens = min(self.tokens, self.capacity)


class RateController:
    """Halves the rate on a throttle and climbs back 5 percent of the ceiling per second."""

    def __init__(
        self,
        ceiling: float,
        floor: float = 1.0,
        decrease: float = 0.5,
        cooldown: float = 5.0,
        step_fraction: float = 0.05,
        clock=time.monotonic,
    ):
        self._clock = clock
        self.ceiling = float(ceiling)
        self.floor = float(floor)
        self.decrease = decrease
        self.cooldown = cooldown
        self.step = self.ceiling * step_fraction
        self._step_fraction = step_fraction
        self.rate = self.ceiling
        self._last_throttle = None

    def on_throttle(self) -> None:
        self.rate = max(self.floor, self.rate * self.decrease)
        self._last_throttle = self._clock()

    def tick(self) -> None:
        if self._last_throttle is not None and self._clock() - self._last_throttle < self.cooldown:
            return
        self.rate = min(self.ceiling, self.rate + self.step)

    def set_ceiling(self, ceiling: float) -> None:
        self.ceiling = float(ceiling)
        self.step = self.ceiling * self._step_fraction
        self.rate = min(self.rate, self.ceiling)
