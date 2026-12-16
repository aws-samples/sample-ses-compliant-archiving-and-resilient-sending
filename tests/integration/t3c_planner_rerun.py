# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""T3c rerun: the slice planner with the truncation check against the real service.

Re-uses the 1200-message window that t3_export_limits.py recorded in tests/out/ (the newest t3-*.json).
Run: .venv/bin/python tests/integration/t3c_planner_rerun.py
"""
import glob
import json
import sys
import time
from datetime import datetime

import common
from ses_kit.export.api import MailManagerExportApi
from ses_kit.export.counter import S3ExportCounter
from ses_kit.export.planner import Context, run_slice
from ses_kit.export.verify import MailManagerSearchApi, count_archive
from t3_export_limits import MemoryStore, list_keys


def main():
    cfg = common.load_config()
    window = json.load(open(sorted(glob.glob(str(common.OUT / "t3-2*.json")))[-1]))["3b_window"]
    start, end = datetime.fromisoformat(window["from"]), datetime.fromisoformat(window["to"])
    sess = common.session(cfg)
    arch = common.outputs(sess, cfg["PREFIX"] + "-archive")
    bucket, archive_id = arch["ExportBucketName"], arch["ArchiveSgId"]
    mm = sess.client("mailmanager")
    archive_count = count_archive(MailManagerSearchApi(archive_id, client=mm), start, end)
    result = {"runs": 1, "max_results": 1000, "archive_count": archive_count.total, "capped_slices": archive_count.capped_slices}
    run = datetime.now().strftime("%H%M%S")
    store, alerts = MemoryStore(), []
    ctx = Context(api=MailManagerExportApi(archive_id, client=mm), store=store, archive_key="t3c-" + run,
                  uri_for=lambda s, e: "s3://%s/t3c/%s/%s/" % (bucket, run, s.strftime("%H%M%S-") + e.strftime("%H%M%S")),
                  max_results=1000, alert=alerts.append, sleep=time.sleep, clock=time.monotonic, deadline=time.monotonic() + 1500,
                  poll_seconds=4.0, exported_count=S3ExportCounter(s3=sess.client("s3")))
    began = time.monotonic()
    result["outcome"] = run_slice(ctx, start, end)
    result["seconds"] = round(time.monotonic() - began, 1)
    result["alerts"] = alerts
    result["slice_statuses"] = sorted(v["status"] for v in store.items.values())
    keys = [k for k in list_keys(sess, bucket, "t3c/%s/" % run) if k.endswith(".eml")]
    result["eml_objects_total"] = len(keys)
    names = {k.rsplit("/", 1)[1] for k in keys}
    result["distinct_messages_exported"] = len(names)
    result["all_archive_messages_covered"] = len(names) >= archive_count.total
    common.record("t3c", result)
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
