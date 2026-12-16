# SES Compliant Archiving and Resilient Sending

This sample is for an organisation that has to keep, and be able to audit, the email it sends, and that is moving several systems onto Amazon SES. It deploys four independent CloudFormation stacks. `archive` stores every outgoing message in Amazon SES Mail Manager archives (one per data class) and prepares an encrypted export bucket with an optional copy in a second Region. `export` writes each finished local day of each archive to that bucket on a schedule and gives you a command that compares what the archive holds with what reached S3. `send` puts one shared, rate-limited sending path in front of SES, with a transactional lane and a bulk lane, so that several systems do not hit the account sending limit on each other. `events` raises an alert when SES reports that a message was not delivered because the address is on a suppression list. The code is Python 3.13 on AWS Lambda; every decision rule (time windows, token bucket, error classification, export slicing) is plain Python that the unit tests run without AWS.

This sample is not intended for production use as is. Review, test and adapt it to your own requirements before relying on it. It is a non-production sample: read [What is and is not covered](#what-is-and-is-not-covered) and [docs/threat-model.txt](docs/threat-model.txt) first.

## Business scenarios

The scenarios are generic. Each one names the problem and the module that answers it.

| Scenario | Problem | Module |
|---|---|---|
| Periodic statements | A month-end run produces a very large batch in a short time. If it is sent as fast as it is produced, SES answers `Maximum sending rate exceeded` for part of it (about one third was rejected when a test sent at twice the account limit), and the same batch delays other mail. | `send`: the batch is queued in the bulk lane and released at a rate below the account limit, so every message is accepted and none is lost. |
| Transaction confirmations | A confirmation or a one-time code must go out within seconds, even while a statement run is draining. | `send`: the transactional lane is always served first. Measured with a backlog draining, transactional mail waited about one to two seconds (see Test results). |
| Cross-border operations with data-location rules | Mail for customers of different locations has to be kept and exported under different rules, and a copy has to exist in a second Region. | `archive` and `export`: one Mail Manager archive and one configuration set per data class (named `sg` and `hk` in the templates), separate export prefixes, and replication of the export bucket into a replica Region. Section "What is and is not covered" says what the replica is and is not. |
| Several systems migrating in turn | Each system that moves onto SES shares one account sending limit with the others. A new system must not push an earlier one into throttling, and one brand's complaints should not necessarily block the others. | `send`: one shared egress that every system calls through `enqueue()`. `archive`: one SES tenant per brand, with a switch (`SuppressionScope`) between one account-wide suppression list and one list per brand. |
| Internal audit and regulator requests | Someone asks for every message of a given day, and for evidence that the copy is complete. | `export` and `archive`: one export per local day to S3, a `verify` command that counts the archive and the export for that day, a `backfill` command that repeats a day without overwriting the original, and `events` for alerts on undelivered mail. |

## Architecture

```mermaid
flowchart LR
  subgraph SEND["send stack"]
    SYS["Business systems call enqueue()"] --> TQ["Transactional queue + DLQ"]
    SYS --> BQ["Bulk queue + DLQ"]
    TQ --> DSP["Dispatcher Lambda, every minute, token bucket"]
    BQ --> DSP
  end
  DSP -->|SendEmail| SES["Amazon SES: configuration sets and tenants"]
  subgraph ARCHIVE["archive stack"]
    SES -->|ArchivingOptions| ARC["Mail Manager archives: sg and hk"]
    BUCKET["Export bucket, SSE-KMS"]
  end
  subgraph EXPORT["export stack"]
    EXP["Exporter Lambda, hourly, local-day windows"] --> STATE["DynamoDB cursor and slice state"]
  end
  ARC -->|StartArchiveExport| EXP
  EXP --> BUCKET
  BUCKET -->|replication| REP["replica stack: bucket and key in the second Region"]
  subgraph EVENTS["events stack"]
    EB["EventBridge rules"] --> ALERT["Alert Lambda"]
    DIGEST["Daily digest Lambda"]
    ALERT --> SNS["SNS topic"]
    DIGEST --> SNS
  end
  SES -->|bounce, complaint, reject events| EB
```

Four modules deploy as five stacks (the `archive` module needs the small `replica` stack in the second Region when you want replication). All stack names start with your `--prefix`.

| Stack | What it creates |
|---|---|
| `replica` (second Region) | A KMS key with rotation and an alias, a versioned bucket encrypted with that key (optional S3 Object Lock), a bucket policy that denies plain HTTP. 4 resources in the test deployment. |
| `archive` | A KMS key and alias for the archives and the export bucket; the export bucket (versioned, SSE-KMS, public access blocked, optional Object Lock, optional replication to the replica bucket) with its policy; the replication role; two Mail Manager archives (`<prefix>-sg`, `<prefix>-hk`) with the retention you choose; two SES configuration sets, each bound to one archive; one SES tenant per brand with the suppression scope you choose. 11 resources with two brands in the test deployment. |
| `export` | A DynamoDB state table (on demand, point-in-time recovery, encrypted with the archive KMS key); the exporter Lambda (hourly schedule, one reserved execution) with its role and log group; an SNS alert topic with an optional email subscription; a function dead-letter queue (`<prefix>-export-function-dlq`) with its alarm `<prefix>-export-function-dlq`; log group encrypted with the archive key; alarms `<prefix>-exporter-errors`, `<prefix>-export-behind-sg` and `<prefix>-export-behind-hk`. 10 resources in the test deployment. |
| `send` | A transactional queue and a bulk queue, each with a dead-letter queue; a DynamoDB duplicate-guard table (TTL); a payload bucket for messages that are too large for a queue; the dispatcher Lambda (one run per minute, one reserved execution), its role and log group; an SNS alert topic; a function dead-letter queue (`<prefix>-send-function-dlq`); eight alarms (`<prefix>-dispatcher-errors`, `-dispatcher-paused`, `-dispatcher-delete-failures`, `-transactional-waiting`, `-bulk-waiting`, `-transactional-dlq`, `-bulk-dlq`, `-function-dlq`). 19 resources in the test deployment. |
| `events` | EventBridge event destinations on both configuration sets (bounce, complaint, reject); two EventBridge rules; the alert Lambda and the daily digest Lambda with roles and log groups; an SNS alert topic; a function dead-letter queue (`<prefix>-events-function-dlq`) with its alarm `<prefix>-events-function-dlq`; the alarm `<prefix>-event-alert-errors`. 16 resources in the test deployment. |

The resource counts are those of the first test deployment. Since then each role's policy became a separate managed policy resource, and the function dead-letter queue, its alarm and the invoke configuration were added, so a new deployment has more resources.

The deployment script also creates one small bucket, `<prefix>-artifacts-<account>-<region>`, for the Lambda code package. It is not part of any stack.

Design decisions and their reasons are in [docs/architecture.md](docs/architecture.md). Day-two procedures are in [docs/operations.md](docs/operations.md).

## What is and is not covered

- The replica is a copy. S3 replication copies each exported object into the replica bucket after it is written. It is not an original write in the second Region, and the replication rule covers the whole export bucket (both data classes). The archive and the original export stay in the Region of your SES account.
- The kit does not prove that exported bytes are unchanged. It compares counts (archive message count against `.eml` object count per day). It does not compare content or checksums, and the export bucket does not stop an administrator from changing objects unless you turn Object Lock on.
- S3 Object Lock is optional and off by default (`--object-lock NONE`). `GOVERNANCE` can be bypassed by principals with the right permission. `COMPLIANCE` cannot be shortened or removed by anyone, including the account root user, until the retention ends, and a bucket under it cannot be emptied or deleted before then.
- Mail Manager archives and their retention are set once through the template. The archive and its key are retained when the stack is deleted (see Clean up).
- The 24-hour sending quota path (the dispatcher pausing when the quota is used up and resuming) is unit-tested only. It was not exercised against SES.
- The tenant-level suppression scope (`SuppressionScope=TENANT`) is documented by AWS. In T8 (one deployment, `ap-southeast-1`, one run each) the archive stack was updated to `TENANT` and back, and a send on behalf of tenant `BrandA` to an address that was on the account suppression list produced no `OnAccountSuppressionList` event in a 10-minute window, while the same test under `ACCOUNT` scope produced one. The scope was seen by behaviour only (`get-tenant` did not return the suppression attributes with the CLI version used). No tenant suppression event was captured, so a tenant list and the alert for its events were not exercised.
- The alarms were deployed. In T8 (one run) two of them (`events-function-dlq` and `event-alert-errors`) went to `ALARM` and their notifications were delivered through the SNS topic to a subscribed SQS queue. Delivery by email was not tested.
- The SES mailbox simulator cannot produce a suppression-list event: its `suppressionlist@` address returns an ordinary bounce. A real `OnAccountSuppressionList` event needs a real address on the suppression list. The test of the alert path used one (see Test results).
- Large messages (above 200,000 bytes after encoding) go through the payload bucket. That path is covered by unit tests with fakes. In T8 (one run) a bulk message of 300,000 bytes went through the payload bucket and was sent, as one of 306 messages that were all sent. Expiry of payload objects by the lifecycle rules was not observed.
- Single dispatcher: throughput is bounded by one Lambda function (about 33 to 38 messages per second at the default memory in the test). A higher volume needs more than one dispatcher, which this sample does not build.
- Anything in [docs/architecture.md](docs/architecture.md) under "Known limitations" applies.

## Prerequisites

- An AWS account with Amazon SES out of the sandbox in the Region where you send, and a verified sending identity (domain or address). A tenant needs at least one identity before it can send. For the replica, the second Region must be enabled for your account (some Regions, such as `ap-east-1`, are opt-in).
- AWS CLI v2 with credentials for an administrator-level role (a narrower role needs `kms:CreateGrant` and use of the archive key for the DynamoDB tables, see docs/operations.md). Use a profile through `AWS_PROFILE`; the scripts take no credentials.
- `bash`, `zip`, `shasum` and `python3` on the machine that runs `scripts/deploy.sh`. Python 3.11 or later with `boto3` (`pip install boto3`) for the `verify` and `backfill` commands and for `enqueue()`.
- Unreserved Lambda concurrency of at least 108 in the Region (an account limit of 108 or more): the kit reserves 8 executions (exporter 1, dispatcher 1, alert 5, digest 1), and Lambda requires 100 to stay unreserved. If your account is lower, remove `ReservedConcurrentExecutions` from the four functions in `template/export.yaml`, `template/send.yaml` and `template/events.yaml` and read the notes about single-instance state in docs/architecture.md first.
- Optional for development: `cfn-lint`, `shellcheck`, `pytest`, `bandit` and `semgrep` (`pip install -r requirements-dev.txt`).

## Deploy

`scripts/deploy.sh` deploys the stacks in order (replica, archive, export, send, events), reading each stack's outputs for the next. It packages `src/ses_kit` as a zip, uploads it to `<prefix>-artifacts-<account>-<region>` (created on first use) and runs `aws cloudformation deploy`.

```bash
export AWS_PROFILE=<your-profile>
bash scripts/deploy.sh --region ap-southeast-1 --replica-region ap-east-1 \
  --prefix sesarchive --brands BrandA,BrandB --identity example.com \
  --retention SEVEN_YEARS --timezone Asia/Singapore \
  --alert-email alerts@example.com
```

Add `--dry-run` first to print every command without changing AWS. Pass `-h` for the full list. The options:

| Option | What it does |
|---|---|
| `--region` (required) | Region of your SES account. Archives, buckets, queues and Lambdas are created here. |
| `--replica-region` | Also deploy the `replica` stack there and replicate the export bucket into it. Must differ from `--region`. |
| `--prefix` | Lowercase name prefix for every resource and stack (default `sampletest`; 3 to 21 characters). It is part of fixed bucket and archive names, so it cannot be reused after a destroy that kept data (see docs/operations.md). |
| `--brands A,B` | One SES tenant per alphanumeric key. |
| `--identity NAME` | Verified identity associated with every tenant. |
| `--suppression-scope ACCOUNT\|TENANT` | One suppression list for the account (default) or one per brand. |
| `--retention PERIOD` | How long Mail Manager keeps each archive's messages (`THREE_MONTHS` default, up to `TEN_YEARS` or `PERMANENT`). |
| `--object-lock NONE\|GOVERNANCE\|COMPLIANCE`, `--object-lock-days N` | S3 Object Lock default retention on the export and replica buckets (default `NONE`, 365 days when on). |
| `--timezone ZONE` | IANA zone that defines an export "day" (default `Asia/Shanghai`). |
| `--max-results N` | `MaxResults` for each export call, 1 to 250000 (default 250000). |
| `--lookback-days N` | `LookbackDays`: on the first export run, how many days back the cursor starts, 1 to 30 (default 1). |
| `--settle-hours X` | `SettleHours`: hours to wait after a local day ends before it is exported, 0 to 24, fractions allowed (default 2). |
| `--utilization X` | Share of the account `MaxSendRate` the dispatcher may use, above 0 and at most 1 (default 0.8). |
| `--rate-cap N` | Hard cap in messages per second; 0 means none. |
| `--send-workers N` | `SendWorkers`: SES calls the dispatcher may have in flight at once, 1 to 32 (default 10). |
| `--dispatcher-memory MB` | `DispatcherMemoryMb`: Lambda memory of the dispatcher, 512 to 10240 (default 1769, one vCPU). |
| `--alert-email ADDRESS` | Subscribes this address to the alert topics of the export, send and events stacks. The recipient must confirm each subscription. |
| `--alert-topic-key ARN` | Customer managed KMS key ARN for the alert topics (see docs/threat-model.txt). |
| `--access-log-bucket NAME`, `--replica-access-log-bucket NAME` | Optional S3 server access logging of the export and payload buckets (first option, bucket in `--region`) and of the replica bucket (second option, bucket in `--replica-region`) into a bucket that already exists (see docs/operations.md). Default: no access logging. |
| `--subnet-ids A,B`, `--security-group-ids A,B` | Optional. Run the Lambda functions of the `export`, `send` and `events` stacks in a VPC (both options together; default: no VPC). The endpoints a VPC needs are listed in docs/operations.md. |
| `--only STACK` | Deploy just `replica`, `archive`, `export`, `send` or `events`. |

A parameter you do not pass keeps the value the stack already has; the template default applies only when the stack is first created. A partial redeploy such as `bash scripts/deploy.sh --region ap-southeast-1 --prefix sesarchive --only send --rate-cap 10` therefore does not reset brands, retention or the identity. This was checked once: switching `--suppression-scope` with `--only archive` and back left the brands, retention and identity unchanged. If you use `--replica-region`, pass it on later `archive` deploys too, because the script reads the replica outputs from that Region. The full deployment took 10 minutes 10 seconds in one test run (see Test results).

Do not choose `COMPLIANCE` Object Lock for an experiment.

## Use

Business systems call `enqueue()` with ordinary SES v2 `SendEmail` parameters. The queue URLs and the payload bucket are outputs of the `send` stack (`TransactionalQueueUrl`, `BulkQueueUrl`, `PayloadBucketName`). Add `src` to `PYTHONPATH`, or copy `src/ses_kit` into your application.

```python
from ses_kit.send.client import SendQueueClient
queue = SendQueueClient(transactional_url, bulk_url, payload_bucket)
params = {"FromEmailAddress": "noreply@example.com", "Destination": {"ToAddresses": ["customer@example.com"]}, "Content": {"Simple": {"Subject": {"Data": "Your statement"}, "Body": {"Text": {"Data": "Hello"}}}}}
queue.enqueue(params, priority="transactional", dedupe_id="statement-2026-11-000123")
```

- `priority` is `transactional` or `bulk` (the default).
- A message that names no `ConfigurationSetName` is sent through the SG configuration set. To archive a message as the HK data class, set `ConfigurationSetName` to the `ConfigSetHkName` output of the `archive` stack. To send on behalf of a brand, set `TenantName` (the tenant name is `<prefix>-<Brand>`).
- `dedupe_id` is optional. Give a stable id for each business message: a retry of the same enqueue then cannot send twice. The duplicate guard is best effort (see docs/architecture.md).
- `enqueue()` returns the dedupe id. Each recipient (To, Cc, Bcc) counts as one against the rate; at most 50 per message.

## Verify

`verify` compares, for one local day, the number of messages in a Mail Manager archive with the number of `.eml` objects under that day's export prefix.

```bash
PYTHONPATH=src python3 -m ses_kit.export.verify --archive-id <ArchiveSgId output> \
  --bucket <ExportBucketName output> --prefix sg-customers --date 20261205 \
  --tz Asia/Singapore --region ap-southeast-1
```

Use the same `--tz` as the `TimeZone` of the export stack (the default of both is `Asia/Shanghai`). The prefixes are `sg-customers` and `hk-customers`. `--fixed` checks the `.fixed` prefix written by `backfill`. The command prints JSON (`archive`, `s3`, `missing`, `extra`, `capped_slices`, `status`) and exits with:

| Exit code | `status` | Meaning |
|---|---|---|
| 0 | `ok` or `extra` | Counts equal, or S3 holds more `.eml` objects than the archive (repeat or overlapping exports; not a failure). |
| 1 | `missing` | Fewer `.eml` objects in S3 than messages in the archive. |
| 2 | `unknown_capped` | The archive search is capped at 1000 rows per call. The day is split in halves down to one minute; if a one-minute slice still returns 1000 rows the count is a lower bound and the result is unknown, never a pass. |

## Re-export a day

`backfill` exports one local day again into the `.fixed` prefix of that day. It never deletes or overwrites the original data.

```bash
PYTHONPATH=src python3 -m ses_kit.export.backfill --archive-id <ArchiveSgId output> \
  --bucket <ExportBucketName output> --prefix sg-customers --table <StateTableName output> \
  --date 20261205 --tz Asia/Singapore --region ap-southeast-1 --dry-run
```

Replace `--dry-run` with `--yes` to run. Caveats:

- Repeating an export never replaces the earlier export. Each export writes a new `<export id>` folder, so objects of an earlier export and of the repeat sit next to each other (measured: the object count roughly doubled on a repeat). Whoever reads the export must de-duplicate by message id.
- The `.fixed` prefix is a separate prefix. Compare it with `verify --fixed`, then promote it by hand (see docs/operations.md).
- Progress is stored in the state table under `fixed:<run id>:<archive id>`. A day already marked done for a `--run-id` is not exported again; use a new `--run-id` to repeat it.
- `--table` is the `StateTableName` output of the `export` stack. `--tz` must match the stack. `--max-results` defaults to 250000 and is checked against the service limit.

## Clean up

```bash
bash scripts/destroy.sh --region ap-southeast-1 --replica-region ap-east-1 --prefix sesarchive --dry-run
bash scripts/destroy.sh --region ap-southeast-1 --replica-region ap-east-1 --prefix sesarchive --yes
```

`destroy.sh` deletes the five stacks (only stacks tagged `sample=ses-kit`) and keeps what holds compliance data or cannot be changed in place: the export bucket, the replica bucket, the payload bucket, the two KMS keys, the two Mail Manager archives and the export state table. They are retained because deleting a stack must not destroy archived mail, the keys that read it, or the export cursor; the archive's key cannot be changed in place either. `--include-data` also deletes those resources (only the ones tagged `sample=ses-kit`), plus the artifacts bucket, and schedules the KMS keys for deletion in 7 days. Copy what you need first. Buckets under `COMPLIANCE` Object Lock cannot be emptied until their retention ends; the script reports them and continues. `--include-data` was run once at the end of the test series; it emptied the buckets (15074 object versions in each of the export and replica buckets), deleted the state table and scheduled both keys for deletion.

## Test results

All real-account numbers come from one AWS account in `ap-southeast-1` (SES, archives, exports, queues) with the replica in `ap-east-1`, on 2026-12-05 and 2026-12-06 (UTC). The account allows 50 messages per second (`MaxSendRate`) and 100000 per day (`Max24HourSend`). T8 ran on 2026-12-07 (UTC) in the same account and Regions, on a fresh deployment of the templates as fixed after the static analysis. Every message went to the SES mailbox simulator, except the suppression tests (see docs/operations.md). "One run" means one measurement; "3 rounds" means three rounds (for the pacing test T4, with a pause of 120 seconds between them). Timings are from a laptop and the clocks of AWS services, so one-second values carry plus or minus one second. These results describe this account and these settings; they are not a statement about other accounts.

| Test | Result | Conditions |
|---|---|---|
| Deploy (T1), one run | All five stacks created first time, no failed events. Stack times: replica 43 s, archive 69 s, export 126 s, send 166 s, events 111 s; `deploy.sh` wall clock 10 min 10 s (609 s). Resources: replica 4, archive 11 (including 2 tenants made with `Fn::ForEach`), export 10, send 19, events 16. | Two brands, `--max-results 1000`. |
| Partial redeploy, one run | `--only archive --suppression-scope TENANT` and back kept `Brands`, `RetentionPeriod` and `SendingIdentityName`. | |
| End to end (T2), one run | 10 transactional (SG configuration set) and 10 bulk (HK) messages: queues empty after 5.7 s, no DLQ message. Messages visible in the archive: HK after 3.0 s, SG after 74.9 s (the SG archive was polled first, so its figure includes waiting for the second poll and is an upper bound). Exports: 6.6 s each, `COMPLETED`. Each archive export held 21 objects: 10 `.eml`, 10 `-meta.json`, 1 zero-byte export marker. Replica: 42 objects after 21.2 s, `ReplicationStatus` `COMPLETED`. | One run, 20 messages, tenant set on half of them. |
| Exporter IAM (T2), one run | The exporter Lambda, invoked once by hand, exported with the IAM and KMS statements of the template. An empty day exported `COMPLETED`, wrote only the marker, and the cursor moved. | |
| `MaxResults` limits (T3a), one run | Values 1 to 250000 accepted; 250001 and above rejected with "MaxResults must be larger than 0 and not larger than 250000". | Probes: 1, 5, 20, 21, 999, 1000, 1001, 10000, 25000, 50000, 250000, 250001, 1000000, 2147483647. |
| Silent truncation (T3b), one run | When more messages match than `MaxResults`, the export still ends `COMPLETED` with no error and holds `MaxResults` + 1 messages (1 gave 2, 5 gave 6, 1000 with 1200 matching gave 1001). 250000 returned all. The exporter therefore counts the `.eml` objects it finds and splits the range when the count reaches `MaxResults`, because the service does not report the truncation as a failure. | 1200 simulator messages in one window. |
| Planner against the service (T3c), one run | The earlier planner (without the count) ended `DONE` with 1001 of 1200 messages, a silent loss; it was fixed. The planner with the count check made 1 split and exported all 1200 distinct messages (2201 objects including the truncated parent and the halves). | Same 1200-message window, `MaxResults` 1000. |
| Range end (T3d), one run | The range end is inclusive: splitting the 1200-message window at a message time gave 701 on the left and 500 on the right, 1 shared, union 1200. A message exactly on a day boundary is exported twice (both days). | |
| Repeat export (T3e), one run | A repeat export to the same prefix adds a new `<export id>` folder; keys 1403 became 2805. It is not idempotent. | |
| Archive count (T3), one run | `count_archive` over the 1200-message window returned 1200 with no capped slice. The search call returns at most 1000 rows. | |
| Direct send above the limit (T4), 3 rounds | A direct sender at about 100 per second for 30 s (3000 messages, SDK retries off): accepted 2018, 2014, 2004; "Maximum sending rate exceeded." 982, 986, 996 (about one third rejected). | Account limit 50/s. |
| Through the dispatcher (T4), 3 rounds | 3000 queued (filled by 32 threads in about 10.5 s): all 3000 sent in each round, 0 throttled, DLQs 0. First enqueue to last send 83.7, 78.7 and 79.4 s; 38 messages per second inside the 79 s send window. | Utilization 0.8 (ceiling 40/s), 1769 MB, 10 workers. |
| Short burst (T4), one run | 500 messages in 1.9 s directly: 0 throttled. SES tolerates short bursts above the rate. | |
| Dispatcher memory (T4), one run each for 256 and 1024 MB | 256 MB: about 13 messages/s (workers waited about 50 of 55 s per run); 1024 MB: about 27/s; 1769 MB: about 33 to 38/s. CPU bound. The default is 1769 MB (one full vCPU). | Pre-filled queue of 3000 messages, 10 workers. |
| Priority under backlog (T5), one run | Transactional latency from enqueue to sent (one-second resolution, plus or minus 1 s): baseline of 20 messages p50 1.8 s, p95 1.8 s. With a 600-message bulk backlog draining at a 10 per second cap: p50 0.8 s, p95 1.8 s, max 1.8 s. The backlog drained in 71 s (about 8.4/s); 108 bulk messages had been sent when the 20th transactional went out. | Send stack redeployed with `--rate-cap 10`, restored afterwards. |
| Competing sender (T6), one run | A second sender at about 45/s for 60 s on 16 threads: 2622 accepted, 78 throttled. The dispatcher with 1500 queued: all 1500 sent, 20 throttle events handled (the rate was halved; `CurrentRate` was 11.2 at the end of that run), DLQ 0. The rate was back at 40 in the next run (the controller is rebuilt every run by design). | A first attempt with a competitor that was too slow was discarded. |
| Suppression alert (T7), one run | The simulator address `suppressionlist@` gave an ordinary bounce (subtype `General`), not a suppression event. With a real `example.com` test address placed on the account suppression list (removed afterwards): event `Email Bounced`, `bounceSubType` `OnAccountSuppressionList`, with the SES diagnostic text; the alert Lambda published after 7.5 s; recipients masked. A complaint (subtype null) and an ordinary bounce raised no alert. | |
| Tenant suppression scope (T7) | Not run in T7. See the T8 rows below. | |
| Fresh deploy (T8), one run | All five stacks created on the first attempt, no retry; `deploy.sh` wall clock 12 min 46 s. The permission check of the function dead-letter queue (IAM propagation) did not fail. The templates' empty `VpcConfig` lists, `Rules`, `DependsOn`, `Fn::Join` inside `Conditions`, `ManagedPolicyArns`, `EventInvokeConfig` and the log group `KmsKeyId` were all accepted. | Default settings plus `--brands BrandA,BrandB`, a verified domain as identity and `--max-results 1000`; one access log bucket per Region made by hand. One deployment. |
| Log groups and metrics (T8), one run | All four `/aws/lambda/<prefix>-*` log groups have a `kmsKeyId`. After the run the dispatcher log group held events and these custom metrics existed: in `SesKit/Send` CurrentRate, DeadLettered, Deduped, DeleteFailures, MarkFailures, Paused, PulledMessages, Pulls, ReceiveSeconds, Requeued, Sent, Throttled, TokenWaitSeconds, WaitSeconds; in `SesKit/Export` DaysBehind for `sg` and `hk`. So log writes into the encrypted groups worked with the `kms:ViaService` statements. | One deployment. |
| Function dead-letter queue and alarms (T8), one run | All four functions report a `DeadLetterConfig` to the function dead-letter queue of their stack (`alias/aws/sqs`, `SqsManagedSseEnabled` false); `EventInvokeConfig` has `MaximumRetryAttempts` 0 (exporter, dispatcher) and 2 (alert, digest) and `MaximumEventAgeInSeconds` 3600. One asynchronous invoke of the alert function with a payload that raises landed, after the retries, in the events function dead-letter queue with the error message attribute. The alarms `events-function-dlq` and `event-alert-errors` went to `ALARM` and the notifications reached a subscribed SQS queue through the SNS topic. 14 alarms exist (export 4, send 8, events 2) and were `OK` when idle. | One invoke, the alert function only. Email delivery of a notification was not tested. |
| Encryption at rest (T8), one run | The queues report `alias/aws/sqs`; both DynamoDB tables (export state, send duplicate guard) report `SSEType` KMS with the archive key and point-in-time recovery `ENABLED`. | One deployment. |
| Send path with the payload bucket (T8), one run | 306 messages enqueued in 35 s (300 bulk, 5 transactional, 1 bulk of 300,000 bytes that went through the payload bucket). All 306 were sent (`Sent` 133 + 173 over two dispatcher runs); DLQs 0, `DeleteFailures` 0, `MarkFailures` 0, `Throttled` 0. The payload bucket is versioned (1 version after the run) and has the two lifecycle rules (`expire-payloads`, `remove-lone-delete-markers`). | One run. Expiry of payload objects was not observed. |
| Exporter by hand (T8), one run | Invoked once: `sg` and `hk` each completed 1 window, `days_behind` 0. | A full send, archive, export and verify cycle was not repeated. |
| Tenant suppression scope (T8), one run each | Update of the archive stack to `--suppression-scope TENANT` took 49 s and went through, with `Brands`, identity and retention parameters unchanged. Under `TENANT`, a send on behalf of tenant `BrandA` to an address on the account suppression list produced no `OnAccountSuppressionList` event in a 10-minute window; under `ACCOUNT`, the same test produced the event. `--only archive --suppression-scope TENANT` and back to `ACCOUNT` worked. | One run each. Seen by behaviour only: `get-tenant` did not return the suppression attributes with this CLI version. A send to an `example.com` address under `TENANT` produced no event that was captured. No tenant suppression event was captured. |
| Suppression alert (T8), one run | Scope `ACCOUNT`, one address put on the account suppression list: an `Email Bounced` event with subtype `OnAccountSuppressionList` was captured and the alert reached the SNS topic 9.5 s after the send, recipient masked (`s***@example.com`). A first attempt without `--suppress-first` produced only ordinary simulator bounces and no alert. | One run. |
| Access logging (T8), one run | S3 accepted a `LoggingConfiguration` on the export, payload and replica buckets, pointing at the log buckets with the prefixes `<prefix>-archive/export-bucket/`, `<prefix>-send/payload-bucket/` and `<prefix>-replica/replica-bucket/`. About 45 minutes after the first requests no log object had been delivered to the SG log bucket (S3 delivery is best effort and can take hours). Delivery is not proven. | Log buckets: SSE-S3, public access blocked, bucket policy allowing `logging.s3.amazonaws.com` `PutObject` with `aws:SourceAccount`. |
| Bucket ACL and VPC (T8), one run | All six buckets report the ACL `FULL_CONTROL` for the owner only (`AccessControl: Private` was accepted at create). The functions report an empty `VpcId` (no VPC, the default). | Adding `AccessControl` to an existing bucket and a deployment with `SubnetIds` and `SecurityGroupIds` were not tested. |
| Unit tests | 401 passed in about 10 s. | One run on the development machine, Python 3.13, no AWS. |
| Static analysis | Bandit, Semgrep (auto rules), shellcheck and cfn-lint reported nothing on the exported tree; see the STATIC ANALYSIS NOTES section of docs/threat-model.txt for the Checkov and cfn-guard findings. | One run each. |

Not run or inferred: the 24-hour quota pause, tenant suppression lists and their events (the `TENANT` scope was seen by behaviour only in T8), alarm notification by email, expiry of payload objects, delivery of S3 access logs, a deployment in a VPC, an update of an existing stack for SSE-SQS to SSE-KMS, the DynamoDB switch to the customer managed key and the inline to managed policy swap, `AccessControl` added to an existing bucket, the optional alert-topic KMS key, Object Lock modes, daylight-saving days, and any volume above the 3000-message rounds above. Each is described as inferred wherever the documents mention it.

## Cost notes

Nothing here is a price. Things that bill while the system is idle:

- The dispatcher Lambda starts every minute and keeps polling for about 55 seconds, so it runs almost continuously at the memory you set (1769 MB by default; inferred from the schedule, not read from a bill). Lower memory costs less but slows the dispatcher (see Test results).
- Its idle polling also makes SQS receive requests on both queues all the time (inferred from the code).
- The exporter Lambda runs hourly and ends in seconds when there is nothing to do.
- DynamoDB tables are on demand (cost follows requests and stored data, which are small); both tables are encrypted with the archive KMS key, and both have point-in-time recovery.
- S3 storage: exported mail with versioning (every overwritten or repeated object is kept), plus the replica copy, plus the payload bucket (versioned; objects expire after 15 days and old versions after 1 day).
- Mail Manager archive storage for the retention you choose (outside this repository).
- KMS: two customer managed keys when you deploy the replica (one in each Region). The key of the archive stack is also used by the two DynamoDB tables, so its request charges include theirs.
- CloudWatch: 14 alarms (4 in `export`, 8 in `send`, 2 in `events`), log groups (30 to 90 days) and custom metrics from the dispatcher and exporter.
- SNS, SQS and EventBridge usage is small.

## Security

See [docs/threat-model.txt](docs/threat-model.txt): scope, trust boundaries, threats and what remains, IAM and key-policy decisions (including wildcard resources and the archive policies that carry no `aws:SourceAccount` condition), limitations, and notes on static analysis findings. To report a possible security issue, follow [CONTRIBUTING.md](CONTRIBUTING.md#security-issue-notifications).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Run the offline checks before a pull request (commands in docs/operations.md): unit tests, `cfn-lint`, `shellcheck`, `bandit`.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
