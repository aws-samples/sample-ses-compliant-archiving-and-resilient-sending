# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import importlib.util
import pathlib

import botocore.exceptions
import pytest

SPEC = importlib.util.spec_from_file_location(
    "empty_bucket", pathlib.Path(__file__).resolve().parents[2] / "scripts" / "empty_bucket.py")
empty_bucket_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(empty_bucket_module)
empty_bucket = empty_bucket_module.empty_bucket


class FakePaginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, Bucket):
        return iter(self.pages)


class FakeS3:
    def __init__(self, tags, pages, errors=None):
        self.tags, self.pages, self.errors, self.deleted = tags, pages, errors, []

    def get_bucket_tagging(self, Bucket):
        if self.tags is None:
            raise botocore.exceptions.ClientError(
                {"Error": {"Code": "NoSuchTagSet", "Message": "The TagSet does not exist"}}, "GetBucketTagging")
        return {"TagSet": self.tags}

    def get_paginator(self, name):
        assert name == "list_object_versions"
        return FakePaginator(self.pages)

    def delete_objects(self, Bucket, Delete):
        self.deleted.extend(Delete["Objects"])
        return {"Errors": self.errors} if self.errors else {}


TAGGED = [{"Key": "sample", "Value": "ses-kit"}]
PAGES = [{"Versions": [{"Key": "a", "VersionId": "1"}], "DeleteMarkers": [{"Key": "a", "VersionId": "2"}]},
         {"Versions": [{"Key": "b", "VersionId": "3"}]}]


def test_refuses_a_bucket_outside_the_prefix():
    with pytest.raises(SystemExit):
        empty_bucket(FakeS3(TAGGED, PAGES), "amzn-s3-demo-other-export", "amzn-s3-demo-kit", yes=True)


def test_refuses_an_untagged_bucket():
    with pytest.raises(SystemExit):
        empty_bucket(FakeS3([{"Key": "x", "Value": "y"}], PAGES), "amzn-s3-demo-kit-export", "amzn-s3-demo-kit", yes=True)


def test_without_yes_it_only_counts():
    s3 = FakeS3(TAGGED, PAGES)
    assert empty_bucket(s3, "amzn-s3-demo-kit-export", "amzn-s3-demo-kit") == 3 and s3.deleted == []


def test_with_yes_it_deletes_versions_and_markers_across_pages():
    s3 = FakeS3(TAGGED, PAGES)
    assert empty_bucket(s3, "amzn-s3-demo-kit-export", "amzn-s3-demo-kit", yes=True) == 3
    assert {(o["Key"], o["VersionId"]) for o in s3.deleted} == {("a", "1"), ("a", "2"), ("b", "3")}


def test_a_locked_object_is_reported_not_forced():
    s3 = FakeS3(TAGGED, PAGES, errors=[{"Key": "a", "Code": "AccessDenied", "Message": "Object is WORM protected"}])
    with pytest.raises(SystemExit):
        empty_bucket(s3, "amzn-s3-demo-kit-export", "amzn-s3-demo-kit", yes=True)


def test_a_bucket_without_any_tags_is_refused_cleanly():
    s3 = FakeS3(None, PAGES)
    with pytest.raises(SystemExit, match="refusing: amzn-s3-demo-kit-export is not tagged"):
        empty_bucket(s3, "amzn-s3-demo-kit-export", "amzn-s3-demo-kit", yes=True)
    assert s3.deleted == []


def test_other_tagging_errors_are_not_swallowed():
    class Denied(FakeS3):
        def get_bucket_tagging(self, Bucket):
            raise botocore.exceptions.ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetBucketTagging")

    with pytest.raises(botocore.exceptions.ClientError):
        empty_bucket(Denied(TAGGED, PAGES), "amzn-s3-demo-kit-export", "amzn-s3-demo-kit", yes=True)


class VersionedBucket:
    """A tiny in-memory versioned bucket: several versions per key, delete markers, 2 entries per list page."""

    def __init__(self):
        self.entries = (
            [("payloads/a", "v1", False), ("payloads/a", "v2", False), ("payloads/a", "v3", True)]
            + [("payloads/b", "v1", False), ("payloads/b", "v2", True)]
            + [("payloads/c", "v1", False)]
        )
        self.calls = []

    def get_bucket_tagging(self, Bucket):
        return {"TagSet": TAGGED}

    def get_paginator(self, name):
        assert name == "list_object_versions"
        outer = self

        class Pages:
            def paginate(self, Bucket):
                snapshot = list(outer.entries)
                for start in range(0, len(snapshot), 2):
                    chunk = snapshot[start:start + 2]
                    yield {
                        "Versions": [{"Key": k, "VersionId": v} for k, v, marker in chunk if not marker],
                        "DeleteMarkers": [{"Key": k, "VersionId": v} for k, v, marker in chunk if marker],
                    }

        return Pages()

    def delete_objects(self, Bucket, Delete):
        assert len(Delete["Objects"]) <= 1000
        self.calls.append(len(Delete["Objects"]))
        gone = {(o["Key"], o["VersionId"]) for o in Delete["Objects"]}
        self.entries = [e for e in self.entries if (e[0], e[1]) not in gone]
        return {}


def test_a_versioned_bucket_with_old_versions_and_delete_markers_ends_up_empty():
    s3 = VersionedBucket()
    assert empty_bucket(s3, "amzn-s3-demo-kit-payloads", "amzn-s3-demo-kit", yes=True) == 6
    assert s3.entries == []
    assert empty_bucket(s3, "amzn-s3-demo-kit-payloads", "amzn-s3-demo-kit", yes=True) == 0, "a second run finds nothing"


def test_counting_a_versioned_bucket_changes_nothing():
    s3 = VersionedBucket()
    assert empty_bucket(s3, "amzn-s3-demo-kit-payloads", "amzn-s3-demo-kit") == 6
    assert len(s3.entries) == 6 and s3.calls == []
