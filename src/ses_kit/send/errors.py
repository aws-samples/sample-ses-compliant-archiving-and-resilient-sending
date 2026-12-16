# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Decide what to do with a failed SES SendEmail call."""
from __future__ import annotations

import random
from enum import Enum


class Action(Enum):
    RETRY_RATE = "retry_rate"  # per-second rate exceeded: back off and slow down
    PAUSE_QUOTA = "pause_quota"  # 24-hour quota exhausted: stop sending, keep messages
    PAUSE_ACCOUNT = "pause_account"  # sending paused or account suspended: stop and alert
    PERMANENT = "permanent"  # will never succeed: dead-letter it
    RETRY_LATER = "retry_later"  # transient or unknown: retry with backoff


_RATE_CODES = {"TooManyRequestsException", "Throttling", "ThrottlingException", "RequestLimitExceeded"}
# AccessDeniedException is systemic (a broken role or identity policy): pause and alarm, never dead-letter.
_ACCOUNT_CODES = {"SendingPausedException", "AccountSuspendedException", "AccessDeniedException"}
_PERMANENT_CODES = {
    "MessageRejected",
    "MailFromDomainNotVerifiedException",
    "NotFoundException",
    "BadRequestException",
    "LimitExceededException",
    "ValidationException",
    "InvalidParameterValue",
}


def classify_error(code: str, message: str = "", http_status: int | None = None) -> Action:
    text = (message or "").lower()
    if "daily message quota exceeded" in text:
        return Action.PAUSE_QUOTA
    if "maximum sending rate exceeded" in text:
        return Action.RETRY_RATE
    if code in _ACCOUNT_CODES:
        return Action.PAUSE_ACCOUNT
    if code in _RATE_CODES or http_status == 429:
        return Action.RETRY_RATE
    if code in _PERMANENT_CODES:
        return Action.PERMANENT
    return Action.RETRY_LATER


def full_jitter(receive_count: int, base: float = 5.0, cap: float = 900.0, rng=random) -> int:
    """Visibility timeout in seconds: uniform(0, min(cap, base * 2^(n-1))), at least 1."""
    ceiling = min(cap, base * (2 ** max(receive_count - 1, 0)))
    return max(1, int(rng.uniform(0, ceiling)))
