# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""What a business system calls instead of ses.send_email()."""
from __future__ import annotations

import json
import uuid

from ses_kit.send.payload import MAX_INLINE_BYTES, _default, encode_message, validate_params

PRIORITIES = ("transactional", "bulk")


class SendQueueClient:
    def __init__(self, transactional_url, bulk_url, payload_bucket=None, sqs=None, s3=None):
        if sqs is None:
            import boto3

            sqs = boto3.client("sqs")
        if s3 is None and payload_bucket:
            import boto3

            s3 = boto3.client("s3")
        self._urls = {"transactional": transactional_url, "bulk": bulk_url}
        self._bucket = payload_bucket
        self._sqs = sqs
        self._s3 = s3

    def enqueue(self, params: dict, priority: str = "bulk", dedupe_id: str | None = None) -> str:
        if priority not in PRIORITIES:
            raise ValueError("priority must be one of %s" % (PRIORITIES,))
        validate_params(params)
        dedupe_id = dedupe_id or uuid.uuid4().hex
        body = encode_message(params, dedupe_id)
        if len(body.encode("utf-8")) > MAX_INLINE_BYTES:
            if not self._bucket:
                raise ValueError("message is larger than %d bytes and no payload bucket is configured" % MAX_INLINE_BYTES)
            key = "payloads/%s.json" % uuid.uuid4().hex
            self._s3.put_object(Bucket=self._bucket, Key=key, Body=json.dumps(params, default=_default).encode("utf-8"))
            body = json.dumps({"v": 1, "dedupe_id": dedupe_id, "s3": {"bucket": self._bucket, "key": key}})
        self._sqs.send_message(QueueUrl=self._urls[priority], MessageBody=body)
        return dedupe_id
