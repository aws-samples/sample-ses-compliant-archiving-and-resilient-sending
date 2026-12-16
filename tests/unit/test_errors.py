# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import random

import pytest

from ses_kit.send.errors import Action, classify_error, full_jitter


@pytest.mark.parametrize(
    "code,message,status,expected",
    [
        ("TooManyRequestsException", "Maximum sending rate exceeded.", 429, Action.RETRY_RATE),
        ("Throttling", "Maximum sending rate exceeded", 400, Action.RETRY_RATE),
        ("TooManyRequestsException", "Daily message quota exceeded.", 429, Action.PAUSE_QUOTA),
        ("Throttling", "Daily message quota exceeded", 400, Action.PAUSE_QUOTA),
        ("ThrottlingException", "Maximum sending rate exceeded", 400, Action.RETRY_RATE),
        ("ThrottlingException", "Daily message quota exceeded", 400, Action.PAUSE_QUOTA),
        ("BadRequestException", "Maximum sending rate exceeded", 400, Action.RETRY_RATE),
        ("AccessDeniedException", "User is not authorized", 403, Action.PAUSE_ACCOUNT),
        ("SendingPausedException", "paused", 400, Action.PAUSE_ACCOUNT),
        ("AccountSuspendedException", "suspended", 400, Action.PAUSE_ACCOUNT),
        ("MessageRejected", "Email address is not verified.", 400, Action.PERMANENT),
        ("MailFromDomainNotVerifiedException", "x", 400, Action.PERMANENT),
        ("NotFoundException", "x", 404, Action.PERMANENT),
        ("BadRequestException", "x", 400, Action.PERMANENT),
        ("LimitExceededException", "too many resources", 400, Action.PERMANENT),
        ("InternalFailure", "x", 500, Action.RETRY_LATER),
        ("ServiceUnavailable", "x", 503, Action.RETRY_LATER),
        ("SomethingNew", "x", None, Action.RETRY_LATER),
    ],
)
def test_classification_table(code, message, status, expected):
    assert classify_error(code, message, status) is expected


def test_http_429_without_a_known_code_is_a_rate_retry():
    assert classify_error("Unknown", "", 429) is Action.RETRY_RATE


def test_quota_text_wins_over_a_rate_code():
    assert classify_error("TooManyRequestsException", "DAILY MESSAGE QUOTA EXCEEDED", 429) is Action.PAUSE_QUOTA


def test_rate_text_is_matched_without_regard_to_case_and_after_the_quota_text():
    assert classify_error("Whatever", "MAXIMUM SENDING RATE EXCEEDED", 400) is Action.RETRY_RATE
    both = "Daily message quota exceeded. Maximum sending rate exceeded"
    assert classify_error("Whatever", both, 400) is Action.PAUSE_QUOTA


def test_full_jitter_is_bounded_and_grows():
    rng = random.Random(7)
    first = [full_jitter(1, rng=rng) for _ in range(200)]
    later = [full_jitter(6, rng=rng) for _ in range(200)]
    assert min(first) >= 1 and max(first) <= 5
    assert max(later) > max(first)
    assert max(full_jitter(30, rng=rng) for _ in range(200)) <= 900


def test_full_jitter_never_returns_zero():
    class Zero:
        @staticmethod
        def uniform(a, b):
            return 0.0

    assert full_jitter(1, rng=Zero) == 1
