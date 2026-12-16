# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Daily list of addresses newly added to the account-level suppression list.

EventBridge delivery of SES events is best effort, so this reads the list itself as a
safety net. It sees only the account-level list: tenants whose suppression scope is
TENANT keep their own lists, which this call does not return.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from ses_kit.events.alert import mask_address

SAMPLE_SIZE = 20


def build_digest(sesv2, now, hours: int = 24, show_addresses: bool = False) -> dict:
    by_reason, sample, total = {}, [], 0
    kwargs = {"StartDate": now - timedelta(hours=hours), "EndDate": now, "PageSize": 100}
    while True:
        response = sesv2.list_suppressed_destinations(**kwargs)
        for item in response.get("SuppressedDestinationSummaries", []):
            total += 1
            by_reason[item["Reason"]] = by_reason.get(item["Reason"], 0) + 1
            if len(sample) < SAMPLE_SIZE:
                sample.append(item["EmailAddress"] if show_addresses else mask_address(item["EmailAddress"]))
        if not response.get("NextToken"):
            return {"total": total, "by_reason": by_reason, "sample": sample}
        kwargs["NextToken"] = response["NextToken"]


def lambda_handler(event, context):
    import boto3

    digest = build_digest(boto3.client("sesv2"), datetime.now(timezone.utc),
                          show_addresses=os.environ.get("SHOW_ADDRESSES", "false").lower() == "true")
    if digest["total"] > 0:
        body = "New suppressed addresses in the last 24 hours: %d\nBy reason: %s\nSample: %s" % (
            digest["total"], digest["by_reason"], ", ".join(digest["sample"]))
        boto3.client("sns").publish(TopicArn=os.environ["TOPIC_ARN"], Subject="SES suppression list digest", Message=body)
    return digest
