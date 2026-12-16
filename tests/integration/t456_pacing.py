# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""T4, T5 and T6: pacing, priority under backlog, and throttle recovery against the real account.

  t4  3000 simulator messages sent directly at about twice the account rate versus through the dispatcher (3 rounds each)
  t5  transactional latency while a bulk backlog drains (redeploy the send stack with a rate cap first)
  t6  the dispatcher competes with a second sender for the account rate; nothing may be lost

Sends only to SES mailbox simulator addresses. Run: .venv/bin/python tests/integration/t456_pacing.py {t4|t5|t6} [--dry-run]
"""
import argparse
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import common
from ses_kit.send.client import SendQueueClient


def clients(cfg):
    sess = common.session(cfg)
    arch, send = common.outputs(sess, cfg["PREFIX"] + "-archive"), common.outputs(sess, cfg["PREFIX"] + "-send")
    client = SendQueueClient(send["TransactionalQueueUrl"], send["BulkQueueUrl"], send["PayloadBucketName"],
                             sqs=sess.client("sqs"), s3=sess.client("s3"))
    return sess, arch, send, client


def enqueue_many(client, cfg, config_set, count, prefix, priority="bulk", subject="msg", threads=32):
    """Enqueue `count` simulator messages with a thread pool (a sequential producer runs at only about 9 per second
    and would then, not the dispatcher, set the measured throughput). Returns {dedupe id: enqueue time}."""
    stamps = {}

    def one(index):
        stamps[prefix + str(index)] = time.time()
        client.enqueue(common.message(cfg, config_set=config_set, subject="%s %d" % (subject, index)), priority, prefix + str(index))

    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, range(count)))
    return stamps


def dedupe_items(sess, table, prefix):
    """All dedupe records whose id starts with prefix: {id: sent_at}."""
    ddb, found, kwargs = sess.client("dynamodb"), {}, {}
    while True:
        page = ddb.scan(TableName=table, FilterExpression="begins_with(id, :p)", ExpressionAttributeValues={":p": {"S": prefix}}, **kwargs)
        for item in page["Items"]:
            found[item["id"]["S"]] = int(item["sent_at"]["N"])
        if "LastEvaluatedKey" not in page:
            return found
        kwargs = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def metric_sum(sess, name, start, end, stat="Sum"):
    points = sess.client("cloudwatch").get_metric_statistics(
        Namespace="SesKit/Send", MetricName=name, StartTime=start, EndTime=end, Period=60, Statistics=[stat])["Datapoints"]
    return sorted(((p["Timestamp"], p[stat]) for p in points))


def direct_sustained(sess, cfg, config_set, count, rate, threads=64):
    """Send `count` messages as close to `rate` per second as a paced thread pool allows, with SDK retries off."""
    ses = sess.client("sesv2", config=Config(retries={"mode": "standard", "total_max_attempts": 1}, max_pool_connections=threads))
    outcomes, messages, lock = {"ok": 0}, set(), threading.Lock()
    began = time.monotonic()

    def one(index):
        delay = began + index / float(rate) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        try:
            ses.send_email(**common.message(cfg, config_set=config_set, subject="direct %d" % index))
            with lock:
                outcomes["ok"] += 1
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            with lock:
                outcomes[code] = outcomes.get(code, 0) + 1
                messages.add(exc.response["Error"]["Message"][:120])
        except Exception as exc:  # a dropped connection on the test host is a result too, not a crash
            with lock:
                outcomes[type(exc).__name__] = outcomes.get(type(exc).__name__, 0) + 1

    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, range(count)))
    return {"count": count, "target_rate": rate, "seconds": round(time.monotonic() - began, 2), "outcomes": outcomes,
            "error_messages": sorted(messages)}


def direct_burst(sess, cfg, config_set, count, threads=64):
    ses = sess.client("sesv2", config=Config(retries={"mode": "standard", "total_max_attempts": 1}, max_pool_connections=threads))
    outcomes = {"ok": 0}
    messages = set()
    lock = threading.Lock()

    def one(index):
        try:
            ses.send_email(**common.message(cfg, config_set=config_set, subject="direct %d" % index))
            with lock:
                outcomes["ok"] += 1
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            with lock:
                outcomes[code] = outcomes.get(code, 0) + 1
                messages.add(exc.response["Error"]["Message"][:120])

    started = time.monotonic()
    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, range(count)))
    return {"seconds": round(time.monotonic() - started, 2), "outcomes": outcomes, "error_messages": sorted(messages)}


def through_dispatcher(sess, cfg, arch, send, client, count, label, priority="bulk"):
    run = uuid.uuid4().hex[:8]
    prefix = "%s-%s-" % (label, run)
    sqs = sess.client("sqs")
    began = datetime.now(timezone.utc)
    started = time.monotonic()
    enqueued = enqueue_many(client, cfg, arch["ConfigSetSgName"], count, prefix, priority, label)
    result_enqueue_seconds = round(time.monotonic() - started, 1)
    # SQS queue-depth statistics are approximate and can read 0 early, so completion and timing come from the
    # dedupe records the dispatcher writes (sent_at, epoch seconds), polled until every id is there.
    items = {}

    def all_recorded():
        items.clear()
        items.update(dedupe_items(sess, send["DedupeTableName"], prefix))
        return len(items) >= count

    drained = common.wait_until(all_recorded, 900, 5)
    seconds_total = round(max(items.values()) - min(enqueued.values()), 1) if items else None
    time.sleep(70)  # let the one-minute metrics land
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    sqs = sess.client("sqs")
    return {"run": run, "prefix": prefix, "enqueued": count, "enqueue_seconds": result_enqueue_seconds,
            "seconds_first_enqueue_to_last_send": seconds_total, "all_sent": drained is not None,
            "sent_recorded": len(items),
            "send_window_seconds": round(max(items.values()) - min(items.values()), 1) if items else None,
            "messages_per_second_in_send_window": round(len(items) / max(1, max(items.values()) - min(items.values())), 1) if items else None,
            "dlq": {"tx": common.queue_depth(sqs, send["TransactionalDlqUrl"]), "bulk": common.queue_depth(sqs, send["BulkDlqUrl"])},
            "throttled": sum(v for _, v in metric_sum(sess, "Throttled", began - timedelta(minutes=1), end)),
            "enqueued_at": enqueued, "sent_at": items}


def t4(cfg, args):
    sess, arch, send, client = clients(cfg)
    quota = sess.client("sesv2").get_account()["SendQuota"]
    result = {"account_limits": quota, "rounds": 3, "pause_between_rounds_seconds": 120, "messages_per_variant": 3000,
              "direct_target_rate": 100, "direct": [], "dispatcher": []}
    for round_no in range(3):
        result["direct"].append(direct_sustained(sess, cfg, arch["ConfigSetSgName"], 3000, 100))
        print("direct", result["direct"][-1])
        time.sleep(30)
        d = through_dispatcher(sess, cfg, arch, send, client, 3000, "t4")
        d.pop("enqueued_at"), d.pop("sent_at")
        result["dispatcher"].append(d)
        print("dispatcher", d)
        if round_no < 2:
            time.sleep(120)
    common.record("t4", result)


def t5(cfg, args):
    sess, arch, send, client = clients(cfg)
    result = {"note": "send stack must be deployed with --rate-cap 10 for the backlog run", "rate_cap_env": sess.client("lambda").get_function_configuration(
        FunctionName=cfg["PREFIX"] + "-dispatcher")["Environment"]["Variables"].get("RATE_CAP")}
    base = through_dispatcher(sess, cfg, arch, send, client, 20, "t5base", "transactional")
    result["baseline_latency_seconds"] = common.summarize([base["sent_at"][k] - base["enqueued_at"][k] for k in base["sent_at"]])
    run = uuid.uuid4().hex[:8]
    sqs = sess.client("sqs")
    bulk_prefix, tx_prefix = "t5bulk-%s-" % run, "t5tx-%s-" % run
    began = time.monotonic()
    enqueue_many(client, cfg, arch["ConfigSetSgName"], 600, bulk_prefix, "bulk", "bulk")
    time.sleep(5)
    enqueued = enqueue_many(client, cfg, arch["ConfigSetSgName"], 20, tx_prefix, "transactional", "tx")
    def recorded(prefix, count):
        return lambda: len(dedupe_items(sess, send["DedupeTableName"], prefix)) >= count

    tx_done = common.wait_until(recorded(tx_prefix, 20), 900, 3)
    bulk_depth_when_tx_done = len(dedupe_items(sess, send["DedupeTableName"], bulk_prefix))
    bulk_done = common.wait_until(recorded(bulk_prefix, 600), 1200, 5)
    items = dedupe_items(sess, send["DedupeTableName"], tx_prefix)
    result["backlog"] = {"bulk": 600, "tx_latency_seconds": common.summarize([items[k] - enqueued[k] for k in items if k in enqueued]),
                         "tx_sent_recorded": len(items), "bulk_sent_when_last_tx_was_sent": bulk_depth_when_tx_done,
                         "seconds_until_bulk_empty": round(time.monotonic() - began, 1) if bulk_done is not None else None,
                         "bulk_sent_recorded": len(dedupe_items(sess, send["DedupeTableName"], bulk_prefix))}
    common.record("t5", result)


def t6(cfg, args):
    sess, arch, send, client = clients(cfg)
    run = uuid.uuid4().hex[:8]
    prefix = "t6-%s-" % run
    began = datetime.now(timezone.utc)
    competitor = {}

    def compete():
        # a second sender that shares the account rate: 2700 messages paced at about 45 per second (60 s)
        competitor.update(direct_sustained(sess, cfg, arch["ConfigSetSgName"], 2700, 45, threads=16))

    thread = threading.Thread(target=compete)
    thread.start()
    enqueue_many(client, cfg, arch["ConfigSetSgName"], 1500, prefix, "bulk", "t6")
    thread.join()
    stopped_at = datetime.now(timezone.utc)
    sqs = sess.client("sqs")
    drain_started = time.monotonic()
    drained = common.wait_until(lambda: len(dedupe_items(sess, send["DedupeTableName"], prefix)) >= 1500, 1500, 5)
    time.sleep(70)
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    rates = common_metric(sess, "CurrentRate", began - timedelta(minutes=1), end)
    items = dedupe_items(sess, send["DedupeTableName"], prefix)
    result = {"competitor": competitor, "competitor_stopped_at": str(stopped_at), "drained_after_seconds": drained,
              "ids_sent_recorded": len(items), "dlq": {"tx": common.queue_depth(sqs, send["TransactionalDlqUrl"]), "bulk": common.queue_depth(sqs, send["BulkDlqUrl"])},
              "throttled_by_minute": [(str(t), v) for t, v in metric_sum(sess, "Throttled", began - timedelta(minutes=1), end)],
              "current_rate_min_by_minute": [(str(t), v) for t, v in rates["Minimum"]],
              "current_rate_max_by_minute": [(str(t), v) for t, v in rates["Maximum"]],
              "resolution": "CloudWatch one-minute statistics; one run"}
    common.record("t6", result)


def common_metric(sess, name, start, end):
    out = {}
    for stat in ("Minimum", "Maximum"):
        out[stat] = metric_sum(sess, name, start, end, stat)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test", choices=["t4", "t5", "t6"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    cfg = common.load_config()
    if args.dry_run:
        print("would run", args.test, "against", cfg["PREFIX"], "in", cfg["REGION"])
        return 0
    {"t4": t4, "t5": t5, "t6": t6}[args.test](cfg, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
