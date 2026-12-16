# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import io
import json

from ses_kit.common.emf import emit_metrics


def test_emits_one_valid_embedded_metric_line():
    out = io.StringIO()
    emit_metrics("SesKit/Send", {"Sent": (12, "Count"), "Rate": (32.0, "Count/Second")},
                 dimensions={"Queue": "bulk"}, stream=out, now=lambda: 1700000000.0)
    doc = json.loads(out.getvalue())
    directive = doc["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == "SesKit/Send"
    assert directive["Dimensions"] == [["Queue"]]
    assert {m["Name"] for m in directive["Metrics"]} == {"Sent", "Rate"}
    assert doc["Sent"] == 12 and doc["Queue"] == "bulk"
    assert doc["_aws"]["Timestamp"] == 1700000000000


def test_no_dimensions_is_allowed():
    out = io.StringIO()
    emit_metrics("SesKit/Send", {"Sent": (1, "Count")}, stream=out, now=lambda: 1.0)
    assert json.loads(out.getvalue())["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [[]]
