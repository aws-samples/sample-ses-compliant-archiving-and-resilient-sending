# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import io
import json

import pytest

from ses_kit.send.payload import count_recipients, decode_message, encode_message, validate_params

SIMPLE = {
    "FromEmailAddress": "sender@example.com",
    "Destination": {"ToAddresses": ["a@example.com"], "CcAddresses": ["b@example.com"], "BccAddresses": ["c@example.com"]},
    "Content": {"Simple": {"Subject": {"Data": "s"}, "Body": {"Text": {"Data": "b"}}}},
}


def test_count_recipients_counts_to_cc_and_bcc():
    assert count_recipients(SIMPLE) == 3
    assert count_recipients({"Destination": {}}) == 0
    assert count_recipients({}) == 0


def test_validate_accepts_a_good_message():
    validate_params(SIMPLE)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"Content": {}},
        {"Content": {}, "Destination": {"ToAddresses": []}},
        {"Content": {}, "Destination": {"ToAddresses": ["x@example.com"] * 51}},
    ],
)
def test_validate_rejects_bad_messages(bad):
    with pytest.raises(ValueError):
        validate_params(bad)


def test_round_trip_keeps_bytes():
    params = dict(SIMPLE, Content={"Raw": {"Data": b"From: a\r\n\r\nbody"}})
    dedupe_id, restored = decode_message(encode_message(params, "id-1"))
    assert dedupe_id == "id-1"
    assert restored["Content"]["Raw"]["Data"] == b"From: a\r\n\r\nbody"


def test_decode_follows_an_s3_pointer():
    class FakeS3:
        def get_object(self, Bucket, Key):
            assert (Bucket, Key) == ("amzn-s3-demo-bucket", "payloads/1.json")
            return {"Body": io.BytesIO(json.dumps(SIMPLE).encode())}

    body = json.dumps({"v": 1, "dedupe_id": "id-2", "s3": {"bucket": "amzn-s3-demo-bucket", "key": "payloads/1.json"}})
    dedupe_id, params = decode_message(body, s3=FakeS3())
    assert dedupe_id == "id-2" and params == SIMPLE


def test_decode_rejects_unknown_version():
    with pytest.raises(ValueError):
        decode_message('{"v": 2, "dedupe_id": "x", "params": {}}')
