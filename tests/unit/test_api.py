# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from datetime import datetime, timedelta, timezone

from ses_kit.export.api import MailManagerExportApi

UTC = timezone.utc
START = datetime(2026, 5, 20, 16, 0, tzinfo=UTC)
END = START + timedelta(hours=24)


class FakeClient:
    def __init__(self):
        self.calls = []

    def start_archive_export(self, **kwargs):
        self.calls.append(kwargs)
        return {"ExportId": "exp-1"}

    def get_archive_export(self, ExportId):
        return {"Status": {"State": "FAILED", "ErrorMessage": "Too many messages match the search filter."}}


def test_start_sends_the_documented_shape():
    client = FakeClient()
    api = MailManagerExportApi("a-1", client=client)
    assert api.start(START, END, "s3://amzn-s3-demo-bucket/p/", 1000) == "exp-1"
    call = client.calls[0]
    assert call["ArchiveId"] == "a-1"
    assert call["FromTimestamp"] == START and call["ToTimestamp"] == END
    assert call["MaxResults"] == 1000 and call["IncludeMetadata"] is True
    assert call["ExportDestinationConfiguration"] == {"S3": {"S3Location": "s3://amzn-s3-demo-bucket/p/"}}


def test_end_adjust_shortens_only_when_asked():
    client = FakeClient()
    MailManagerExportApi("a-1", client=client, end_adjust_seconds=1).start(START, END, "s3://amzn-s3-demo-bucket/p/", 10)
    assert client.calls[0]["ToTimestamp"] == END - timedelta(seconds=1)


def test_status_returns_state_and_message():
    assert MailManagerExportApi("a-1", client=FakeClient()).status("exp-1") == (
        "FAILED", "Too many messages match the search filter.")
