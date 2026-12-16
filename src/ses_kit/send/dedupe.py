# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Best-effort duplicate guard.

SQS standard queues deliver at least once. The dispatcher records an id after a
successful send and skips ids it has seen. If the process dies between the send and
the record, the message is sent twice. That window is accepted on purpose: a
duplicate is better than a lost financial notice.
"""
from __future__ import annotations

import time


class DedupeStore:
    def __init__(self, table: str, ddb=None, ttl_seconds: int = 86400, clock=time.time):
        if ddb is None:
            import boto3

            ddb = boto3.client("dynamodb")
        self._table, self._ddb, self._ttl, self._clock = table, ddb, ttl_seconds, clock

    def seen(self, dedupe_id: str) -> bool:
        response = self._ddb.get_item(TableName=self._table, Key={"id": {"S": dedupe_id}}, ConsistentRead=True)
        return "Item" in response

    def mark(self, dedupe_id: str) -> None:
        sent_at = int(self._clock())
        self._ddb.put_item(TableName=self._table, Item={
            "id": {"S": dedupe_id}, "sent_at": {"N": str(sent_at)}, "ttl": {"N": str(sent_at + self._ttl)}})
