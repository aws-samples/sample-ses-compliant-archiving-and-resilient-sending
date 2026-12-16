# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""T7: suppression-list, bounce and complaint events from the SES mailbox simulator, and the alerts they raise.

Creates (all tagged sample=ses-kit, all removed at the end): an SQS queue that captures every aws.ses event from
EventBridge, an EventBridge rule feeding it, and an SQS queue subscribed to the events stack alert topic.
Sends only to SES mailbox simulator addresses. Run: .venv/bin/python tests/integration/t7_suppression.py [--tenant TenantName] [--dry-run]
"""
import argparse
import json
import sys
import time
from datetime import datetime

import common

WAIT_SECONDS = 420
# The mailbox simulator's suppressionlist@ address only produces an ordinary bounce (measured), so a real
# OnAccountSuppressionList event needs a real address on the suppression list. example.com is reserved by IANA
# and never receives mail; the script verifies the address is on the list before the single send, and removes it after.
SUPPRESSED_TEST_ADDRESS = "sampletest-suppressed@example.com"


def queue_policy(queue_arn, service, source_arn):
    return json.dumps({"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": service}, "Action": "sqs:SendMessage", "Resource": queue_arn,
        "Condition": {"ArnEquals": {"aws:SourceArn": source_arn}}}]})


def drain(sqs, url, seconds):
    messages, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        response = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=5)
        for message in response.get("Messages", []):
            messages.append(json.loads(message["Body"]))
            sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
    return messages


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", default=None, help="send on behalf of this tenant (name without prefix)")
    parser.add_argument("--suppress-first", action="store_true",
                        help="put an example.com test address on the account suppression list (BOUNCE) for the run and send one "
                             "message to it, so SES reports a real OnAccountSuppressionList event; the entry is removed at the end")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    cfg = common.load_config()
    prefix = cfg["PREFIX"]
    if args.dry_run:
        print("would create a capture queue, an EventBridge rule and an alert queue, send 3 simulator messages, then clean up")
        return 0
    sess = common.session(cfg)
    sqs, events, sns, ses = (sess.client(n) for n in ("sqs", "events", "sns", "sesv2"))
    arch = common.outputs(sess, prefix + "-archive")
    topic_arn = common.outputs(sess, prefix + "-events")["AlertTopicArn"]
    tags = {"sample": "ses-kit"}
    result = {"runs": 1, "tenant": args.tenant}
    capture = sqs.create_queue(QueueName=prefix + "-t7-capture", tags=tags)["QueueUrl"]
    alerts = sqs.create_queue(QueueName=prefix + "-t7-alerts", tags=tags)["QueueUrl"]
    rule_name, subscription, suppressed_entry = prefix + "-t7-capture", None, False
    try:
        capture_arn = sqs.get_queue_attributes(QueueUrl=capture, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        alerts_arn = sqs.get_queue_attributes(QueueUrl=alerts, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        rule_arn = events.put_rule(Name=rule_name, EventPattern=json.dumps({"source": ["aws.ses"]}), Tags=[{"Key": "sample", "Value": "ses-kit"}])["RuleArn"]
        sqs.set_queue_attributes(QueueUrl=capture, Attributes={"Policy": queue_policy(capture_arn, "events.amazonaws.com", rule_arn)})
        events.put_targets(Rule=rule_name, Targets=[{"Id": "capture", "Arn": capture_arn}])
        sqs.set_queue_attributes(QueueUrl=alerts, Attributes={"Policy": queue_policy(alerts_arn, "sns.amazonaws.com", topic_arn)})
        subscription = sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=alerts_arn, ReturnSubscriptionArn=True)["SubscriptionArn"]
        time.sleep(10)
        if args.suppress_first:
            ses.put_suppressed_destination(EmailAddress=SUPPRESSED_TEST_ADDRESS, Reason="BOUNCE")
            suppressed_entry = True
            time.sleep(5)
            if ses.get_suppressed_destination(EmailAddress=SUPPRESSED_TEST_ADDRESS)["SuppressedDestination"]["Reason"] != "BOUNCE":
                raise SystemExit("the test address is not on the suppression list: refusing to send")
        tenant = "%s-%s" % (prefix, args.tenant) if args.tenant else None
        sent = {}
        for kind in ("suppressed", "bounce", "complaint"):
            sent[kind] = time.time()
            params = common.message(cfg, kind=kind, config_set=arch["ConfigSetSgName"], tenant=tenant, subject="t7 " + kind)
            if kind == "suppressed" and args.suppress_first:
                params["Destination"] = {"ToAddresses": [SUPPRESSED_TEST_ADDRESS]}  # deliberate exception, see the header
            ses.send_email(**params)
        result["sent_at"] = sent
        captured = drain(sqs, capture, WAIT_SECONDS)
        alert_messages = drain(sqs, alerts, 30)
        result["eventbridge_events"] = [{"detail-type": e.get("detail-type"), "eventType": (e.get("detail") or {}).get("eventType"),
                                         "destination": ((e.get("detail") or {}).get("mail") or {}).get("destination"),
                                         "bounce": (e.get("detail") or {}).get("bounce"), "complaint": (e.get("detail") or {}).get("complaint"),
                                         "time": e.get("time")} for e in captured]
        result["alerts"] = [{"subject": m.get("Subject"), "message": m.get("Message"), "timestamp": m.get("Timestamp")} for m in alert_messages]
        result["alert_count"] = len(alert_messages)
        stamps = [m.get("Timestamp") for m in alert_messages if m.get("Timestamp")]
        if stamps:
            first = min(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() for t in stamps)
            result["seconds_from_suppressed_send_to_first_alert"] = round(first - sent["suppressed"], 1)
    finally:
        if suppressed_entry:
            ses.delete_suppressed_destination(EmailAddress=SUPPRESSED_TEST_ADDRESS)
        if subscription and subscription != "pending confirmation":
            sns.unsubscribe(SubscriptionArn=subscription)
        try:
            events.remove_targets(Rule=rule_name, Ids=["capture"])
            events.delete_rule(Name=rule_name)
        except Exception as exc:  # report, do not hide a cleanup failure
            result["cleanup_error"] = type(exc).__name__
        for url in (capture, alerts):
            sqs.delete_queue(QueueUrl=url)
    common.record("t7%s" % ("-" + args.tenant if args.tenant else ""), result)
    print(json.dumps(result, indent=1, default=str)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
