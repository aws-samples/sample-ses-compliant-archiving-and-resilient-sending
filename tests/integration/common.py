# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Shared helpers for the real-account tests. Output goes to tests/out/ (git-ignored)."""
import json
import pathlib
import statistics
import time
from datetime import datetime, timezone

import boto3

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "tests" / "out"
KEYS = {"PROFILE", "PREFIX", "REGION", "REPLICA_REGION", "SENDER"}
SIMULATOR = {
    "success": "success@simulator.amazonses.com",
    "bounce": "bounce@simulator.amazonses.com",
    "complaint": "complaint@simulator.amazonses.com",
    "suppressed": "suppressionlist@simulator.amazonses.com",
}


def load_config(path=None):
    path = pathlib.Path(path or ROOT / "tests" / "integration" / "config.env")
    cfg = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        if key not in KEYS:
            raise ValueError("unknown config key: %s" % key)
        cfg[key] = value
    missing = KEYS - set(cfg)
    if missing:
        raise ValueError("missing config keys: %s" % sorted(missing))
    return cfg


def session(cfg, region=None):
    return boto3.Session(profile_name=cfg["PROFILE"], region_name=region or cfg["REGION"])


def outputs(sess, stack):
    stacks = sess.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stacks.get("Outputs", [])}


def assert_simulator(params):
    """Every real-account test sends only to the SES mailbox simulator. Fails closed: anything it
    cannot check (no destination, raw content, bulk entries, reply-to, feedback address) is refused."""
    destination = params.get("Destination") or {}
    addresses = [address for key in ("ToAddresses", "CcAddresses", "BccAddresses") for address in destination.get(key) or []]
    if not addresses:
        raise ValueError("refusing to send: the message has no Destination addresses to check")
    for address in addresses:
        if address not in SIMULATOR.values():
            raise ValueError("refusing to send to %s: only mailbox simulator recipients are allowed" % address)
    if "BulkEmailEntries" in params:
        raise ValueError("refusing to send: BulkEmailEntries cannot be checked")
    if "Raw" in (params.get("Content") or {}):
        raise ValueError("refusing to send: Raw content can carry other recipients")
    for key in ("ReplyToAddresses", "FeedbackForwardingEmailAddress"):
        if params.get(key):
            raise ValueError("refusing to send: %s is not allowed in real-account tests" % key)


def message(cfg, kind="success", config_set=None, tenant=None, subject="sample test"):
    params = {
        "FromEmailAddress": cfg["SENDER"],
        "Destination": {"ToAddresses": [SIMULATOR[kind]]},
        "Content": {"Simple": {"Subject": {"Data": subject}, "Body": {"Text": {"Data": "Sample test message."}}}},
    }
    if config_set:
        params["ConfigurationSetName"] = config_set
    if tenant:
        params["TenantName"] = tenant
    assert_simulator(params)
    return params


def record(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = OUT / ("%s-%s.json" % (name, stamp))
    path.write_text(json.dumps(data, indent=2, default=str))
    print("wrote", path)
    return path


def percentile(values, pct):
    values = sorted(values)
    if not values:
        return None
    index = min(len(values) - 1, int(round(pct / 100.0 * (len(values) - 1))))
    return values[index]


def summarize(values):
    return {"n": len(values), "min": min(values), "p50": percentile(values, 50), "p95": percentile(values, 95),
            "max": max(values), "mean": round(statistics.mean(values), 2)} if values else {"n": 0}


def wait_until(predicate, timeout, interval=5.0):
    """Return seconds waited when predicate() is truthy, or None on timeout."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            return round(time.monotonic() - start, 1)
        time.sleep(interval)
    return None


def queue_depth(sqs, url):
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    return int(attrs["ApproximateNumberOfMessages"]) + int(attrs["ApproximateNumberOfMessagesNotVisible"])
