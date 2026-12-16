# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Count the messages one archive export wrote to S3.

Mail Manager writes ``<uri prefix>/<export id>/<message id>_<message id>.eml`` plus a ``-meta.json``
next to each, and a marker object beside the export folders. Only the ``.eml`` objects are counted.
"""
from __future__ import annotations


class S3ExportCounter:
    def __init__(self, s3=None):
        if s3 is None:
            import boto3

            s3 = boto3.client("s3")
        self._s3 = s3

    def __call__(self, uri: str, export_id: str) -> int:
        bucket, _, prefix = uri[len("s3://"):].partition("/") if uri.startswith("s3://") else ("", "", "")
        if not bucket:
            raise ValueError("expected an s3://bucket/prefix URI")
        prefix = "%s%s/" % (prefix if not prefix or prefix.endswith("/") else prefix + "/", export_id)
        count, token = 0, None
        while True:
            kwargs = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            reply = self._s3.list_objects_v2(**kwargs)
            count += sum(1 for item in reply.get("Contents", []) if item["Key"].endswith(".eml"))
            if not reply.get("IsTruncated"):
                return count
            token = reply["NextContinuationToken"]
