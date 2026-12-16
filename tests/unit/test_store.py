# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from datetime import datetime, timezone

from ses_kit.export.store import ExportStore

UTC = timezone.utc


class FakeDdb:
    def __init__(self):
        self.items = {}

    def get_item(self, TableName, Key, ConsistentRead=False):
        assert ConsistentRead is True
        item = self.items.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": item} if item else {}

    def put_item(self, TableName, Item):
        self.items[(Item["pk"]["S"], Item["sk"]["S"])] = Item


def test_cursor_round_trip_and_default_none():
    store = ExportStore("example-table", ddb=FakeDdb())
    assert store.get_cursor("a-1") is None
    when = datetime(2026, 5, 20, 16, 0, tzinfo=UTC)
    store.set_cursor("a-1", when)
    assert store.get_cursor("a-1") == when


def test_slice_round_trip_keeps_fields():
    store = ExportStore("example-table", ddb=FakeDdb())
    assert store.get_slice("a-1", "k") is None
    store.put_slice("a-1", "k", {"status": "SUBMITTED", "export_id": "e1", "attempts": 2})
    assert store.get_slice("a-1", "k") == {"status": "SUBMITTED", "export_id": "e1", "attempts": 2}
