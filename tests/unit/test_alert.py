# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from types import SimpleNamespace

from ses_kit.events.alert import format_alert, mask_address

TOPIC = "arn:aws:sns:ap-southeast-1:123456789012:example-topic"

COMPLAINT_ON_LIST = {
    "detail-type": "Email Complaint Received",
    "detail": {
        "eventType": "Complaint",
        "mail": {"messageId": "m-1", "source": "statements@example.com", "destination": ["customer@example.org"],
                 "tags": {"ses:configuration-set": ["example-config"]}},
        "complaint": {"complainedRecipients": [{"emailAddress": "customer@example.org"}],
                      "complaintFeedbackType": "abuse", "complaintSubType": "OnAccountSuppressionList"},
    },
}
HARD_BOUNCE = {
    "detail-type": "Email Bounced",
    "detail": {
        "eventType": "Bounce",
        "mail": {"messageId": "m-2", "source": "a@example.com", "destination": ["gone@example.org"]},
        "bounce": {"bounceType": "Permanent", "bounceSubType": "General",
                   "bouncedRecipients": [{"emailAddress": "gone@example.org", "diagnosticCode": "550 no such user"}]},
    },
}


def test_mask_address():
    assert mask_address("customer@example.org") == "c***@example.org"
    assert mask_address("x@example.org") == "x***@example.org"
    assert mask_address("nonsense") == "***"


def test_suppression_list_complaint_is_labelled_and_masked():
    subject, body = format_alert(COMPLAINT_ON_LIST)
    assert "suppression list" in subject.lower()
    assert "c***@example.org" in body and "customer@example.org" not in body
    assert "m-1" in body and "example-config" in body and "OnAccountSuppressionList" in body


def test_addresses_can_be_shown_when_asked():
    _, body = format_alert(COMPLAINT_ON_LIST, show_addresses=True)
    assert "customer@example.org" in body


def test_hard_bounce_is_described_with_its_diagnostic():
    subject, body = format_alert(HARD_BOUNCE)
    assert "bounce" in subject.lower() and "suppression" not in subject.lower()
    assert "550 no such user" in body


def test_legacy_global_suppression_bounce_is_labelled_as_suppression_list():
    event = {"detail-type": "Email Bounced", "detail": {"bounce": {"bounceType": "Permanent", "bounceSubType": "Suppressed"}}}
    subject, body = format_alert(event)
    assert subject == "Email Bounced: on a suppression list"
    assert "Subtype: Suppressed" in body
    assert "address is on a suppression list" in body


def test_a_subtype_that_merely_contains_the_word_is_not_labelled():
    event = {"detail-type": "Email Bounced", "detail": {"bounce": {"bounceSubType": "Suppressedish"}}}
    assert "suppression" not in format_alert(event)[0].lower()


def test_missing_fields_do_not_raise():
    subject, body = format_alert({"detail-type": "Email Bounced", "detail": {}})
    assert subject and body


def test_alert_never_carries_the_message_body():
    event = {"detail-type": "Email Bounced", "detail": {
        "mail": {"messageId": "m-3", "source": "a@example.com", "destination": ["gone@example.org"],
                 "headers": [{"name": "Subject", "value": "Your statement"}], "body": "account number 000"},
        "content": "raw message text", "bounce": {"bounceSubType": "General"}}}
    subject, body = format_alert(event)
    for leaked in ("Your statement", "account number", "raw message text"):
        assert leaked not in subject + body


def test_long_subject_is_cut_to_the_sns_limit():
    subject, _ = format_alert({"detail-type": "x" * 300, "detail": {}})
    assert len(subject) == 100


def test_lambda_handler_publishes_to_the_topic_from_the_environment(monkeypatch):
    import boto3

    from ses_kit.events import alert

    published = []
    sns = SimpleNamespace(publish=lambda **kwargs: published.append(kwargs))
    requested = []
    monkeypatch.setattr(boto3, "client", lambda name, *a, **k: requested.append(name) or sns)
    monkeypatch.setenv("TOPIC_ARN", TOPIC)
    monkeypatch.delenv("SHOW_ADDRESSES", raising=False)
    assert alert.lambda_handler(COMPLAINT_ON_LIST, None) == {"published": True}
    assert requested == ["sns"] and published[0]["TopicArn"] == TOPIC
    assert published[0]["Subject"] == "Email Complaint Received: on a suppression list"
    assert "customer@example.org" not in published[0]["Message"]
    monkeypatch.setenv("SHOW_ADDRESSES", "true")
    alert.lambda_handler(COMPLAINT_ON_LIST, None)
    assert "customer@example.org" in published[1]["Message"]


def test_only_the_affected_recipients_are_listed_not_every_destination():
    event = {"detail-type": "Email Bounced", "detail": {
        "mail": {"destination": ["ok@example.org", "gone@example.org"]},
        "bounce": {"bouncedRecipients": [{"emailAddress": "gone@example.org"}]}}}
    _, body = format_alert(event)
    assert "g***@example.org" in body and "o***@example.org" not in body


def _bounce_with_diagnostic(code):
    return {"detail-type": "Email Bounced", "detail": {
        "mail": {"destination": ["customer@example.org"]},
        "bounce": {"bouncedRecipients": [{"emailAddress": "customer@example.org", "diagnosticCode": code}]}}}


def test_an_address_inside_the_diagnostic_is_masked_by_default():
    _, body = format_alert(_bounce_with_diagnostic("550 5.1.1 <customer@example.org>: user unknown"))
    assert "customer@example.org" not in body
    assert "550 5.1.1 <c***@example.org>: user unknown" in body


def test_an_address_inside_the_diagnostic_is_kept_when_addresses_are_shown():
    _, body = format_alert(_bounce_with_diagnostic("550 5.1.1 <customer@example.org>: user unknown"), show_addresses=True)
    assert "550 5.1.1 <customer@example.org>: user unknown" in body


def test_two_addresses_in_one_diagnostic_are_both_masked():
    _, body = format_alert(_bounce_with_diagnostic(
        "554 relay denied for customer@example.org, forwarded from other.person@example.net;retry later"))
    assert "customer@example.org" not in body and "other.person@example.net" not in body
    assert "c***@example.org" in body and "o***@example.net" in body
    assert "554 relay denied for" in body and "retry later" in body


def test_a_diagnostic_without_an_address_is_unchanged():
    _, body = format_alert(_bounce_with_diagnostic("550 no such user"))
    assert "Diagnostic: 550 no such user" in body
