# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""DynamoDB state for the exporter: one cursor per archive and one record per slice."""
from __future__ import annotations

import json
from datetime import datetime, timezone


class ExportStore:
    def __init__(self, table: str, ddb=None):
        if ddb is None:
            import boto3

            ddb = boto3.client("dynamodb")
        self._table, self._ddb = table, ddb

    def _get(self, pk, sk):
        response = self._ddb.get_item(TableName=self._table, Key={"pk": {"S": pk}, "sk": {"S": sk}}, ConsistentRead=True)
        return response.get("Item")

    def get_cursor(self, archive_key):
        item = self._get(archive_key, "CURSOR")
        if not item:
            return None
        return datetime.fromisoformat(item["value"]["S"]).astimezone(timezone.utc)

    def set_cursor(self, archive_key, value):
        self._ddb.put_item(TableName=self._table, Item={
            "pk": {"S": archive_key}, "sk": {"S": "CURSOR"}, "value": {"S": value.astimezone(timezone.utc).isoformat()}})

    def get_slice(self, archive_key, key):
        item = self._get(archive_key, "SLICE#" + key)
        return json.loads(item["data"]["S"]) if item else None

    def put_slice(self, archive_key, key, record):
        self._ddb.put_item(TableName=self._table, Item={
            "pk": {"S": archive_key}, "sk": {"S": "SLICE#" + key}, "data": {"S": json.dumps(record)}})
