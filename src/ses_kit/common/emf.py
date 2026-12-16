# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CloudWatch embedded metric format: metrics from a log line, no API call."""
from __future__ import annotations

import json
import sys
import time


def emit_metrics(namespace, metrics, dimensions=None, stream=None, now=time.time):
    dimensions = dimensions or {}
    document = {
        "_aws": {
            "Timestamp": int(now() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [list(dimensions)],
                    "Metrics": [{"Name": name, "Unit": unit} for name, (_, unit) in metrics.items()],
                }
            ],
        }
    }
    document.update({name: value for name, (value, _) in metrics.items()})
    document.update(dimensions)
    print(json.dumps(document), file=stream or sys.stdout)
