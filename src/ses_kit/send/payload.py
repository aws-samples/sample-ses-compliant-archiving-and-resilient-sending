# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The queue message: a versioned envelope around SESv2 SendEmail parameters."""
from __future__ import annotations

import base64
import json

MAX_INLINE_BYTES = 200_000  # SQS allows 256 KiB; leave room for the envelope
MAX_RECIPIENTS = 50
_ADDRESS_KEYS = ("ToAddresses", "CcAddresses", "BccAddresses")


def count_recipients(params: dict) -> int:
    destination = params.get("Destination") or {}
    return sum(len(destination.get(key) or []) for key in _ADDRESS_KEYS)


def validate_params(params: dict) -> None:
    if not isinstance(params, dict) or "Content" not in params:
        raise ValueError("params must be a SESv2 SendEmail request that includes Content")
    count = count_recipients(params)
    if count < 1:
        raise ValueError("Destination must list at least one recipient (the rate limit counts recipients)")
    if count > MAX_RECIPIENTS:
        raise ValueError("SES allows at most %d recipients per message" % MAX_RECIPIENTS)


def _default(value):
    if isinstance(value, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError("not JSON serialisable: %s" % type(value).__name__)


def _hook(obj):
    if set(obj) == {"__b64__"}:
        return base64.b64decode(obj["__b64__"])
    return obj


def encode_message(params: dict, dedupe_id: str) -> str:
    return json.dumps({"v": 1, "dedupe_id": dedupe_id, "params": params}, default=_default)


def decode_message(body: str, s3=None):
    document = json.loads(body, object_hook=_hook)
    if document.get("v") != 1:
        raise ValueError("unsupported message version")
    if "s3" in document:
        if s3 is None:
            raise ValueError("message points to S3 but no S3 client was given")
        pointer = document["s3"]
        raw = s3.get_object(Bucket=pointer["bucket"], Key=pointer["key"])["Body"].read()
        return document["dedupe_id"], json.loads(raw, object_hook=_hook)
    return document["dedupe_id"], document["params"]
