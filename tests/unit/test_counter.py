# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import pytest

from ses_kit.export.counter import S3ExportCounter


class FakeS3:
    """list_objects_v2 over a key list, `page` keys per call, with continuation tokens."""

    def __init__(self, keys, page=2):
        self.keys, self.page, self.calls = list(keys), page, []

    def list_objects_v2(self, **kwargs):
        self.calls.append(kwargs)
        prefix = kwargs["Prefix"]
        matching = [k for k in sorted(self.keys) if k.startswith(prefix)]
        start = int(kwargs.get("ContinuationToken", 0))
        chunk = matching[start:start + self.page]
        more = start + self.page < len(matching)
        reply = {"Contents": [{"Key": k} for k in chunk], "IsTruncated": more}
        if more:
            reply["NextContinuationToken"] = str(start + self.page)
        return reply


def test_counts_only_eml_objects_of_that_export_across_pages():
    base = "hk/2026/05/21"
    keys = (["%s/exp-1/m%d_m%d.eml" % (base, i, i) for i in range(5)]
            + ["%s/exp-1/m%d_m%d-meta.json" % (base, i, i) for i in range(5)]
            + ["%s/export-a-a-1" % base]
            + ["%s/exp-10/x_x.eml" % base, "%s/exp-2/y_y.eml" % base])
    s3 = FakeS3(keys, page=2)
    assert S3ExportCounter(s3=s3)("s3://amzn-s3-demo-bucket/%s/" % base, "exp-1") == 5
    assert len(s3.calls) > 2
    assert all(c["Bucket"] == "amzn-s3-demo-bucket" and c["Prefix"] == base + "/exp-1/" for c in s3.calls)


def test_the_prefix_may_omit_the_trailing_slash_and_an_empty_listing_is_zero():
    s3 = FakeS3([])
    assert S3ExportCounter(s3=s3)("s3://amzn-s3-demo-bucket/p", "exp-1") == 0
    assert s3.calls[0]["Prefix"] == "p/exp-1/"


def test_a_listing_failure_propagates():
    class Broken:
        def list_objects_v2(self, **kwargs):
            raise RuntimeError("denied")

    with pytest.raises(RuntimeError, match="denied"):
        S3ExportCounter(s3=Broken())("s3://amzn-s3-demo-bucket/p/", "exp-1")


@pytest.mark.parametrize("bad", ["http://amzn-s3-demo-bucket/p/", "s3://", "s3:///p/", "amzn-s3-demo-bucket/p"])
def test_a_bad_uri_is_rejected(bad):
    with pytest.raises(ValueError):
        S3ExportCounter(s3=FakeS3([]))(bad, "exp-1")
