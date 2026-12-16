# Operations runbook

Day-two procedures for the five stacks. Names assume `--prefix <prefix>`; replace `<prefix>`, `<region>` and the other placeholders. Where a procedure was run for the tests, the README says so; the rest is described from the code and is marked "not exercised".

## Alarms

Every alarm publishes to the SNS topic of its own stack (`<prefix>-export-alerts`, `<prefix>-send-alerts`, `<prefix>-event-alerts`). You only receive an email if you passed `--alert-email` and confirmed the subscription. The alarms were deployed in the test account. In T8 (one run) two of them (`<prefix>-events-function-dlq` and `<prefix>-event-alert-errors`) went to `ALARM` and the notifications were delivered through the SNS topic to a subscribed SQS queue. Notification by email was not tested.

| Alarm | Fires when | First thing to check |
|---|---|---|
| `<prefix>-exporter-errors` | The exporter Lambda raised an error in the last hour. | CloudWatch log group `/aws/lambda/<prefix>-exporter`: the exception type. An error for one archive does not stop the other; the Lambda still ends in error so the alarm fires. Typical causes: a permission change on the export bucket or key, or the Mail Manager service being unavailable. |
| `<prefix>-export-behind-sg`, `<prefix>-export-behind-hk` | `DaysBehind` is 1 or more for three consecutive hours: a finished day has not been exported. | The exporter logs, then the slice records of that archive (next section). A `FAILED_FINAL` slice blocks the cursor. If there is no failure, the exporter may simply be running out of time: the hourly runs catch up. |
| `<prefix>-dispatcher-errors` | The dispatcher raised errors in 3 of the last 5 minutes. | Log group `/aws/lambda/<prefix>-dispatcher`. Throttling is handled inside a run and is not an error; an error is something unexpected (a permission, a missing queue, a timeout). |
| `<prefix>-dispatcher-paused` | Metric `Paused` was 1 for 2 minutes: sending stopped because the 24-hour quota is used up, or sending is paused or the account is suspended. Messages stay in the queues. | `aws sesv2 get-account`: `SendingEnabled`, `SendQuota` and `SentLast24Hours`. After a quota pause the dispatcher resumes by itself when the rolling 24-hour count drops (unit-tested only, not exercised). |
| `<prefix>-dispatcher-delete-failures` | Metric `DeleteFailures` was 1 or more in 5 minutes: mail was sent but could not be deleted from the queue. | The dispatcher role's permissions on SQS (the queues use the AWS managed key `alias/aws/sqs`, which needs no statement in the role; if you replace it with a key of your own, the role needs kms permissions on that key). The message will be sent again after the dedupe window if the guard entry is gone. |
| `<prefix>-transactional-waiting` | The oldest transactional message has waited more than 120 seconds for 3 minutes. | Dispatcher health first (errors, `Paused`, `CurrentRate`), then whether the account rate is being used by other senders. |
| `<prefix>-bulk-waiting` | The oldest bulk message is older than `BulkAgeAlarmSeconds` (default 3600) in a 5-minute period. | Expected during a large batch: compare with queue depth and the send rate. Persistent transactional traffic can starve bulk (see docs/architecture.md). |
| `<prefix>-transactional-dlq`, `<prefix>-bulk-dlq` | A message is in the dead-letter queue. | The `Reason` message attribute (see DLQ handling). |
| `<prefix>-event-alert-errors` | The alert Lambda raised an error, so an SES event may not have been reported. | Log group `/aws/lambda/<prefix>-event-alert`; then read the daily digest as the safety net. |
| `<prefix>-export-function-dlq`, `<prefix>-send-function-dlq`, `<prefix>-events-function-dlq` | A message is in the function dead-letter queue of that stack: an asynchronous invocation of a Lambda function failed after its retries. | See "Function dead-letter queue" below. |

## A `FAILED_FINAL` slice

A slice is `FAILED_FINAL` when its export failed three times for a reason other than size, or when it is down to one minute and the service still says there are too many messages (or the count check says the export hit `MaxResults`). The exporter then publishes an alert ("Export slice ... failed permanently for archive ...") and stops moving the cursor for that archive; `DaysBehind` rises and the `export-behind-` alarm follows. The record stays until you delete it, so the exporter does not retry by itself.

1. Read the alert text or the exporter log: it names the slice key (`YYYYMMDDTHHMMSSZ/YYYYMMDDTHHMMSSZ`, UTC) and the error.
2. Fix the cause (for example a bucket or key policy). Mail Manager reports the error in the export status (`aws mailmanager get-archive-export --export-id <id>`).
3. Delete the slice item so that the next run starts it again. The table name is the `StateTableName` output of the `export` stack; the key is `pk` = the archive id and `sk` = `SLICE#` plus the slice key:

```bash
TABLE=$(aws cloudformation describe-stacks --region <region> --stack-name <prefix>-export \
  --query "Stacks[0].Outputs[?OutputKey=='StateTableName'].OutputValue" --output text)
aws dynamodb query --region <region> --table-name "$TABLE" \
  --key-condition-expression "pk = :a" --expression-attribute-values '{":a":{"S":"<archive id>"}}'
aws dynamodb delete-item --region <region> --table-name "$TABLE" \
  --key '{"pk":{"S":"<archive id>"},"sk":{"S":"SLICE#20261204T160000Z/20261205T160000Z"}}'
```

If the failure was a split slice (a day cut into halves), delete the failed half and, if you want the whole day redone, also the parent slice item (`SPLIT`) and its siblings. Anything already exported stays in S3 as extra objects. Deleting a slice item is not exercised in a real account; the next run is expected to start it again.

## Re-export a day and promote the `.fixed` prefix by hand

Use this when a day must be exported again (for example after a policy fix, or when `verify` reports `missing`).

1. Dry run, then run:

```bash
PYTHONPATH=src python3 -m ses_kit.export.backfill --archive-id <archive id> --bucket <export bucket> \
  --prefix sg-customers --table <state table> --date 20261205 --tz <TimeZone of the stack> \
  --region <region> --dry-run
PYTHONPATH=src python3 -m ses_kit.export.backfill ... --yes
```

   The window is the local day; the target is `<prefix>/YYYY/MM/DD.fixed/`. `--max-results` defaults to 250000; `--wait-seconds` (default 3600) is how long the command waits. Exit code 0 means done, 1 means not done. A failed run is stored under `fixed:<run id>:<archive id>`; to try again use a new `--run-id` or delete that item. The command can publish failures to an SNS topic (`--topic-arn`).
2. Check it: `PYTHONPATH=src python3 -m ses_kit.export.verify ... --date 20261205 --fixed` (same arguments as the normal check).
3. Promote it by hand. The kit never promotes. The original day folder is untouched, and the original and the `.fixed` objects have different `<export id>` folders, so a copy does not overwrite anything except the zero-byte marker (the bucket is versioned):

```bash
aws s3 cp --recursive s3://<export bucket>/sg-customers/2026/12/05.fixed/ s3://<export bucket>/sg-customers/2026/12/05/
```

   This copy step was not run in a real account. After it, the day holds the objects of both exports; readers of the export must de-duplicate by message id, and `verify` will report `extra`, which is not a failure. If your process needs a single export per day, record which export id is authoritative instead of deleting the others (versioning and, if you turned it on, Object Lock make deletion hard on purpose).

## Reading the dispatcher metrics

The dispatcher writes CloudWatch embedded metrics to the namespace `SesKit/Send` once per run (no dimensions). The exporter writes `DaysBehind` to `SesKit/Export` with the dimension `Archive` (`sg` or `hk`).

| Metric | Meaning |
|---|---|
| `Sent` | Messages sent in the run. |
| `Throttled` | Messages SES answered with a rate error (retried later). A few are normal when another sender shares the limit. |
| `DeadLettered` | Messages moved to a DLQ in the run. |
| `Deduped` | Messages deleted without a send because they were already sent. |
| `Requeued` | Messages released for a later retry (backoff). |
| `CurrentRate` | Send rate in messages per second at the end of the run (the ceiling is `Utilization` x `MaxSendRate`, or `RateCap`). |
| `Paused` | 1 when the run stopped sending (quota, paused or suspended account, quota guard). |
| `Pulls`, `PulledMessages` | Number of queue pulls that returned messages, and how many messages they held. |
| `ReceiveSeconds` | Time spent in SQS receive calls. |
| `WaitSeconds` | Time the main thread waited for the send workers. |
| `TokenWaitSeconds` | Time spent sleeping until the token bucket allowed a send. |
| `MarkFailures` | Duplicate-guard writes that failed after a successful send. |
| `DeleteFailures` | Queue deletes that failed after a send or a duplicate hit (alarmed). |

Reading guide (from the definitions in the code): if `TokenWaitSeconds` is most of the run, the rate setting limits you, which is intended. If `WaitSeconds` is most of the run and `CurrentRate` is below the ceiling, the workers or the CPU limit you: raise `DispatcherMemoryMb` first (measured: 256 MB about 13 per second, 1769 MB about 33 to 38), then `SendWorkers`. A `CurrentRate` far below the ceiling at the end of a run means a throttle episode just happened.

## Raising the SES limit

The account `MaxSendRate` and `Max24HourSend` are raised by a request in AWS Support Center (see "Increasing your Amazon SES sending quotas" in the SES Developer Guide). The dispatcher reads `MaxSendRate` at the start of each run, so a new limit is used within a minute without a redeploy. It does not make pacing unnecessary:

- The limit is shared by every sender in the account and Region, including senders that do not use the dispatcher. Sending above the rate for a sustained period is rejected (measured: about one third of a 100-per-second sender was rejected against a limit of 50).
- One dispatcher is CPU bound at about 33 to 38 messages per second at the default memory, so a higher limit does not raise its throughput; more throughput needs a second dispatcher.
- A burst that fits today's limit can exceed tomorrow's.

## DLQ handling

A message reaches a DLQ when it cannot be decoded, when SES gives a permanent error (the error code is in the `Reason` message attribute; the SES text is not kept because it can contain an address), or after 100 receives. DLQ retention is 14 days; the body is the original queue message.

1. Read a message and its `Reason` (`aws sqs receive-message --queue-url <dlq url> --attribute-names All --message-attribute-names All`).
2. Fix the cause: for example an unverified identity (`MailFromDomainNotVerifiedException`, `NotFoundException`), an invalid parameter, or the dispatcher role.
3. Only then redrive. Either use "Start DLQ redrive" in the SQS console, or:

```bash
aws sqs start-message-move-task --source-arn <dlq arn> --region <region>
```

   A message that cannot succeed (for example a message that cannot be decoded) goes back to the DLQ. Messages already sent in the last 24 hours (and not yet expired in the guard table) are skipped by the dedupe check. DLQ queue URLs are outputs of the `send` stack (`TransactionalDlqUrl`, `BulkDlqUrl`).

## Function dead-letter queue

Each of the `export`, `send` and `events` stacks has a queue `<prefix>-<stack>-function-dlq` (SQS, encrypted with the AWS managed key `alias/aws/sqs`, 14 days retention) that is set as the dead-letter target of its Lambda functions. This is not the message DLQ of the send stack (`<prefix>-transactional-dlq`, `<prefix>-bulk-dlq`), which holds mail.

A message in it means: a function was started asynchronously (by the schedule or by EventBridge), failed, and Lambda had used up its retries. The body is the original event, not the mail. The retries are set with an `AWS::Lambda::EventInvokeConfig`: 0 for the exporter and the dispatcher (the next scheduled run repeats the work: the exporter does not move its cursor after a failed day, and a failed dispatcher run leaves its messages in the queues) and 2 for the alert and digest functions. The same resource sets `MaximumEventAgeInSeconds` to 3600: an asynchronous event older than one hour is dropped and not retried, which for the scheduled functions means the next run does the work. The alarm `<prefix>-<stack>-function-dlq` fires on 1 or more visible messages in 5 minutes.

1. Read the function's log group (`/aws/lambda/<prefix>-exporter`, `-dispatcher`, `-event-alert` or `-suppression-digest`) around the time of the message; the error is there. The message attributes of the dead-letter message (`ErrorCode`, `ErrorMessage`) say how the invocation failed.
2. For the alert function, the event in the message is the SES bounce or complaint event that was not reported; the daily digest lists suppressed addresses as the safety net.
3. After the cause is fixed, delete the messages (`aws sqs purge-queue --queue-url <url>`), or leave them: they expire after 14 days. Nothing reads this queue automatically, and nothing sends them again. The alarm clears when the queue is empty.

A failing dispatcher produces one dead-letter message per minute until it is fixed, so purge the queue after a longer outage. In T8 (one deployment) all four functions reported the dead-letter target and the retry settings (0 and 2 retries, event age 3600 s), and one asynchronous invoke of the alert function with a payload that raises landed, after its retries, in the events function dead-letter queue with the error message attribute, and the alarm went to `ALARM`. The path was run for the alert function only (one run); the exporter, dispatcher and digest functions were not invoked that way. The purge advice is not tested.

## Permissions to deploy

`scripts/deploy.sh` is meant for an administrator-level role. Two things in the templates need more than the services' own create calls:

- Both DynamoDB tables (the export state table and the send stack duplicate-guard table) are encrypted with the archive KMS key, a customer managed key. When a table is created or updated with that key, DynamoDB creates grants on it for the identity that deploys, so that identity needs `kms:CreateGrant`, `kms:DescribeKey` and use of the key (`kms:Encrypt`, `kms:Decrypt`, `kms:ReEncrypt*`, `kms:GenerateDataKey*`); see "Using a customer managed key" in the DynamoDB encryption at rest usage notes. The archive key policy has the account root statement, so an IAM policy in the account can grant these; an administrator role already has them. A narrower deploy role needs them added, otherwise the `export` and `send` stacks fail on the table with an access error from KMS (inferred; not reproduced).
- The `send` stack takes the key from the `KeyArn` output of the `archive` stack, so deploy `archive` first (`deploy.sh` stops with a message when the output is missing). The queues use the AWS managed key `alias/aws/sqs`; its key policy lets principals of the same account use it through SQS, so producers in the account need no key permission. A producer in another account cannot use these queues, because that key policy cannot be changed.
- The log groups of the `export`, `send` and `events` stacks are encrypted with the archive key (parameter `KeyArn`, which `deploy.sh` reads from the `archive` stack; the `events` stack takes it now as well, so deploy `archive` first and redeploy it before the others). The key policy of the archive stack has a statement for `logs.<region>.amazonaws.com` limited by the encryption context to the log groups `/aws/lambda/<prefix>-*` of the account, as in the CloudWatch Logs documentation page "Encrypt log data in CloudWatch Logs using AWS KMS". The identity that creates a log group with a key needs `kms:DescribeKey` on it (the account root statement lets an IAM policy grant it; an administrator has it). Each function's managed policy also has one statement on the archive key (`kms:Encrypt`, `kms:Decrypt`, `kms:ReEncrypt*`, `kms:GenerateDataKey*`, `kms:DescribeKey`) with the condition `kms:ViaService` = `logs.<region>.amazonaws.com`, the variant that the same documentation page describes for the principal that writes to an encrypted log group. In T8 (one fresh deployment, one run) all four log groups had the archive key as `kmsKeyId`, the dispatcher log group held events and the custom metrics appeared, so log writes into the encrypted groups worked with these statements. Updating an existing installation to encrypted log groups was not tested. If a deployment shows no new log events after the change, check the key policy and this statement first.
- Reserved concurrency is taken from the account's pool of Lambda concurrency, and Lambda keeps at least 100 unreserved. The kit reserves 1 (exporter), 1 (dispatcher), 5 (alert) and 1 (digest), 8 in all, so an account limit of 108 or more is needed (the default limit of 1000 is enough). A new account can have a lower limit; check it with `aws lambda get-account-settings`.

## Running the functions in a VPC (optional)

By default the functions run outside a VPC: they only call AWS service endpoints. The `export`, `send` and `events` stacks have two optional parameters, `SubnetIds` and `SecurityGroupIds`, which `deploy.sh` sets with `--subnet-ids A,B` and `--security-group-ids A,B` (both together; the script refuses one without the other). With both set, every function of those stacks is attached to those subnets and the managed policy `AWSLambdaVPCAccessExecutionRole` is added to its role. Without them there is no VPC configuration, and the policy is not attached. A template rule refuses one parameter without the other. To go back to no VPC after a deploy with them, update the stack with both parameters set to an empty value (`aws cloudformation deploy` by hand; `deploy.sh` cannot pass an empty value): without a VPC the template sends two empty lists, so the update detaches the functions (not tested). In T8 (one default deployment) the functions reported an empty `VpcId` and the empty lists were accepted; a deployment with `SubnetIds` and `SecurityGroupIds` was not tested.

Inside a VPC a function reaches AWS only through a NAT gateway or interface and gateway endpoints. What each stack calls (from the code):

| Stack | Calls | Endpoint types |
|---|---|---|
| `export` | Mail Manager (`mailmanager`), DynamoDB, S3, SNS, CloudWatch Logs | interface for `mailmanager` (where offered), `sns`, `logs`; gateway for `dynamodb`, `s3` |
| `send` | SQS, DynamoDB, S3, SES API v2 (`sesv2`), CloudWatch Logs | interface for `sqs`, the SES API endpoint, `logs`; gateway for `dynamodb`, `s3` |
| `events` | SNS, SES API v2 (digest), CloudWatch Logs | interface for `sns`, the SES API endpoint, `logs` |

KMS is not in the list: the kit's code makes no KMS call; DynamoDB, SQS, S3 and CloudWatch Logs use the keys on its behalf. The SES documentation page "Setting up VPC endpoints with Amazon SES" covers the SES endpoints; check the AWS PrivateLink service list for the Region before you rely on an interface endpoint for `mailmanager`, and use NAT where there is none. The security groups need outbound HTTPS (port 443) to the endpoints. If an endpoint is missing, the function times out on that call. A function in a VPC also needs its Lambda ENIs: the subnets need free addresses. A deployment in a VPC was not tested: that part of the template is covered by template tests, cfn-lint and the scanners only.

## S3 server access logging (optional)

The `archive`, `replica` and `send` stacks have an optional parameter `AccessLogBucketName` (`deploy.sh --access-log-bucket NAME`, and `--replica-access-log-bucket NAME` for the replica bucket). Empty by default: then no access logging is configured. When set, the export bucket, the replica bucket and the payload bucket deliver server access logs to that bucket under the prefix `<stack name>/<export-bucket|replica-bucket|payload-bucket>/`. The kit does not create the log bucket. It must:

- already exist, in the same Region and account as the bucket it logs (so the replica log bucket is in the replica Region; this is why there are two options);
- allow `logging.s3.amazonaws.com` to `s3:PutObject` with a bucket policy (the S3 documentation page "Enabling Amazon S3 server access logging" has an example policy with `aws:SourceArn` and `aws:SourceAccount` conditions);
- use SSE-S3 default encryption (not SSE-KMS), have no Object Lock default retention, not have Requester Pays on, and not log to itself.

Without this, a deploy that sets the parameter fails when S3 checks the destination (from the documentation; the failing case was not run). In T8 (one deployment) S3 accepted the setting on the export, payload and replica buckets with log buckets made by hand as above (SSE-S3, public access blocked, a bucket policy for `logging.s3.amazonaws.com` `PutObject` with `aws:SourceAccount`), with the prefixes `<stack name>/export-bucket/`, `<stack name>/payload-bucket/` and `<stack name>/replica-bucket/`. About 45 minutes after the first requests no log object had been delivered to the SG log bucket; S3 delivery is best effort and can take hours, so delivery is not proven.

## Update an installation that was deployed with an earlier version

Deploy the `archive` stack first when you update an older installation (`scripts/deploy.sh` does, in order, unless you use `--only`): the archive key policy gets the CloudWatch Logs statement from that stack, and the `export`, `send` and `events` stacks encrypt their log groups with that key, so those stacks fail or lose their logs if they are updated before the key policy has the statement. This update path was not tested on an older installation. In T8 only a fresh deployment and an `--only archive --suppression-scope TENANT` update (and back to `ACCOUNT`) were run, and both worked; an SSE-SQS to SSE-KMS update on an existing stack, the DynamoDB switch to the customer managed key and the inline to managed policy swap were not tested.

## Redeploy after destroy without `--include-data`

`destroy.sh` without `--include-data` keeps the export, replica and payload buckets, the archives, the KMS keys and the state table (see the README). A new deployment with the same `--prefix` then meets resources that exist already:

- Bucket names are fixed (`<prefix>-export-<account>-<region>`, `<prefix>-payloads-...`, `<prefix>-replica-...`), so creating the stack fails while the retained bucket exists. The archives are named `<prefix>-sg` and `<prefix>-hk`, so the same applies to them (inferred; the clash was not reproduced).
- The export cursor lives in the state table, which has a generated name; a new `export` stack creates a new, empty table. The old cursor is lost with the old table.

Options, in order of preference: deploy with a new `--prefix` (the old data stays where it is, and you keep reading it from the old buckets); or run `scripts/destroy.sh ... --include-data` first, after copying what you need (this deletes the mail in the archives); or remove only the clashing retained resources by hand.

After a fresh `export` stack the first run starts at the local midnight `LookbackDays` before now (default 1). If more days were missed, do one of:

- Put the cursor item before the first run. The cursor is the end of the last exported day: a UTC ISO time on a local midnight. For example, for `Asia/Singapore` and a first day to export of 2026-12-01 (local midnight is 2026-11-30T16:00:00 UTC):

```bash
aws dynamodb put-item --region <region> --table-name "$TABLE" --item \
  '{"pk":{"S":"<archive id>"},"sk":{"S":"CURSOR"},"value":{"S":"2026-11-30T16:00:00+00:00"}}'
```

- Or set the `LookbackDays` parameter (1 to 30) on the `export` stack before the first run (`deploy.sh --lookback-days N` sets it).

A cursor that is not on a local midnight is rejected by the exporter. Check the result in the exporter log after the next hourly run.

## Exporter schedule and shared deadline

The exporter runs hourly (`ScheduleExpression`, default `rate(1 hour)`) with a 900-second timeout. All archives in one run share one deadline. If the first archive takes the time, the second waits for the next hourly run; the hourly schedule catches up. A day is exported after it ended plus `SettleHours` (default 2), so the newest day appears in S3 a few hours after local midnight.

## Verify exit codes

`python3 -m ses_kit.export.verify` prints a JSON document and exits with:

- 0: `ok` (the counts are equal) or `extra` (S3 has more `.eml` objects than the archive: repeat exports, truncated parent exports, or a message exactly on a day boundary exported by two days).
- 1: `missing` (fewer objects than messages). Re-export the day (see above).
- 2: `unknown_capped`. The archive search returns at most 1000 rows, so the day is split in halves down to one minute. A one-minute slice that still returns 1000 rows is "capped": the archive count is a lower bound, so the check cannot say whether S3 is complete. It is reported as unknown even when S3 holds fewer objects than the lower bound. Count that minute another way (for example by the export itself), or accept it knowingly.

Exit code 2 is also what the argument parser uses for a bad command line, and an uncaught error exits with 1; the JSON `status` field is the reliable signal. Use the same `--tz` as the stack; a mismatch checks a different day.

## Offline checks and versions

From the repository root, with the development tools installed (`.venv/bin/pip install -r requirements-dev.txt`):

```bash
.venv/bin/python -m pytest -q
.venv/bin/cfn-lint -i W1030 W3045 -- template/*.yaml
shellcheck -x scripts/*.sh
.venv/bin/bandit -q -r src scripts
.venv/bin/semgrep --config auto --quiet .
```

`cfn-lint` takes `-i W1030 W3045` followed by `--` because `-i` accepts several values and would otherwise swallow the template names. `semgrep --config auto` needs network access. The checks ran clean with these versions: Python 3.13, pytest 9.2.0, boto3 1.44.19, cfn-lint 1.61.0, Bandit 1.9.4, Semgrep 1.188.0, ShellCheck 0.11.0 (`requirements-dev.txt` does not pin versions). The unit test run was 401 tests passed. `bandit` on the test code reports assertion usage (B101) and a few other low-risk items; see docs/threat-model.txt.

## Integration tests

The scripts in `tests/integration/` run against a real account and need the stacks deployed first (`scripts/deploy.sh`, with the same `--prefix` as the configuration). They are not part of the unit tests.

1. Copy the configuration and fill it in. Unknown keys are rejected.

```bash
cp tests/integration/config.env.example tests/integration/config.env   # git-ignored
# PROFILE, PREFIX, REGION, REPLICA_REGION, SENDER
```

2. Run a script with `PYTHONPATH=src:tests/integration`; each takes `--dry-run`, which prints the plan and exits:

```bash
export PYTHONPATH=src:tests/integration
.venv/bin/python tests/integration/t2_endtoend.py --dry-run     # enqueue, archive, export, replica (about 20 messages)
.venv/bin/python tests/integration/t3_export_limits.py --dry-run # MaxResults limits, truncation, boundaries (about 1220 messages)
.venv/bin/python tests/integration/t456_pacing.py t4 --dry-run   # also t5, t6 (thousands of messages)
.venv/bin/python tests/integration/t7_suppression.py --dry-run   # suppression, bounce, complaint alerts
```

   `t3c_planner_rerun.py` re-runs the export planner against the 1200-message window recorded by the T3 script. T1 (deploy and destroy) is `scripts/deploy.sh` and `scripts/destroy.sh` by hand. T5 needs the send stack redeployed with `--only send --rate-cap 10` first and restored with `--rate-cap 0` afterwards. Results are written to a git-ignored output directory.

All of them send only to the SES mailbox simulator (`success@`, `bounce@`, `complaint@`, `suppressionlist@simulator.amazonses.com`); a guard refuses any other recipient, raw content, reply-to and feedback addresses. The one documented exception is `t7_suppression.py --suppress-first`: because the simulator cannot produce a suppression-list event, it puts one `example.com` test address on the account suppression list (reason `BOUNCE`), sends one message to it, and removes the entry at the end. The script also creates, and removes at the end, a capture queue, an alert queue and an EventBridge rule, all tagged `sample=ses-kit`. Do not run it in an account where an entry on the suppression list matters. Use `--tenant <Brand>` to send on behalf of a tenant.
