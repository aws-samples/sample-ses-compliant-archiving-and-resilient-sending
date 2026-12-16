# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import json

import pytest

from ses_kit.send.client import SendQueueClient
from ses_kit.send.payload import MAX_INLINE_BYTES, decode_message

PARAMS = {
    "FromEmailAddress": "sender@example.com",
    "Destination": {"ToAddresses": ["a@example.com"]},
    "Content": {"Simple": {"Subject": {"Data": "s"}, "Body": {"Text": {"Data": "b"}}}},
}


class FakeSqs:
    def __init__(self):
        self.sent = []

    def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return {"MessageId": "m-1"}


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        data = self.objects[(Bucket, Key)]
        return {"Body": type("Body", (), {"read": staticmethod(lambda: data)})}


def make(**kw):
    sqs = FakeSqs()
    return SendQueueClient("https://q/tx", "https://q/bulk", sqs=sqs, **kw), sqs


def test_priority_selects_the_queue():
    client, sqs = make()
    client.enqueue(PARAMS, priority="transactional")
    client.enqueue(PARAMS)
    assert [m["QueueUrl"] for m in sqs.sent] == ["https://q/tx", "https://q/bulk"]


def test_returns_and_embeds_the_dedupe_id():
    client, sqs = make()
    given = client.enqueue(PARAMS, dedupe_id="order-42")
    assert given == "order-42"
    assert json.loads(sqs.sent[0]["MessageBody"])["dedupe_id"] == "order-42"
    generated = client.enqueue(PARAMS)
    assert len(generated) >= 32


def test_rejects_unknown_priority_and_invalid_params():
    client, _ = make()
    with pytest.raises(ValueError):
        client.enqueue(PARAMS, priority="urgent")
    with pytest.raises(ValueError):
        client.enqueue({"Content": {}})


def test_large_message_goes_to_s3_and_a_pointer_is_queued():
    s3 = FakeS3()
    client, sqs = make(payload_bucket="amzn-s3-demo-payloads", s3=s3)
    big = dict(PARAMS, Content={"Raw": {"Data": b"x" * (MAX_INLINE_BYTES + 10)}})
    client.enqueue(big, dedupe_id="big-1")
    body = json.loads(sqs.sent[0]["MessageBody"])
    assert "params" not in body and body["s3"]["bucket"] == "amzn-s3-demo-payloads"
    assert (body["s3"]["bucket"], body["s3"]["key"]) in s3.objects


def test_large_raw_message_survives_the_s3_round_trip_byte_for_byte():
    s3 = FakeS3()
    client, sqs = make(payload_bucket="amzn-s3-demo-payloads", s3=s3)
    raw = bytes(range(256)) * ((MAX_INLINE_BYTES // 256) + 2)
    params = dict(PARAMS, Content={"Raw": {"Data": raw}})
    client.enqueue(params, dedupe_id="big-2")
    dedupe_id, decoded = decode_message(sqs.sent[0]["MessageBody"], s3=s3)
    assert dedupe_id == "big-2"
    assert decoded == params and decoded["Content"]["Raw"]["Data"] == raw


def test_large_message_without_a_bucket_is_refused():
    client, _ = make()
    big = dict(PARAMS, Content={"Raw": {"Data": b"x" * (MAX_INLINE_BYTES + 10)}})
    with pytest.raises(ValueError):
        client.enqueue(big)
