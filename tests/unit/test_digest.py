# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from datetime import datetime, timedelta, timezone

from types import SimpleNamespace

from ses_kit.events.digest import build_digest

NOW = datetime(2026, 5, 22, 0, 0, tzinfo=timezone.utc)
NEXT_PAGE = "page-2"
TOPIC = "arn:aws:sns:ap-southeast-1:123456789012:example-topic"


class FakeSes:
    def __init__(self):
        self.calls = []

    def list_suppressed_destinations(self, **kwargs):
        self.calls.append(kwargs)
        if "NextToken" not in kwargs:
            return {"SuppressedDestinationSummaries": [
                {"EmailAddress": "a@example.org", "Reason": "COMPLAINT"},
                {"EmailAddress": "b@example.org", "Reason": "BOUNCE"}], "NextToken": NEXT_PAGE}
        return {"SuppressedDestinationSummaries": [{"EmailAddress": "c@example.org", "Reason": "COMPLAINT"}]}


def test_digest_counts_by_reason_across_pages_and_masks():
    ses = FakeSes()
    digest = build_digest(ses, NOW, hours=24)
    assert digest["total"] == 3 and digest["by_reason"] == {"COMPLAINT": 2, "BOUNCE": 1}
    assert digest["sample"][0] == "a***@example.org"
    assert ses.calls[0]["StartDate"] == NOW - timedelta(hours=24) and ses.calls[0]["EndDate"] == NOW
    assert len(ses.calls) == 2


def test_digest_can_show_addresses():
    assert build_digest(FakeSes(), NOW, show_addresses=True)["sample"][0] == "a@example.org"


def test_sample_is_limited():
    class Many(FakeSes):
        def list_suppressed_destinations(self, **kwargs):
            return {"SuppressedDestinationSummaries": [
                {"EmailAddress": "u%d@example.org" % i, "Reason": "BOUNCE"} for i in range(50)]}

    assert len(build_digest(Many(), NOW)["sample"]) == 20


def test_lambda_handler_reads_the_list_and_publishes_when_there_is_news(monkeypatch):
    import boto3

    from ses_kit.events import digest

    published = []
    clients = {"sesv2": FakeSes(), "sns": SimpleNamespace(publish=lambda **kwargs: published.append(kwargs))}
    monkeypatch.setattr(boto3, "client", lambda name, *a, **k: clients[name])
    monkeypatch.setenv("TOPIC_ARN", TOPIC)
    monkeypatch.delenv("SHOW_ADDRESSES", raising=False)
    assert digest.lambda_handler({}, None)["total"] == 3
    assert published[0]["TopicArn"] == TOPIC
    assert published[0]["Subject"] == "SES suppression list digest"
    assert "a***@example.org" in published[0]["Message"] and "a@example.org" not in published[0]["Message"]
    monkeypatch.setenv("SHOW_ADDRESSES", "true")
    digest.lambda_handler({}, None)
    assert "a@example.org" in published[1]["Message"]


def test_lambda_handler_stays_quiet_when_nothing_was_added(monkeypatch):
    import boto3

    from ses_kit.events import digest

    class Empty:
        def list_suppressed_destinations(self, **kwargs):
            return {"SuppressedDestinationSummaries": []}

    published = []
    clients = {"sesv2": Empty(), "sns": SimpleNamespace(publish=lambda **kwargs: published.append(kwargs))}
    monkeypatch.setattr(boto3, "client", lambda name, *a, **k: clients[name])
    monkeypatch.setenv("TOPIC_ARN", TOPIC)
    assert digest.lambda_handler({}, None)["total"] == 0 and published == []


def test_sample_cap_spanning_a_page_boundary_keeps_twenty_and_counts_everything():
    class Pages(FakeSes):
        def list_suppressed_destinations(self, **kwargs):
            self.calls.append(kwargs)
            first = "NextToken" not in kwargs
            names = range(0, 15) if first else range(15, 30)
            result = {"SuppressedDestinationSummaries": [
                {"EmailAddress": "u%d@example.org" % i, "Reason": "BOUNCE"} for i in names]}
            if first:
                result["NextToken"] = NEXT_PAGE
            return result

    ses = Pages()
    digest = build_digest(ses, NOW, show_addresses=True)
    assert digest["total"] == 30 and digest["by_reason"] == {"BOUNCE": 30}
    assert digest["sample"] == ["u%d@example.org" % i for i in range(20)]
    assert len(ses.calls) == 2 and ses.calls[1]["NextToken"] == NEXT_PAGE
