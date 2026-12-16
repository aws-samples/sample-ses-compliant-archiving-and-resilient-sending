# Architecture and design decisions

This document explains why the kit is built the way it is. The README has the overview and the measured results; docs/operations.md has the day-two procedures; docs/threat-model.txt has the security view. Wording follows one rule: "tested" means it ran, with the conditions and the number of runs given in the README; "inferred" means it follows from the code or from AWS documentation but was not run.

## Modules

Four modules, each its own CloudFormation stack (plus a small `replica` stack in the second Region). They share one Python package, `ses_kit`, packaged by `scripts/deploy.sh`. Decision logic is pure Python behind small interfaces (time windows, token bucket, error classification, export slice state machine), so the unit tests need no AWS. The AWS-facing code is thin.

| Module | Package | Role |
|---|---|---|
| archive | (templates only) | Archives, configuration sets, tenants, export bucket, keys, replication. |
| export | `ses_kit.export` | `planner` (slice state machine), `exporter` (Lambda), `store` (DynamoDB), `api` (Mail Manager export calls), `counter` (counts exported objects), `verify` and `backfill` (command line). |
| send | `ses_kit.send` | `client` (`enqueue()`), `payload`, `dedupe`, `bucket` (token bucket, rate controller), `errors`, `dispatcher` (Lambda). |
| events | `ses_kit.events` | `alert` (format and publish), `digest` (daily suppression list digest). |

## Export design

### Day windows are local midnight to local midnight, and a day is exported after a settle delay

A window is a whole local day in the zone you set (`TimeZone`). The end of the window is the next local midnight, never "now". A scheduler that fires late, or at an hour that is not a day boundary, therefore produces the same window and the same S3 prefix, and the folder a reader looks in is the calendar day the business uses. The cursor always sits on a local midnight; the code refuses a cursor that does not.

Archiving is asynchronous: a message can reach the archive some time after SES accepted it. A day is therefore exported only when `now >= day end + SettleHours` (default 2). In the one end-to-end run the HK archive showed all 10 messages after 3.0 s and the SG archive after 74.9 s (an upper bound, see the README). The two-hour default is a margin chosen for the sample, not a measured requirement; if you need a message to be in the export, choose a delay that fits your own arrival pattern. `SettleHours` may be fractional (2.5 is two and a half hours).

### Bisect instead of estimating

The exporter does not guess how many messages a day holds. It exports the whole day as one slice with `MaxResults` and, when the service says the range is too big, or when the count check below says the export was cut short, it splits the range in half and exports each half. The smallest slice is one minute; a slice that still fails there ends as `FAILED_FINAL`. Reasons: the volume of a day is not known beforehand; an estimate that is too low silently loses mail, and one that is too high makes many small exports; the service itself says when a range is too big, so the code follows the signal rather than a model of it. The same bisection is used by `verify` to count an archive despite the 1000-row cap of the search call.

### Export count check, because the service truncates silently

Measured on one run: when more messages match than `MaxResults`, the export ends `COMPLETED`, with no error, holding `MaxResults` plus one messages (1 gave 2, 5 gave 6, 1000 with 1200 matching gave 1001). The exporter therefore lists the `.eml` objects under `<uri>/<export id>/` after every completed export and treats a count at or above `MaxResults` as truncated, then splits. A count equal to `MaxResults` can mean an exact fit; the exporter splits anyway, which costs one extra export and never loses mail. The earlier version, without the count, ended `DONE` with 1001 of 1200 messages on the real service; this is the reason the check exists. The truncated export stays in S3 as a duplicate source and is never deleted. The service also reports "Too many messages match the search filter" as a failure in some cases; the planner splits on that text too.

The default `MaxResults` is 250000, the largest value the service accepted (measured: 1 to 250000 accepted, 250001 and above rejected). The count check makes a lower value safe as well; it only changes how many exports a busy day needs.

### The cursor moves only after success

For each archive the cursor (one DynamoDB item) moves to the end of a day only when every slice of that day is `COMPLETED`. Slice state is stored per slice, so an invocation that runs out of time or crashes resumes: a slice with a stored export id is polled, not started again. A failed day blocks the cursor and raises an alert; the exporter never skips ahead. This is the "duplicate or delay is better than a loss" rule applied to the export.

### Duplicates are preferred to loss

The range end of an export call is inclusive (measured: a 1200-message window split at a message time gave 701 + 500 with 1 shared). The kit does not shorten ranges to avoid the overlap, so a message exactly on a day boundary appears in both days. A repeat export to the same prefix is not idempotent: it adds a new `<export id>` folder (keys 1403 became 2805). Consumers of the export must de-duplicate by message id (the file name carries it). `verify` treats "more objects in S3 than in the archive" as `extra`, not as a failure.

### Failed slices and retries

A slice that ends `FAILED` or `CANCELLED` for a reason other than size is started again, up to 3 attempts, then it becomes `FAILED_FINAL`: an alert is published and the cursor stops. The slice record stays until you delete it (see docs/operations.md). The slice record is written without a condition; the exporter has one reserved execution so two copies cannot race.

### Slice naming and S3 layout

```
s3://<export bucket>/<prefix>/YYYY/MM/DD/<export id>/<message id>_<message id>.eml
s3://<export bucket>/<prefix>/YYYY/MM/DD/<export id>/<message id>_<message id>-meta.json
s3://<export bucket>/<prefix>/YYYY/MM/DD/export-<archive id>            (zero-byte marker)
s3://<export bucket>/<prefix>/YYYY/MM/DD/slice-HHMMSSZ-HHMMSSZ/<export id>/...   (a split day)
s3://<export bucket>/<prefix>/YYYY/MM/DD.fixed/...                       (backfill)
```

- `<prefix>` is `sg-customers` or `hk-customers` (set in the exporter's `ARCHIVES` environment variable in `template/export.yaml`).
- `YYYY/MM/DD` is the local day, in the zone of the stack. The folder name is a local date; the clock times inside `slice-` folder names are UTC (the `Z` marks UTC) and carry no date. A slice folder lives under the local day it belongs to, so a slice folder name can show a UTC time that falls on the previous or the next calendar day.
- `<export id>` is created by Mail Manager. Each export call writes its own folder and one marker object `export-<archive id>` beside the export folders; the marker is zero bytes. Every email is two objects: `.eml` and `-meta.json`. In the one end-to-end run each export of 10 messages held 21 objects (10 + 10 + the marker).
- The slice state key in DynamoDB is `pk=<archive id>`, `sk=SLICE#<start>/<end>` with both times as UTC `YYYYMMDDTHHMMSSZ`. The cursor item is `sk=CURSOR`. A backfill uses `pk=fixed:<run id>:<archive id>`.
- After the settle delay the exporter writes whole days; `.fixed` days come only from `backfill`.

### Shared deadline: an hourly schedule catches up

The exporter has 900 seconds. All archives in one invocation share one deadline (the remaining time minus 60 seconds). If the first archive uses the time, the second may not start in that run and is picked up by the next hourly run. The `DaysBehind` metric and its alarm show the delay (three consecutive hours at 1 or more).

## Send design

### One shared egress, because SES limits are per account and Region

The sending rate (`MaxSendRate`) and the 24-hour quota apply to the whole account in a Region, counted per recipient (AWS documentation, "Managing your Amazon SES sending limits" and "Service quotas in Amazon SES"). Several systems that each pace themselves cannot know about each other, so all of them enqueue to two queues and one dispatcher sends. The dispatcher reads `MaxSendRate` at the start of every run and uses `Utilization` of it (default 0.8; `RateCap` can lower it), which leaves room for senders that do not use the dispatcher. Measured: a direct sender at about 100 per second against a limit of 50 had about one third of its messages rejected in each of 3 rounds; through the dispatcher 3000 of 3000 were sent in each of 3 rounds with no throttling. A short burst of 500 in 1.9 s was not throttled at all on one run, which agrees with the AWS statement that the rate may be exceeded for short bursts but not for sustained periods.

Tokens are taken per recipient (To, Cc, Bcc). A message with many recipients can leave the token bucket in debt, so it is never starved while the long-run average stays at the rate.

### Priority lanes, starvation and short polling

Each pull takes from the transactional queue first and only falls back to the bulk queue (with a one-second long poll) when the transactional pull came back empty. Consequences:

- Starvation: a sustained transactional load can hold bulk mail back for as long as it lasts. The kit does not reserve a share for bulk. The `bulk-waiting` alarm (oldest bulk message older than `BulkAgeAlarmSeconds`, default 3600) is the signal.
- Short polling: the transactional pull does not wait (a short poll). SQS short polling can return an empty answer although messages exist (AWS documentation on short and long polling). An empty answer sends that loop to the bulk queue, so a transactional message can wait one more loop; this was not measured separately. In the one priority run, transactional latency under a draining backlog was within the baseline (see the README).

### Concurrency design: workers, main-thread state, memory and CPU

The dispatcher runs about 55 seconds per minute. Per pull of at most 10 messages the main thread decodes, applies the quota guard and takes tokens (phase A). A pool of `SendWorkers` threads (default 10) then runs the I/O of each message: duplicate lookup, the SES call, duplicate mark and queue delete (phase B). Only the main thread changes dispatcher state and handles every outcome that is not a plain success: counters, rate, pauses, backoff releases and dead letters (phase C). Workers never touch the token bucket or the counters, so there is no lock to get wrong. The token bucket, not the pool, sets the average rate; workers only let calls overlap so that a slow SES round trip does not hold the rate down. An early sequential design was replaced after early runs were slow; those runs were partly limited by the test's own producer, so no figure from them is quoted.

The dispatcher is CPU bound. Measured with 3000 queued messages and 10 workers (one run each at 256 and 1024 MB): 256 MB about 13 messages per second, 1024 MB about 27, 1769 MB about 33 to 38. Memory is therefore a parameter (`DispatcherMemoryMb`, default 1769 MB, one full vCPU). With the account limit at 50 and `Utilization` 0.8 the ceiling is 40 per second; 38 per second was measured inside the send window at 1769 MB. Raising the SES limit does not raise the dispatcher past its CPU ceiling; more throughput than one dispatcher gives needs a second dispatcher on its own queues, which this sample does not include.

Clients are created once per run with a pool sized for the workers and short timeouts (connect 5 s, read 10 s), and SES calls are made without hidden retries, so every throttle is visible to the rate controller.

### Rate control and error handling

On a throttle the controller halves the rate (floor 1 per second) once per pulled batch, however many messages in it were throttled, and then climbs back by 5 percent of the ceiling per second after a 5-second cool-down. The controller is rebuilt at every run, by design: the next minute starts at the ceiling again (measured: the rate was back at 40 in the minute after a throttle episode).

| SES answer | Action |
|---|---|
| "Maximum sending rate exceeded", `TooManyRequestsException`, HTTP 429 | Release the message with exponential backoff and full jitter (5 s base, 900 s cap), slow down. |
| "Daily message quota exceeded" | Pause: stop sending, hold the message for 300 s, set `Paused`. Unit-tested only. |
| `SendingPausedException`, `AccountSuspendedException`, `AccessDeniedException` | Pause and alarm (systemic; never dead-letter). |
| `MessageRejected`, `NotFoundException`, `BadRequestException`, `LimitExceededException`, `ValidationException`, `InvalidParameterValue`, `MailFromDomainNotVerifiedException`, and a request that fails local validation | Dead-letter at once with the error code as the reason. The SES text can hold an address, so only the code is kept. |
| Anything else | Back off and retry. |

A message that cannot be decoded is dead-lettered. The queues also redrive to the DLQ after 100 receives as a backstop (the dispatcher releases held messages repeatedly during a pause, and each release counts as a receive).

### Dedupe is best effort, and what its window is

The queues are encrypted with the AWS managed key `alias/aws/sqs`, and the duplicate-guard table (like the export state table) with the archive KMS key; the table has point-in-time recovery although it is a cache. SQS standard queues deliver at least once. The dispatcher looks the dedupe id up in DynamoDB before the call and writes it after a successful send. If the process dies between the send and the write, the message is sent twice; if the write fails, the failure is counted (`MarkFailures`) and the message is still deleted. If the delete fails after a send, the message reappears and the lookup catches it. Entries carry a 24-hour TTL; DynamoDB removes expired items lazily, so the effective window is at least 24 hours and not a fixed number. A message enqueued without a `dedupe_id` gets a random one and is therefore not protected against being enqueued twice by the caller. The choice is deliberate: a duplicate is better than a lost financial notice.

### Large messages

A message whose encoded body exceeds 200,000 bytes is written to the payload bucket under `payloads/` and the queue holds a pointer. Binary values are base64 encoded. The payload bucket uses SSE-S3 (not the archive key), is versioned, blocks public access, refuses plain HTTP, and expires objects after 15 days (the queues keep messages for 14 days, so a payload outlives its message). Expiring an object in a versioned bucket leaves a delete marker, so a second lifecycle rule removes noncurrent versions after 1 day and the markers that remain with no version behind them. Payloads are not deleted after the send. This path was unit-tested with fakes and ran once in a real account (T8, one deployment): a bulk message of 300,000 bytes went through the payload bucket and was sent, as one of 306 messages that were all sent; the bucket held 1 version after the run and had both lifecycle rules. Expiry of payload objects was not observed.

## Tenant suppression scope: a trade-off, based on documented AWS behaviour

The archive stack parameter `SuppressionScope` is `ACCOUNT` (the SES default) or `TENANT`. AWS documentation ("Using tenant-level suppression lists in Amazon SES") describes the precedence: configuration set settings first, then tenant settings, then account defaults. With scope `TENANT`, SES checks only the tenant's list and skips the account-level list: an address on the account list but not on the tenant's list is not suppressed. Hard bounces are also added to a global list that SES manages; complaints go to the tenant list only. A tenant suppression event has the bounce subtype `OnTenantSuppressionList` and an event tag `ses:tenant-name`.

| | `ACCOUNT` (default) | `TENANT` |
|---|---|---|
| Effect | One list. A bounce or complaint for one brand blocks the address for every brand. | One list per brand. A complaint for one brand does not block the others. |
| Reputation view | More conservative: a complaining address is not mailed again by any brand. | A brand can keep mailing an address that complained to another brand. Decide this with your compliance owner. |
| Alerting here | The alert rule and the digest both see it. | The alert rule matches any subtype starting with `On` (so it should match tenant events: inferred). The daily digest reads only the account-level list and does not show tenant lists. |

Only the `ACCOUNT` path produced a suppression event (a real `OnAccountSuppressionList` event in T7 and again in T8, one run each). The `TENANT` scope was set on the stack and set back (T7 once; T8 update of 49 s, then back to `ACCOUNT`). In T8 (one run each) a send on behalf of tenant `BrandA` to an address on the account suppression list produced no `OnAccountSuppressionList` event in a 10-minute window under `TENANT`, and the same test under `ACCOUNT` produced one. That agrees with the documented behaviour, but it is a behaviour observation only: `get-tenant` did not return the suppression attributes with the CLI version used, and no tenant suppression event (`OnTenantSuppressionList`) was captured, so the alert rule on tenant events stays inferred. This kit sets the suppression attributes on tenants only, not on configuration sets.

## EventBridge is best effort, so there is a digest

SES publishes events to EventBridge on a best-effort basis, and events can arrive out of order. An alert built only on events can miss one. The `events` stack therefore also runs a digest Lambda daily at 01:00 UTC that lists the addresses added to the account suppression list in the last 24 hours (a count by reason and up to 20 masked sample addresses) and publishes it to the alert topic. Alerts mask addresses by default (`ShowAddresses=false`); the masking also covers address-like text inside diagnostic codes. One alert is published per matching event, with no aggregation, so a large suppressed batch produces a large number of alerts.

## Why archives and buckets are retained on stack delete

The export bucket, replica bucket, payload bucket, both KMS keys, both Mail Manager archives and the export state table have a `Retain` deletion policy. The archives and the export are the compliance record: a stack delete (or a failed update that replaces a resource) must not remove mail, must not remove the key that reads it, and must not remove the export cursor. The archive's KMS key cannot be changed in place, so the key is retained with it. The cost is that a later deploy with the same prefix meets resources that already exist (see docs/operations.md), and that you must delete them on purpose (`destroy.sh --include-data`) when you want them gone. The duplicate-guard table is not retained: it is a 24-hour cache.

## Limits

Only what a test showed, or AWS documentation states.

Tested (account and conditions in the README; each one run unless stated):

- `StartArchiveExport` accepts `MaxResults` from 1 to 250000 and rejects 250001 and above ("MaxResults must be larger than 0 and not larger than 250000").
- An export of more matches than `MaxResults` completes with no error and holds `MaxResults` + 1 messages.
- The export range end is inclusive.
- A repeat export to the same prefix adds a new export folder.
- Archive search: at most 1000 rows per call, no paging (the Mail Manager API model gives 0 to 1000 for `MaxResults` of `StartArchiveSearch`); a count over a 1200-message window by bisection returned 1200.
- The SES per-second limit answers with `TooManyRequestsException` and the text "Maximum sending rate exceeded." (3 rounds); a short burst of 500 in 1.9 s was not throttled (one run).
- Dispatcher throughput by memory: see above.

AWS documentation:

- Sending quotas (rate and 24-hour) are per Region and per account and are counted per recipient; the rate may be exceeded for short bursts, not for sustained periods; in the sandbox the limits are 200 per 24 hours and 1 per second ("Managing your Amazon SES sending limits"; "Service quotas in Amazon SES").
- Suppression scope and precedence (see above).
- Mail Manager archiving does not support the confused-deputy condition keys `aws:SourceArn`, `aws:SourceAccount`, `aws:SourceOrgID` and `aws:SourceOrgPaths` in its policies; the service tests the caller's write access to the export bucket instead with forward access sessions (SES Developer Guide, section "Permission policies for Email archiving"). This is why the archive key policy and export bucket policy have `ses.amazonaws.com` statements without those conditions, and why the exporter role needs S3 and KMS permissions on the export destination.

## Known limitations

From the review ledger and the tests. Items marked "inferred" were not run.

Sending
- One dispatcher: about 33 to 38 messages per second at the default memory; a higher volume needs more than one dispatcher. There is a second-level gap at each minute boundary between runs.
- Other senders in the same account and Region share the same limit; the dispatcher only paces its own traffic and halves its rate when SES throttles it.
- Transactional load can starve bulk; short-poll caveat for the transactional lane (see above).
- Dedupe is best effort; a duplicate is possible after a crash between send and mark, or when mark and delete both fail.
- A request that fails local parameter validation while an S3 payload is fetched is treated as transient and retried with backoff. A message being processed when an unexpected exception escapes the dispatcher is not released at once; it reappears after its visibility timeout (a duplicate at worst, never a loss).
- The retry backoff would overflow at a receive count above about 1025. The queues dead-letter at 100 receives, so this cannot occur with the templates as shipped (inferred; relevant only if you raise `maxReceiveCount`).
- The token bucket does not validate a rate of zero or below; the dispatcher always passes a rate of at least 1 (inferred).
- A decoded queue body that is valid JSON but not an object, and a payload dictionary whose only key is `__b64__`, are not specially handled; the first is dead-lettered by the dispatcher's broad decode handling (inferred). Neither can come from `enqueue()` with valid SES parameters.
- Large messages and the payload bucket path are unit-tested and ran once in a real account (T8: one 300,000-byte message sent); payload objects expire by lifecycle, not at send time, and expiry was not observed; the payload bucket has no key of your own (SSE-S3).
- The 24-hour quota pause is unit-tested only.
- The alert topic with your own KMS key (`AlertTopicKmsKeyId`) is checked by template tests only; the key policy needed for CloudWatch is documented in the template, not exercised. In T8 (one run) two alarm notifications reached a subscribed SQS queue through the SNS topic; notification by email was not tested.

Export and verify
- The cursor starts at the local midnight `LookbackDays` before the first run (1 by default). Days before that are not exported unless you set the cursor or use `backfill`.
- The exporter's slice record is written unconditionally; this relies on the single reserved execution.
- A slice left `SUBMITTED` when the deadline is reached is resumed on the next run by polling its stored export id; this resume path is unit-tested only.
- Days with 23 or 25 hours (daylight-saving transitions) are computed with the Python time zone database; there is no test for a 25-hour day (inferred correct).
- `verify` rebuilds the day prefix itself (a test pins that it matches the exporter). If a slice is capped at one minute and S3 holds fewer objects than the archive, the result is `unknown_capped`, not `missing`.
- A truncated export, a repeat export and adjacent-range overlap all leave extra objects in S3; nothing is deleted by the kit.
- The export state table has a generated name; a replacement table starts without a cursor.
- Exports and counts run one slice at a time (no parallel exports).
- `LOOKBACK_DAYS` and `MAX_RESULTS` must be whole numbers ("5" or "5.0"); CloudFormation accepts a fraction for a Number parameter, the exporter then stops with an error that names the setting. `SETTLE_HOURS` may be fractional.

Events
- One alert per event, no aggregation (an alert storm is possible after a large suppressed batch).
- The alert masks addresses with a conservative pattern; an address with an unusual quoted local part inside a diagnostic text may not be masked.
- The digest looks back 24 hours from the time it runs (01:00 UTC); a missed run is not made up by the next one. It shows only the account-level list.
- Tenant suppression events were not captured and the `TENANT` scope was seen by behaviour only: in T8 (one run each) an address on the account suppression list produced no `OnAccountSuppressionList` event under `TENANT` and did under `ACCOUNT`.

Scripts
- `destroy.sh` looks an archive up by name across all pages of `list-archives`. If two archives with different ids have the same name it deletes neither and says so; delete the right one by hand.
- `deploy.sh` has no option for `ScheduleExpression` or `BulkAgeAlarmSeconds`; change those with `aws cloudformation deploy` on the template, or edit the default.
- Tool versions in `requirements-dev.txt` are not pinned; the checks in this repository ran with the versions listed in docs/operations.md.
