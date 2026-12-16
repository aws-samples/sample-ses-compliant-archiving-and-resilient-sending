# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from ses_kit.send.dedupe import DedupeStore


class FakeDdb:
    def __init__(self):
        self.items = {}

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.items.get((TableName, Key["id"]["S"]))
        return {"Item": item} if item else {}

    def put_item(self, TableName, Item):
        self.items[(TableName, Item["id"]["S"])] = Item


def test_unknown_id_is_not_seen_and_marked_id_is():
    store = DedupeStore("example-table", ddb=FakeDdb(), clock=lambda: 1000.0)
    assert not store.seen("a")
    store.mark("a")
    assert store.seen("a")
    assert not store.seen("b")


def test_mark_sets_a_ttl_and_the_send_time_in_epoch_seconds():
    ddb = FakeDdb()
    DedupeStore("example-table", ddb=ddb, ttl_seconds=60, clock=lambda: 1000.0).mark("a")
    item = ddb.items[("example-table", "a")]
    assert item["ttl"] == {"N": "1060"} and item["sent_at"] == {"N": "1000"}
