# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Thin wrapper over the Mail Manager export calls."""
from __future__ import annotations

from datetime import timedelta


class MailManagerExportApi:
    def __init__(self, archive_id: str, client=None, end_adjust_seconds: int = 0):
        if client is None:
            import boto3

            client = boto3.client("mailmanager")
        self._archive_id, self._client, self._adjust = archive_id, client, end_adjust_seconds

    def start(self, start, end, s3_uri, max_results) -> str:
        response = self._client.start_archive_export(
            ArchiveId=self._archive_id,
            FromTimestamp=start,
            ToTimestamp=end - timedelta(seconds=self._adjust),
            MaxResults=max_results,
            IncludeMetadata=True,
            ExportDestinationConfiguration={"S3": {"S3Location": s3_uri}},
        )
        return response["ExportId"]

    def status(self, export_id):
        status = self._client.get_archive_export(ExportId=export_id)["Status"]
        return status["State"], status.get("ErrorMessage")
