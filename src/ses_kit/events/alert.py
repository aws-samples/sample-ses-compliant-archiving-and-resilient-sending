# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Turn an SES bounce or complaint event from EventBridge into a readable alert."""
from __future__ import annotations

import os
import re

_EMAIL_LIKE = re.compile(r"[^\s<>\"',;:()]+@[^\s<>\"',;:()]+")


def mask_address(address: str) -> str:
    local, at, domain = address.partition("@")
    if not at or not local:
        return "***"
    return "%s***@%s" % (local[0], domain)


def mask_text(text: str) -> str:
    """Mask every address-like token in free text; the rest of the text stays readable."""
    return _EMAIL_LIKE.sub(lambda match: mask_address(match.group(0)), text)


def _recipients(detail, show):
    names = []
    for section, key in (("bounce", "bouncedRecipients"), ("complaint", "complainedRecipients")):
        names += [r.get("emailAddress", "") for r in ((detail.get(section) or {}).get(key) or [])]
    names = names or list((detail.get("mail") or {}).get("destination") or [])
    return [n if show else mask_address(n) for n in names if n]


def format_alert(event: dict, show_addresses: bool = False):
    detail = event.get("detail") or {}
    mail = detail.get("mail") or {}
    bounce = detail.get("bounce") or {}
    complaint = detail.get("complaint") or {}
    kind = event.get("detail-type", "SES event")
    subtype = bounce.get("bounceSubType") or complaint.get("complaintSubType") or ""
    # "Suppressed" is the legacy global suppression-list subtype; the others are the account or tenant lists.
    suppressed = subtype == "Suppressed" or (subtype.startswith("On") and subtype.endswith("SuppressionList"))
    subject = "%s: on a suppression list" % kind if suppressed else kind
    config_set = ",".join((mail.get("tags") or {}).get("ses:configuration-set", []))
    lines = [
        "Event: %s" % kind,
        "Subtype: %s" % (subtype or "n/a"),
        "Configuration set: %s" % (config_set or "n/a"),
        "From: %s" % mail.get("source", "n/a"),
        "Recipients: %s" % (", ".join(_recipients(detail, show_addresses)) or "n/a"),
        "Message id: %s" % mail.get("messageId", "n/a"),
    ]
    diagnostics = [r.get("diagnosticCode") for r in (bounce.get("bouncedRecipients") or []) if r.get("diagnosticCode")]
    if diagnostics and not show_addresses:
        diagnostics = [mask_text(text) for text in diagnostics]
    if diagnostics:
        lines.append("Diagnostic: %s" % "; ".join(diagnostics))
    if complaint.get("complaintFeedbackType"):
        lines.append("Feedback type: %s" % complaint["complaintFeedbackType"])
    if suppressed:
        lines.append("SES did not deliver this message because the address is on a suppression list.")
    return subject[:100], "\n".join(lines)


def lambda_handler(event, context):
    import boto3

    subject, body = format_alert(event, os.environ.get("SHOW_ADDRESSES", "false").lower() == "true")
    boto3.client("sns").publish(TopicArn=os.environ["TOPIC_ARN"], Subject=subject, Message=body)
    return {"published": True}
