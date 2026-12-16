# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""T2: enqueue -> dispatcher -> SES -> archive -> export -> replica, one run, timings in seconds.

Sends only to SES mailbox simulator addresses. Writes its result to tests/out/ (git-ignored).
Run: .venv/bin/python tests/integration/t2_endtoend.py [--dry-run]
"""
import argparse
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import common
from ses_kit.export.api import MailManagerExportApi
from ses_kit.export.verify import MailManagerSearchApi, count_objects
from ses_kit.send.client import SendQueueClient

COUNT = 10  # per priority


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    args = parser.parse_args(argv)
    cfg = common.load_config()
    prefix = cfg["PREFIX"]
    if args.dry_run:
        print("would enqueue %d transactional (SG config set) and %d bulk (HK config set) simulator messages" % (COUNT, COUNT))
        return 0
    sess, replica = common.session(cfg), common.session(cfg, cfg["REPLICA_REGION"])
    send, arch = common.outputs(sess, prefix + "-send"), common.outputs(sess, prefix + "-archive")
    run_id = uuid.uuid4().hex[:8]
    result = {"run_id": run_id, "count_per_priority": COUNT, "runs": 1}
    client = SendQueueClient(send["TransactionalQueueUrl"], send["BulkQueueUrl"], send["PayloadBucketName"],
                             sqs=sess.client("sqs"), s3=sess.client("s3"))
    t0 = datetime.now(timezone.utc)
    for i in range(COUNT):
        tenant = "%s-BrandA" % prefix if i % 2 == 0 else None
        client.enqueue(common.message(cfg, config_set=arch["ConfigSetSgName"], tenant=tenant, subject="t2 sg tx %d" % i),
                       "transactional", "t2-%s-tx-%d" % (run_id, i))
        client.enqueue(common.message(cfg, config_set=arch["ConfigSetHkName"], tenant=tenant, subject="t2 hk bulk %d" % i),
                       "bulk", "t2-%s-bulk-%d" % (run_id, i))
    sqs = sess.client("sqs")
    drained = common.wait_until(lambda: common.queue_depth(sqs, send["TransactionalQueueUrl"]) == 0
                                and common.queue_depth(sqs, send["BulkQueueUrl"]) == 0, 300, 5)
    result["seconds_until_queues_empty"] = drained
    t1 = datetime.now(timezone.utc)
    result["dlq_depth"] = {"tx": common.queue_depth(sqs, send["TransactionalDlqUrl"]), "bulk": common.queue_depth(sqs, send["BulkDlqUrl"])}

    def archived(archive_id):
        return MailManagerSearchApi(archive_id, client=sess.client("mailmanager")).count(
            t0 - timedelta(minutes=1), datetime.now(timezone.utc) + timedelta(minutes=1), 1000)

    for label, archive_id in (("sg", arch["ArchiveSgId"]), ("hk", arch["ArchiveHkId"])):
        seconds = common.wait_until(lambda a=archive_id: archived(a) >= COUNT, 300, 10)
        result["archive_%s" % label] = {"seconds_until_all_visible": seconds, "count": archived(archive_id)}
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    export = {}
    for label, archive_id in (("sg", arch["ArchiveSgId"]), ("hk", arch["ArchiveHkId"])):
        api = MailManagerExportApi(archive_id, client=sess.client("mailmanager"))
        started = time.monotonic()
        uri = "s3://%s/t2/%s/%s/" % (arch["ExportBucketName"], run_id, label)
        try:
            export_id = api.start(t0 - timedelta(minutes=1), end, uri, 1000)
        except Exception as exc:  # record the exact refusal: this settles the permissions question
            export[label] = {"start_error": type(exc).__name__, "message": str(exc)[:300]}
            continue
        state, error = "QUEUED", None
        while time.monotonic() - started < 600:
            state, error = api.status(export_id)
            if state in ("COMPLETED", "FAILED", "CANCELLED"):
                break
            time.sleep(5)
        s3 = sess.client("s3")
        keys = []
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=arch["ExportBucketName"], Prefix="t2/%s/%s/" % (run_id, label)):
            keys += [o["Key"] for o in page.get("Contents", [])]
        export[label] = {"state": state, "error": error, "seconds": round(time.monotonic() - started, 1),
                         "objects": len(keys), "sample_keys": keys[:6],
                         "eml": count_objects(s3, arch["ExportBucketName"], "t2/%s/%s/" % (run_id, label), ".eml")}
    result["export"] = export
    rep = replica.client("s3")
    replica_bucket = common.outputs(replica, prefix + "-replica")["ReplicaBucketName"]
    source_total = sum(v.get("objects", 0) for v in export.values())

    def replicated():
        return sum(1 for _ in _list(rep, replica_bucket, "t2/%s/" % run_id)) >= source_total

    result["replica_seconds"] = common.wait_until(replicated, 600, 10)
    keys = list(_list(rep, replica_bucket, "t2/%s/" % run_id))
    result["replica_objects"] = len(keys)
    if keys:
        head = sess.client("s3").head_object(Bucket=arch["ExportBucketName"], Key=keys[0])
        result["source_replication_status"] = head.get("ReplicationStatus")
    result["finished"] = str(datetime.now(timezone.utc))
    common.record("t2", result)
    print(result)
    return 0


def _list(s3, bucket, prefix):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            yield item["Key"]


if __name__ == "__main__":
    sys.exit(main())
