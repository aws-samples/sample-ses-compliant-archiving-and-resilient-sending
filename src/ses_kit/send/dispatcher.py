# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Once-a-minute dispatcher: one rate-limited egress for every system that calls enqueue().

Sending is concurrent but paced. For each pull of at most 10 messages the main thread decodes, applies
the quota guard and takes the token-bucket tokens (phase A). A pool of ``send_workers`` threads then
runs the whole per-message I/O sequence for one message each (phase B): dedupe lookup, the SES call,
dedupe mark and SQS delete. The main thread alone changes dispatcher state and handles everything that
is not a plain success (phase C): counts, quota, rate, pauses, backoff releases and dead letters. The
bucket, not the pool, sets the average rate, so throughput is bounded by the smaller of the bucket rate
and ``send_workers`` divided by the time one message takes in its worker.

Thread safety: boto3 clients are thread-safe. Workers use the SES, SQS and DynamoDB clients (through the
dedupe store) for single calls only, and never touch ``counts``, ``paused``, ``quota_left``, the rate
controller or the bucket. Each client's connection pool is sized for ``send_workers`` in lambda_handler.
"""
from __future__ import annotations

import os
import random
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass

from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

from ses_kit.common.emf import emit_metrics
from ses_kit.send.bucket import RateController, TokenBucket
from ses_kit.send.errors import Action, classify_error, full_jitter
from ses_kit.send.payload import count_recipients, decode_message

NAMESPACE = "SesKit/Send"
HOLD_SECONDS = 300
MAX_SEND_WORKERS = 32
MIN_SLEEP_SECONDS = 0.001  # a smaller wait can round away on a large clock value and spin forever


@dataclass(frozen=True)
class Settings:
    tx_url: str
    bulk_url: str
    tx_dlq_url: str
    bulk_dlq_url: str
    utilization: float = 0.8
    rate_cap: float = 0.0  # 0 means no cap beyond utilization * MaxSendRate
    run_seconds: float = 55.0
    configuration_set: str = ""
    send_workers: int = 10  # SES calls in flight at once; the token bucket still sets the average rate

    def __post_init__(self):
        if not 0 < self.utilization <= 1:
            raise ValueError("UTILIZATION must be greater than 0 and at most 1")
        if self.run_seconds <= 0 or self.rate_cap < 0:
            raise ValueError("RUN_SECONDS must be positive and RATE_CAP must not be negative")
        if not 1 <= self.send_workers <= MAX_SEND_WORKERS:
            raise ValueError("SEND_WORKERS must be between 1 and %d" % MAX_SEND_WORKERS)

    @staticmethod
    def from_env(env) -> "Settings":
        return Settings(
            tx_url=env["TX_QUEUE_URL"],
            bulk_url=env["BULK_QUEUE_URL"],
            tx_dlq_url=env["TX_DLQ_URL"],
            bulk_dlq_url=env["BULK_DLQ_URL"],
            utilization=float(env.get("UTILIZATION", "0.8")),
            rate_cap=float(env.get("RATE_CAP", "0")),
            run_seconds=float(env.get("RUN_SECONDS", "55")),
            configuration_set=env.get("CONFIGURATION_SET", ""),
            send_workers=int(env.get("SEND_WORKERS", "10")),
        )


@dataclass
class _Ready:
    """A message that passed phase A: decoded, not a duplicate within its batch, and its tokens are taken."""

    kind: str
    msg: dict
    params: dict
    dedupe_id: str
    cost: int
    receive_count: int


# Outcomes a worker reports for one message. The worker only reports; the main thread decides what follows.
SENT = "sent"  # sent, marked (best effort) and deleted
SENT_DELETE_FAILED = "sent_delete_failed"  # sent and marked; the delete failed, so it reappears and is deduped
DEDUPED = "deduped"  # already sent earlier: deleted, not sent again
DEDUPED_DELETE_FAILED = "deduped_delete_failed"  # already sent earlier; the delete failed, so it is seen again
SEND_ERROR = "send_error"  # the SES call failed: the message is untouched
ERROR = "error"  # an unexpected failure before the send: the message is untouched


@dataclass
class _Result:
    entry: _Ready
    outcome: str
    error: Exception | None = None
    mark_failed: bool = False  # the dedupe mark raised (and was swallowed): a resend after a failed delete is then possible


class Dispatcher:
    def __init__(self, settings, ses, sqs, dedupe, s3=None, clock=time.monotonic, sleep=time.sleep,
                 rng=random, emit=emit_metrics):
        self.s, self.ses, self.sqs, self.dedupe, self.s3 = settings, ses, sqs, dedupe, s3
        self.clock, self.sleep, self.rng, self.emit = clock, sleep, rng, emit
        self.ctrl = None
        self.bucket = None
        self.quota_left = None
        self.paused = None
        self.counts = {"sent": 0, "throttled": 0, "dead_lettered": 0, "deduped": 0, "requeued": 0}
        # Timing and failure diagnostics, kept apart from counts so the returned summary does not change. Main thread only.
        self.diag = {"pulls": 0, "pulled_messages": 0, "receive_seconds": 0.0, "wait_seconds": 0.0,
                     "bucket_wait_seconds": 0.0,
                     "mark_failures": 0, "delete_failures": 0}

    # -- account state -------------------------------------------------------
    def _refresh_account(self):
        account = self.ses.get_account()
        quota = account.get("SendQuota") or {}
        max_rate = quota.get("MaxSendRate")
        if max_rate is None:
            raise RuntimeError("SES account did not report MaxSendRate")
        ceiling = max_rate * self.s.utilization
        if self.s.rate_cap > 0:
            ceiling = min(ceiling, self.s.rate_cap)
        ceiling = max(ceiling, 1.0)
        if self.ctrl is None:
            self.ctrl = RateController(ceiling, clock=self.clock)
            self.bucket = TokenBucket(self.ctrl.rate, clock=self.clock)
        else:
            self.ctrl.set_ceiling(ceiling)
            self.bucket.set_rate(self.ctrl.rate)
        # Max24HourSend of -1 means an unlimited quota; a missing figure leaves SES to enforce its own limit
        max_24h = quota.get("Max24HourSend")
        if max_24h is None or max_24h < 0:
            self.quota_left = None
        else:
            self.quota_left = max_24h - quota.get("SentLast24Hours", 0)
        if not account.get("SendingEnabled", True):
            self.paused = "account_paused"
        elif self.quota_left is not None and self.quota_left < 1:
            self.paused = "quota_exhausted"

    # -- main loop -----------------------------------------------------------
    def run(self) -> dict:
        deadline = self.clock() + self.s.run_seconds
        self._refresh_account()
        pool = ThreadPoolExecutor(max_workers=self.s.send_workers)  # one pool for the whole run
        try:
            last_tick = self.clock()
            while self.paused is None and self.clock() < deadline:
                now = self.clock()
                if now - last_tick >= 1.0:
                    self.ctrl.tick()
                    self.bucket.set_rate(self.ctrl.rate)
                    last_tick = now
                wait_for = self.bucket.seconds_until_available()
                if wait_for > 0:
                    self._sleep_for_tokens(max(min(wait_for, 0.25), MIN_SLEEP_SECONDS))
                    continue
                batch = max(1, min(10, int(self.bucket.available())))
                pulled = self._receive("tx", batch)
                if not pulled:
                    pulled = self._receive("bulk", batch, wait=1)
                self._process_batch(pulled, deadline, pool)
        finally:
            pool.shutdown(wait=True)
        self._emit_metrics()
        return dict(self.counts, paused=self.paused, rate=self.ctrl.rate)

    def _process_batch(self, pulled, deadline, pool):
        remaining = list(pulled)  # not yet looked at: never reaches a worker in this batch
        seen_ids: set[str] = set()  # ids already prepared in this batch: the same mail is never sent twice at once
        ready: list[_Ready] = []  # tokens are taken but the message has not been handed to a worker
        try:
            # Phase A (main thread): decode, in-batch duplicates, quota guard and tokens, in pull order.
            while remaining:
                kind, msg = remaining.pop(0)
                keep_going, entry = self._prepare(kind, msg, deadline, seen_ids)
                if entry:
                    ready.append(entry)
                if not keep_going:
                    break
            # Phase B: each worker runs the I/O of one message: dedupe lookup, send, mark, delete.
            batch, ready = ready, []
            submitted = self.clock()
            try:
                futures = [pool.submit(self._work, entry) for entry in batch]
                wait(futures)  # every message has been worked on before anything is released or dead-lettered
                # Phase C (main thread): handle every result, in submission order.
                self._finish([future.result() for future in futures])
            finally:
                self.diag["wait_seconds"] += self.clock() - submitted
        finally:
            # Whatever never reached a worker goes back. A pause holds it back like the message that hit
            # the limit, so the receive count does not climb while nothing can be sent.
            seconds = HOLD_SECONDS if self.paused else 0
            for entry in ready:
                self._refund(entry.cost)
            unsent = [(entry.kind, entry.msg) for entry in ready]
            for rest_kind, rest in unsent + remaining:
                try:
                    self._release(self._queue(rest_kind)[0], rest["ReceiptHandle"], seconds)
                except (ClientError, BotoCoreError):
                    pass  # it becomes visible again when its visibility timeout ends

    def _work(self, entry: _Ready) -> _Result:
        """Runs on a worker thread, for one message. It makes single calls on the shared clients and never
        touches the dispatcher's own state: the outcome goes back to the main thread. Order per message:
        lookup, send, mark, delete. The delete comes only after a send or a positive lookup."""
        try:
            if self._seen(entry.dedupe_id):
                return _Result(entry, DEDUPED if self._try_delete(entry) is None else DEDUPED_DELETE_FAILED)
            try:
                self.ses.send_email(**entry.params)
            except Exception as exc:  # the main thread decides what each kind of error means
                return _Result(entry, SEND_ERROR, exc)
            mark_failed = False
            try:
                self.dedupe.mark(entry.dedupe_id)
            except Exception:  # best effort: the mail is sent, so the message must still be deleted
                mark_failed = True  # only the fact is kept: the error text could hold an address
            error = self._try_delete(entry)
            return _Result(entry, SENT if error is None else SENT_DELETE_FAILED, error, mark_failed)
        except Exception as exc:  # only the lookup can get here: nothing was sent
            return _Result(entry, ERROR, exc)

    def _try_delete(self, entry: _Ready) -> Exception | None:
        try:
            self._delete(self._queue(entry.kind)[0], entry.msg["ReceiptHandle"])
        except Exception as exc:  # the mail is sent or known to be a duplicate: the message reappears and is deduped
            return exc
        return None

    def _finish(self, results: list[_Result]):
        """Phase C. Every message has already been worked on, so every result is handled even when an
        earlier one paused the run or raised; the first unexpected error is raised at the end. A
        message left in the queue (failed delete, unexpected error) reappears after its visibility
        timeout and is then caught by the dedupe table if it was sent: a duplicate at worst, never a loss."""
        throttled = False
        failure: Exception | None = None
        for result in results:
            entry, outcome = result.entry, result.outcome
            self.diag["mark_failures"] += result.mark_failed
            self.diag["delete_failures"] += outcome in (SENT_DELETE_FAILED, DEDUPED_DELETE_FAILED)
            try:
                if outcome in (SENT, SENT_DELETE_FAILED):
                    self.counts["sent"] += 1  # a failed delete is not a failed send: nothing is raised, nothing logged
                    continue
                self._refund(entry.cost)  # tokens stay spent: they are a pacing budget
                if outcome in (DEDUPED, DEDUPED_DELETE_FAILED):
                    self.counts["deduped"] += 1
                    continue
                if outcome == ERROR or not isinstance(result.error, (ClientError, BotoCoreError)):
                    raise result.error  # unknown outcome: leave the message alone
                url, dlq = self._queue(entry.kind)
                if self._on_error(result.error, url, dlq, entry.msg, entry.receive_count) is Action.RETRY_RATE:
                    throttled = True
            except Exception as exc:
                failure = failure or exc
        if throttled:  # once per batch, however many of its messages were throttled
            self.ctrl.on_throttle()
            self.bucket.set_rate(self.ctrl.rate)
        if failure:
            raise failure

    def _refund(self, cost):
        if self.quota_left is not None:
            self.quota_left += cost

    def _queue(self, kind):
        return (self.s.tx_url, self.s.tx_dlq_url) if kind == "tx" else (self.s.bulk_url, self.s.bulk_dlq_url)

    def _receive(self, kind, count, wait=0):
        url, _ = self._queue(kind)
        started = self.clock()
        try:
            response = self.sqs.receive_message(
                QueueUrl=url, MaxNumberOfMessages=count, WaitTimeSeconds=wait,
                AttributeNames=["ApproximateReceiveCount"],
            )
        finally:
            self.diag["receive_seconds"] += self.clock() - started
        messages = response.get("Messages", [])
        if messages:
            self.diag["pulls"] += 1
            self.diag["pulled_messages"] += len(messages)
        return [(kind, m) for m in messages]

    def _sleep_for_tokens(self, seconds):
        started = self.clock()
        try:
            self.sleep(seconds)
        finally:
            self.diag["bucket_wait_seconds"] += self.clock() - started

    # -- one message, phase A --------------------------------------------------
    def _prepare(self, kind, msg, deadline, seen_ids) -> tuple[bool, _Ready | None]:
        """Returns (keep_going, entry). The entry is None when the message was dealt with or released here."""
        url, dlq = self._queue(kind)
        receipt = msg["ReceiptHandle"]
        receive_count = int(msg.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        try:
            dedupe_id, params = decode_message(msg["Body"], self.s3)
        except (ClientError, BotoCoreError):  # fetching an S3 payload failed: transient
            self._backoff(url, receipt, receive_count)
            return True, None
        except (ValueError, KeyError, TypeError, AttributeError) as exc:  # poison message: never retry it
            self._dead_letter(url, dlq, msg, "undecodable message (%s)" % type(exc).__name__)
            return True, None
        if dedupe_id in seen_ids:  # the same mail twice in one pull: the first copy is sent or retried
            self._delete(url, receipt)
            self.counts["deduped"] += 1
            return True, None
        cost = max(1, count_recipients(params))
        if self.quota_left is not None and self.quota_left < cost:
            self._release(url, receipt, HOLD_SECONDS)
            self.paused = "quota_guard"
            return False, None
        if not self._acquire(cost, deadline):
            self._release(url, receipt, 0)
            return False, None
        if self.s.configuration_set and "ConfigurationSetName" not in params:
            params = dict(params, ConfigurationSetName=self.s.configuration_set)
        if self.quota_left is not None:
            self.quota_left -= cost  # reserved now, so the guard sees messages still waiting for a worker
        seen_ids.add(dedupe_id)
        return True, _Ready(kind, msg, params, dedupe_id, cost, receive_count)

    def _seen(self, dedupe_id) -> bool:
        try:
            return self.dedupe.seen(dedupe_id)
        except (ClientError, BotoCoreError):
            return False  # best effort: a duplicate is better than a stall

    def _acquire(self, cost, deadline) -> bool:
        while not self.bucket.try_take(cost):
            if self.clock() >= deadline:
                return False
            self._sleep_for_tokens(max(min(self.bucket.seconds_until_available() or 0.05, 0.25), MIN_SLEEP_SECONDS))
        return True

    def _on_error(self, exc, url, dlq, msg, receive_count) -> Action:
        if isinstance(exc, ClientError):
            error = exc.response.get("Error", {})
            code, text = error.get("Code", ""), error.get("Message", "")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        else:
            code, text, status = type(exc).__name__, str(exc), None
        action = Action.PERMANENT if isinstance(exc, ParamValidationError) else classify_error(code, text, status)
        receipt = msg["ReceiptHandle"]
        if action is Action.RETRY_RATE:
            self.counts["throttled"] += 1  # the caller slows the bucket down once for the whole batch
            self._backoff(url, receipt, receive_count)
        elif action in (Action.PAUSE_QUOTA, Action.PAUSE_ACCOUNT):
            self._release(url, receipt, HOLD_SECONDS)
            self.paused = action.value
        elif action is Action.PERMANENT:
            self._dead_letter(url, dlq, msg, code)  # the SES text can hold a recipient address, so keep only the code
        else:
            self._backoff(url, receipt, receive_count)
        return action

    # -- queue helpers -------------------------------------------------------
    def _delete(self, url, receipt):
        self.sqs.delete_message(QueueUrl=url, ReceiptHandle=receipt)

    def _release(self, url, receipt, seconds):
        self.sqs.change_message_visibility(QueueUrl=url, ReceiptHandle=receipt, VisibilityTimeout=seconds)

    def _backoff(self, url, receipt, receive_count):
        self._release(url, receipt, full_jitter(receive_count, rng=self.rng))
        self.counts["requeued"] += 1

    def _dead_letter(self, url, dlq, msg, reason):
        self.sqs.send_message(
            QueueUrl=dlq,
            MessageBody=msg["Body"],
            MessageAttributes={"Reason": {"DataType": "String", "StringValue": reason[:200]}},
        )
        self._delete(url, msg["ReceiptHandle"])
        self.counts["dead_lettered"] += 1

    def _emit_metrics(self):
        metrics = {name.title().replace("_", ""): (value, "Count") for name, value in self.counts.items()}
        metrics["CurrentRate"] = (self.ctrl.rate, "Count/Second")
        metrics["Paused"] = (1 if self.paused else 0, "Count")
        metrics["Pulls"] = (self.diag["pulls"], "Count")
        metrics["PulledMessages"] = (self.diag["pulled_messages"], "Count")
        metrics["ReceiveSeconds"] = (self.diag["receive_seconds"], "Seconds")
        metrics["WaitSeconds"] = (self.diag["wait_seconds"], "Seconds")
        metrics["TokenWaitSeconds"] = (self.diag["bucket_wait_seconds"], "Seconds")
        metrics["MarkFailures"] = (self.diag["mark_failures"], "Count")
        metrics["DeleteFailures"] = (self.diag["delete_failures"], "Count")
        self.emit(NAMESPACE, metrics)


def lambda_handler(event, context):
    import boto3
    from botocore.config import Config

    from ses_kit.send.dedupe import DedupeStore

    settings = Settings.from_env(os.environ)
    # The workers share these clients. The timeouts keep one stuck connection from holding a worker for long.
    pool_config = Config(connect_timeout=5, read_timeout=10, max_pool_connections=max(10, settings.send_workers))
    dispatcher = Dispatcher(
        settings,
        # No hidden retries. total_max_attempts counts the first call, so 1 means no retry
        # (max_attempts counts retries and 1 would still allow one hidden retry).
        boto3.client("sesv2", config=Config(
            retries={"mode": "standard", "total_max_attempts": 1}, connect_timeout=5, read_timeout=10,
            max_pool_connections=max(10, settings.send_workers))),  # one connection per worker
        boto3.client("sqs", config=pool_config),
        DedupeStore(os.environ["DEDUPE_TABLE"], ddb=boto3.client("dynamodb", config=pool_config)),
        s3=boto3.client("s3"),
    )
    return dispatcher.run()
