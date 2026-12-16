# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""T3: how the archive export behaves at its limits. Measured, not assumed.

Sub-experiments (each result is recorded separately in tests/out/):
  3a  which MaxResults values StartArchiveExport accepts, and what happens when fewer than the
      matching messages are allowed
  3b  a window with more than 1000 messages exported with MaxResults 1000 and with the largest
      accepted value
  3c  the exporter's slice planner against the real service
  3d  is the end of the export range inclusive (the same message in two adjacent ranges)?
  3e  does a repeat export to the same prefix overwrite or add objects?

Sends only to SES mailbox simulator addresses. Run: .venv/bin/python tests/integration/t3_export_limits.py [--dry-run] [--skip-send]
"""
import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timedelta, timezone

import common
from ses_kit.export.api import MailManagerExportApi
from ses_kit.export.planner import Context, run_slice
from ses_kit.export.verify import MailManagerSearchApi, count_archive

SMALL = 20
LARGE = 1200
PROBE_VALUES = [1, 5, 20, 21, 999, 1000, 1001, 10000, 25000, 50000, 250000, 250001, 1000000, 2147483647]


class MemoryStore:
    def __init__(self):
        self.items = {}

    def get_slice(self, archive_key, key):
        return self.items.get((archive_key, key))

    def put_slice(self, archive_key, key, item):
        self.items[(archive_key, key)] = dict(item)


def send_batch(sess, cfg, config_set, count, label, rate=35.0):
    ses = sess.client("sesv2")
    started = time.monotonic()
    first = datetime.now(timezone.utc)
    for index in range(count):
        ses.send_email(**common.message(cfg, config_set=config_set, subject="t3 %s %d" % (label, index)))
        wait = (index + 1) / rate - (time.monotonic() - started)
        if wait > 0:
            time.sleep(wait)
    return first, datetime.now(timezone.utc)


def run_export(api, sess, bucket, start, end, prefix, max_results, timeout=900):
    """Start one export and wait for it. Returns a record of exactly what the service did."""
    record = {"from": start.isoformat(), "to": end.isoformat(), "max_results": max_results, "prefix": prefix}
    began = time.monotonic()
    try:
        export_id = api.start(start, end, "s3://%s/%s" % (bucket, prefix), max_results)
    except Exception as exc:  # the exact refusal is the finding
        record["start_error"] = {"type": type(exc).__name__, "message": str(exc)[:400]}
        return record
    record["export_id"] = export_id
    while time.monotonic() - began < timeout:
        state, error = api.status(export_id)
        record["state"], record["error"] = state, error
        if state in ("COMPLETED", "FAILED", "CANCELLED"):
            break
        time.sleep(4)
    record["seconds"] = round(time.monotonic() - began, 1)
    record["keys"] = list_keys(sess, bucket, prefix)
    record["eml"] = sum(1 for k in record["keys"] if k.endswith(".eml"))
    return record


def list_keys(sess, bucket, prefix):
    keys = []
    for page in sess.client("s3").get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys += [o["Key"] for o in page.get("Contents", [])]
    return keys


def digests(sess, bucket, keys):
    s3 = sess.client("s3")
    out = {}
    for key in keys:
        if key.endswith(".eml"):
            out[key] = hashlib.sha256(s3.get_object(Bucket=bucket, Key=key)["Body"].read()).hexdigest()
    return out


def wait_archived(search, start, expected, timeout=600):
    def visible():
        total = count_archive(search, start - timedelta(minutes=1), datetime.now(timezone.utc) + timedelta(minutes=1))
        return total.total >= expected
    return common.wait_until(visible, timeout, 15)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    cfg = common.load_config()
    if args.dry_run:
        print("would send %d + %d simulator messages and run exports for probes %s" % (SMALL, LARGE, PROBE_VALUES))
        return 0
    sess = common.session(cfg)
    arch = common.outputs(sess, cfg["PREFIX"] + "-archive")
    bucket, archive_id = arch["ExportBucketName"], arch["ArchiveSgId"]
    mm = sess.client("mailmanager")
    api = MailManagerExportApi(archive_id, client=mm)
    search = MailManagerSearchApi(archive_id, client=mm)
    run = datetime.now(timezone.utc).strftime("%H%M%S")
    result = {"run": run, "runs": 1}

    # ---- 3a: small window (20 messages), probe MaxResults values ---------------------------
    s0, s1 = send_batch(sess, cfg, arch["ConfigSetSgName"], SMALL, "small")
    result["small_window"] = {"from": s0.isoformat(), "to": s1.isoformat(), "seen_after_seconds": wait_archived(search, s0, SMALL)}
    w_start, w_end = s0 - timedelta(seconds=2), s1 + timedelta(seconds=2)
    probes = []
    for value in PROBE_VALUES:
        probes.append(run_export(api, sess, bucket, w_start, w_end, "t3/%s/probe-%d/" % (run, value), value))
        print("probe", value, {k: v for k, v in probes[-1].items() if k in ("state", "error", "start_error", "eml")})
    result["3a_probes"] = probes
    accepted = [p["max_results"] for p in probes if "export_id" in p and p.get("state") == "COMPLETED" and p.get("eml", 0) >= SMALL]
    largest_ok = max(accepted) if accepted else 1000
    result["3a_largest_accepted_value_that_exported_everything"] = largest_ok

    # ---- 3b: more than 1000 messages -------------------------------------------------------
    b0, b1 = send_batch(sess, cfg, arch["ConfigSetSgName"], LARGE, "large")
    seen = wait_archived(search, b0, LARGE, timeout=900)
    big_start, big_end = b0 - timedelta(seconds=2), b1 + timedelta(seconds=2)
    counted = count_archive(search, big_start, big_end)
    result["3b_window"] = {"from": big_start.isoformat(), "to": big_end.isoformat(), "seen_after_seconds": seen,
                           "archive_count": counted.total, "capped_slices": counted.capped_slices}
    result["3b_max1000"] = run_export(api, sess, bucket, big_start, big_end, "t3/%s/big-1000/" % run, 1000)
    result["3b_max_large"] = run_export(api, sess, bucket, big_start, big_end, "t3/%s/big-%d/" % (run, largest_ok), largest_ok)
    print("3b", {k: v for k, v in result["3b_max1000"].items() if k != "keys"})
    print("3b large", {k: v for k, v in result["3b_max_large"].items() if k != "keys"})

    # ---- 3c: the planner against the real service ------------------------------------------
    store, alerts, started = MemoryStore(), [], time.monotonic()
    ctx = Context(api=api, store=store, archive_key="t3-" + run,
                  uri_for=lambda s, e: "s3://%s/t3/%s/planner/%s/" % (bucket, run, s.strftime("%H%M%S-") + e.strftime("%H%M%S")),
                  max_results=1000, alert=alerts.append, sleep=time.sleep, clock=time.monotonic,
                  deadline=time.monotonic() + 1500, poll_seconds=4.0)
    outcome = run_slice(ctx, big_start, big_end)
    planner_keys = list_keys(sess, bucket, "t3/%s/planner/" % run)
    result["3c_planner"] = {"outcome": outcome, "seconds": round(time.monotonic() - started, 1), "alerts": alerts,
                            "slices_recorded": len(store.items), "statuses": sorted({v["status"] for v in store.items.values()}),
                            "eml_total": sum(1 for k in planner_keys if k.endswith(".eml")),
                            "archive_count": counted.total}

    # ---- 3d: inclusive end? ----------------------------------------------------------------
    search_id = mm.start_archive_search(ArchiveId=archive_id, FromTimestamp=big_start, ToTimestamp=big_end, MaxResults=1000)["SearchId"]
    for _ in range(120):
        if mm.get_archive_search(SearchId=search_id)["Status"]["State"] == "COMPLETED":
            break
        time.sleep(2)
    rows = sorted(mm.get_archive_search_results(SearchId=search_id)["Rows"], key=lambda r: r["ReceivedTimestamp"])
    middle = rows[len(rows) // 2]["ReceivedTimestamp"]
    left = run_export(api, sess, bucket, big_start, middle, "t3/%s/b-left/" % run, 5000)
    right = run_export(api, sess, bucket, middle, big_end, "t3/%s/b-right/" % run, 5000)
    left_d, right_d = digests(sess, bucket, left["keys"]), digests(sess, bucket, right["keys"])
    shared = set(left_d.values()) & set(right_d.values())
    result["3d_boundary"] = {"split_at": str(middle), "left_eml": left["eml"], "right_eml": right["eml"],
                             "shared_messages": len(shared), "left_error": left.get("error"), "right_error": right.get("error"),
                             "union": len(set(left_d.values()) | set(right_d.values()))}

    # ---- 3e: repeat export to the same prefix ----------------------------------------------
    again = run_export(api, sess, bucket, big_start, middle, "t3/%s/b-left/" % run, 5000)
    versions = sess.client("s3").list_object_versions(Bucket=bucket, Prefix="t3/%s/b-left/" % run)
    keys_after = list_keys(sess, bucket, "t3/%s/b-left/" % run)
    result["3e_repeat"] = {"keys_first": len(left["keys"]), "keys_after": len(keys_after), "same_key_names": sorted(left["keys"]) == sorted(keys_after),
                           "versions_total": len(versions.get("Versions", [])), "state": again.get("state"), "error": again.get("error")}
    result["finished"] = str(datetime.now(timezone.utc))
    common.record("t3", result)
    print(json.dumps({k: v for k, v in result.items() if k.startswith("3")}, default=str)[:3000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
