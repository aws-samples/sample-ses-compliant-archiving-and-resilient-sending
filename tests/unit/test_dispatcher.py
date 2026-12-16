# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import dataclasses
import json
import random
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ParamValidationError

import ses_kit.send.dispatcher as dispatcher_module

from ses_kit.send.dedupe import DedupeStore
from ses_kit.send.dispatcher import Dispatcher, Settings
from ses_kit.send.payload import encode_message

TX, BULK = "https://q/tx", "https://q/bulk"
TX_DLQ, BULK_DLQ = "https://q/tx-dlq", "https://q/bulk-dlq"


START = 1000.0


class Clock:
    def __init__(self):
        self.now = START
        self.sleeps = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > 200000:
            raise AssertionError("the dispatcher is spinning: too many sleeps")
        self.now += seconds


class FakeSes:
    """Thread-safe: the dispatcher calls send_email from worker threads."""

    def __init__(self, clock, max_rate=10, daily=1000, sent_24h=0):
        self.clock, self.calls, self.script = clock, [], []
        self.quota = {"MaxSendRate": max_rate, "Max24HourSend": daily, "SentLast24Hours": sent_24h}
        self.sending_enabled = True
        self.errors = {}  # first recipient address -> exception, for tests with concurrent sends
        self.during = None  # optional hook called inside every send, outside the lock
        self.lock = threading.Lock()
        self.active = self.max_active = 0
        self.threads = set()

    def get_account(self):
        return {"SendQuota": self.quota, "SendingEnabled": self.sending_enabled}

    def send_email(self, **params):
        with self.lock:
            self.calls.append((self.clock(), params))
            self.threads.add(threading.get_ident())
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            outcome = self.script.pop(0) if self.script else None
            outcome = outcome or self.errors.get(params["Destination"]["ToAddresses"][0])
        try:
            if self.during:
                self.during()
        finally:
            with self.lock:
                self.active -= 1
        if outcome:
            raise outcome


class FakeSqs:
    def __init__(self, clock):
        self.clock = clock
        self.queues = {TX: [], BULK: [], TX_DLQ: [], BULK_DLQ: []}
        self.deleted, self.visibility, self.dead = [], [], []
        self.deleted_at = []  # clock value at each delete (deletes run on worker threads; only the main thread moves the fake clock)
        self.receives = 0

    def receive_message(self, QueueUrl, MaxNumberOfMessages=1, WaitTimeSeconds=0, **kwargs):
        self.receives += 1
        queue = self.queues[QueueUrl]
        taken, queue[:] = queue[:MaxNumberOfMessages], queue[MaxNumberOfMessages:]
        if not taken and WaitTimeSeconds:
            self.clock.sleep(WaitTimeSeconds)
        return {"Messages": taken} if taken else {}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)
        self.deleted_at.append(self.clock())

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout):
        self.visibility.append((ReceiptHandle, VisibilityTimeout))

    def send_message(self, QueueUrl, MessageBody, **kwargs):
        self.dead.append((QueueUrl, MessageBody, kwargs))


class FakeDdb:
    def __init__(self):
        self.items = set()

    def get_item(self, TableName, Key, ConsistentRead=False):
        return {"Item": {}} if Key["id"]["S"] in self.items else {}

    def put_item(self, TableName, Item):
        self.items.add(Item["id"]["S"])


def ses_error(code, message, status=400):
    return ClientError({"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": status}}, "SendEmail")


def message(index, recipients=1, count=1):
    params = {
        "FromEmailAddress": "sender@example.com",
        "Destination": {"ToAddresses": ["r%d-%d@example.com" % (index, n) for n in range(recipients)]},
        "Content": {"Simple": {"Subject": {"Data": "s"}, "Body": {"Text": {"Data": "b"}}}},
    }
    return {
        "MessageId": "m%d" % index,
        "ReceiptHandle": "r%d" % index,
        "Body": encode_message(params, "id%d" % index),
        "Attributes": {"ApproximateReceiveCount": str(count)},
    }


@pytest.fixture
def world():
    clock = Clock()
    ses, sqs, ddb = FakeSes(clock), FakeSqs(clock), FakeDdb()
    settings = Settings(TX, BULK, TX_DLQ, BULK_DLQ, utilization=0.5, run_seconds=30, send_workers=1)
    dedupe = DedupeStore("example-table", ddb=ddb, clock=clock)
    dispatcher = Dispatcher(settings, ses, sqs, dedupe, clock=clock, sleep=clock.sleep, rng=random.Random(1), emit=lambda *a, **k: None)
    return dispatcher, ses, sqs, ddb, clock


def with_workers(world, workers, max_rate=None, **changes):
    """The same world with more send workers (and optionally a faster account)."""
    dispatcher, ses, _, _, _ = world
    dispatcher.s = dataclasses.replace(dispatcher.s, send_workers=workers, **changes)
    if max_rate:
        ses.quota["MaxSendRate"] = max_rate
    return world


def test_transactional_is_sent_before_bulk(world):
    dispatcher, ses, sqs, _, _ = world
    sqs.queues[BULK] = [message(i) for i in (1, 2, 3)]
    sqs.queues[TX] = [message(10), message(11)]
    summary = dispatcher.run()
    order = [p["Destination"]["ToAddresses"][0] for _, p in ses.calls]
    assert order == ["r10-0@example.com", "r11-0@example.com", "r1-0@example.com", "r2-0@example.com", "r3-0@example.com"]
    assert summary["sent"] == 5 and len(sqs.deleted) == 5


def test_sending_is_paced_to_utilization_times_max_rate(world):
    dispatcher, ses, sqs, _, _ = world  # max 10/s * 0.5 = 5/s, burst 5
    sqs.queues[BULK] = [message(i) for i in range(30)]
    dispatcher.run()
    assert len(ses.calls) == 30
    # tokens are taken on the main thread and a pull is sent together, so pacing shows in when the batches finish
    assert 4.5 <= sqs.deleted_at[-1] - START <= 6.5  # (30 - 5 burst) / 5 per second = 5 s


def test_recipients_count_against_the_rate(world):
    dispatcher, ses, sqs, _, _ = world
    sqs.queues[BULK] = [message(i, recipients=5) for i in range(6)]  # 30 recipients at 5/s
    dispatcher.run()
    assert sqs.deleted_at[-1] - START >= 4.0


def test_rate_error_requeues_with_backoff_and_slows_down(world):
    dispatcher, ses, sqs, _, _ = world
    ses.script = [ses_error("TooManyRequestsException", "Maximum sending rate exceeded.", 429)]
    sqs.queues[BULK] = [message(1, count=3)]
    summary = dispatcher.run()
    assert summary["throttled"] == 1 and summary["requeued"] == 1
    assert "r1" not in sqs.deleted
    handle, timeout = sqs.visibility[0]
    assert handle == "r1" and 1 <= timeout <= 20  # base 5 s, receive count 3
    assert len(ses.calls) == 1


def test_daily_quota_error_stops_the_run_and_holds_the_message(world):
    dispatcher, ses, sqs, _, _ = world
    ses.script = [ses_error("TooManyRequestsException", "Daily message quota exceeded.", 429)]
    sqs.queues[BULK] = [message(1), message(2), message(3)]
    summary = dispatcher.run()
    assert summary["paused"] == "pause_quota"
    # the whole batch was already on its way: r2 and r3 were sent and are finished, r1 is held back
    assert len(ses.calls) == 3 and summary["sent"] == 2
    assert ("r1", 300) in sqs.visibility
    assert sqs.deleted == ["r2", "r3"]
    assert sqs.receives == 2  # one pull from each queue, then the run ends


def test_permanent_error_goes_to_the_dead_letter_queue(world):
    dispatcher, ses, sqs, _, _ = world
    ses.script = [ses_error("MessageRejected", "Email address is not verified.")]
    sqs.queues[TX] = [message(1)]
    summary = dispatcher.run()
    assert summary["dead_lettered"] == 1
    assert sqs.dead[0][0] == TX_DLQ
    reason = sqs.dead[0][2]["MessageAttributes"]["Reason"]["StringValue"]
    assert reason == "MessageRejected"  # the SES text can hold an address, so only the code is kept
    assert sqs.deleted == ["r1"]


def test_poison_message_is_dead_lettered_not_retried_forever(world):
    dispatcher, ses, sqs, _, _ = world
    bad = message(1)
    bad["Body"] = "not json"
    sqs.queues[BULK] = [bad]
    summary = dispatcher.run()
    assert summary["dead_lettered"] == 1 and ses.calls == [] and sqs.deleted == ["r1"]


def test_a_seen_id_is_deleted_without_sending(world):
    dispatcher, ses, sqs, ddb, _ = world
    ddb.items.add("id1")
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["deduped"] == 1 and ses.calls == [] and sqs.deleted == ["r1"]


def test_a_successful_send_is_recorded_for_dedupe(world):
    dispatcher, _, sqs, ddb, _ = world
    sqs.queues[BULK] = [message(1)]
    dispatcher.run()
    assert "id1" in ddb.items


def test_quota_guard_refuses_a_send_that_would_cross_the_24_hour_limit(world):
    dispatcher, ses, sqs, _, _ = world
    ses.quota = {"MaxSendRate": 10, "Max24HourSend": 1000, "SentLast24Hours": 999}
    sqs.queues[BULK] = [message(1, recipients=2)]
    summary = dispatcher.run()
    assert ses.calls == [] and summary["paused"] == "quota_guard"
    assert ("r1", 300) in sqs.visibility


def test_transient_error_retries_later(world):
    dispatcher, ses, sqs, _, _ = world
    ses.script = [ses_error("ServiceUnavailable", "x", 503)]
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["requeued"] == 1 and summary["throttled"] == 0 and sqs.deleted == []


def test_settings_validation():
    base = {"TX_QUEUE_URL": TX, "BULK_QUEUE_URL": BULK, "TX_DLQ_URL": TX_DLQ, "BULK_DLQ_URL": BULK_DLQ}
    assert Settings.from_env(base).utilization == 0.8
    with pytest.raises(ValueError):
        Settings.from_env(dict(base, UTILIZATION="1.5"))
    with pytest.raises(ValueError):
        Settings.from_env(dict(base, UTILIZATION="0"))
    with pytest.raises(KeyError):
        Settings.from_env({})


def test_an_unlimited_quota_is_not_a_guard(world):
    dispatcher, ses, sqs, _, _ = world
    ses.quota = {"MaxSendRate": 10, "Max24HourSend": -1, "SentLast24Hours": 5000}
    sqs.queues[BULK] = [message(1), message(2)]
    summary = dispatcher.run()
    assert summary["sent"] == 2 and summary["paused"] is None
    assert dispatcher.quota_left is None


def test_a_missing_max_send_rate_is_an_error(world):
    dispatcher, ses, sqs, _, _ = world
    ses.quota = {"Max24HourSend": 1000, "SentLast24Hours": 0}
    with pytest.raises(RuntimeError, match="MaxSendRate"):
        dispatcher.run()
    assert sqs.receives == 0


def test_a_missing_quota_figure_means_no_quota_guard(world):
    dispatcher, ses, sqs, _, _ = world
    ses.quota = {"MaxSendRate": 10}
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["sent"] == 1 and dispatcher.quota_left is None


def test_sending_disabled_pauses_without_pulling_any_message(world):
    dispatcher, ses, sqs, _, _ = world
    ses.sending_enabled = False
    sqs.queues[TX] = [message(1)]
    summary = dispatcher.run()
    assert summary["paused"] == "account_paused" and summary["sent"] == 0
    assert sqs.receives == 0 and sqs.deleted == [] and ses.calls == []


def test_an_exhausted_quota_pauses_without_pulling_any_message(world):
    dispatcher, ses, sqs, _, _ = world
    ses.quota = {"MaxSendRate": 10, "Max24HourSend": 1000, "SentLast24Hours": 1000}
    sqs.queues[TX] = [message(1)]
    summary = dispatcher.run()
    assert summary["paused"] == "quota_exhausted" and summary["sent"] == 0
    assert sqs.receives == 0 and sqs.deleted == [] and sqs.visibility == [] and ses.calls == []


@pytest.mark.parametrize("failure", [ses_error("ProvisionedThroughputExceededException", "x"), EndpointConnectionError(endpoint_url="https://example.com")])
def test_a_dedupe_mark_failure_does_not_cause_a_resend(world, monkeypatch, failure):
    dispatcher, ses, sqs, _, _ = world

    def broken(_):
        raise failure

    monkeypatch.setattr(dispatcher.dedupe, "mark", broken)
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["sent"] == 1 and sqs.deleted == ["r1"] and len(ses.calls) == 1


@pytest.mark.parametrize("failure", [ses_error("ProvisionedThroughputExceededException", "x"), EndpointConnectionError(endpoint_url="https://example.com")])
def test_a_dedupe_lookup_failure_still_sends(world, monkeypatch, failure):
    dispatcher, ses, sqs, _, _ = world

    def broken(_):
        raise failure

    monkeypatch.setattr(dispatcher.dedupe, "seen", broken)
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["sent"] == 1 and sqs.deleted == ["r1"] and summary["deduped"] == 0


def test_an_unexpected_exception_in_the_dedupe_lookup_is_raised_and_nothing_is_sent_or_deleted(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = world

    def boom(_):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatcher.dedupe, "seen", boom)
    sqs.queues[BULK] = [message(1), message(2), message(3)]
    with pytest.raises(RuntimeError, match="boom"):
        dispatcher.run()
    # the lookup runs in the worker; a message whose lookup failed is left to its visibility timeout
    assert ses.calls == [] and sqs.deleted == [] and ddb.items == set()
    assert dispatcher.quota_left == 1000  # the reservations of the unsent messages were given back


def test_an_unexpected_exception_while_preparing_releases_messages_that_already_hold_tokens(world):
    dispatcher, ses, sqs, ddb, _ = world

    class BrokenS3:
        def get_object(self, **kwargs):
            raise RuntimeError("boom")

    dispatcher.s3 = BrokenS3()
    pointer = message(3)
    pointer["Body"] = json.dumps({"v": 1, "dedupe_id": "id3", "s3": {"bucket": "amzn-s3-demo-bucket", "key": "k"}})
    sqs.queues[BULK] = [message(1), message(2), pointer, message(4)]
    with pytest.raises(RuntimeError, match="boom"):
        dispatcher.run()
    # r1 and r2 were prepared but never sent: back at once. r3 is left to its timeout. r4 never started.
    assert ("r1", 0) in sqs.visibility and ("r2", 0) in sqs.visibility and ("r4", 0) in sqs.visibility
    assert all(handle != "r3" for handle, _ in sqs.visibility)
    assert ses.calls == [] and sqs.deleted == [] and ddb.items == set()


def test_one_throttle_halves_the_rate_once(world):
    dispatcher, ses, sqs, _, _ = world
    dispatcher.s = dataclasses.replace(dispatcher.s, run_seconds=3)  # shorter than the 5 s cooldown
    ses.script = [ses_error("TooManyRequestsException", "Maximum sending rate exceeded.", 429)]
    sqs.queues[BULK] = [message(1), message(2), message(3)]
    summary = dispatcher.run()
    # r2 and r3 were already on their way with r1, so they are sent and finished; no later batch follows
    assert summary["throttled"] == 1 and len(ses.calls) == 3 and summary["sent"] == 2
    assert summary["paused"] is None
    assert dispatcher.ctrl.rate == dispatcher.ctrl.ceiling * 0.5
    assert dispatcher.bucket.rate == dispatcher.ctrl.rate
    assert sqs.deleted == ["r2", "r3"]


def test_the_deadline_releases_a_message_it_could_not_pace(world):
    dispatcher, ses, sqs, _, _ = world
    dispatcher.s = dataclasses.replace(dispatcher.s, run_seconds=0.5)
    sqs.queues[BULK] = [message(1, recipients=50), message(2, recipients=50), message(3)]
    summary = dispatcher.run()
    assert summary["sent"] == 1 and summary["paused"] is None
    assert ("r2", 0) in sqs.visibility and ("r3", 0) in sqs.visibility
    assert sqs.deleted == ["r1"]


def test_the_configuration_set_is_added_only_when_absent(world):
    dispatcher, ses, sqs, _, _ = world
    dispatcher.s = dataclasses.replace(dispatcher.s, configuration_set="example-set")
    own = message(2)
    document = json.loads(own["Body"])
    document["params"]["ConfigurationSetName"] = "caller-set"
    own["Body"] = json.dumps(document)
    sqs.queues[BULK] = [message(1), own]
    dispatcher.run()
    names = [p["ConfigurationSetName"] for _, p in ses.calls]
    assert names == ["example-set", "caller-set"]


def test_a_paused_account_error_stops_the_run_and_holds_the_rest(world):
    dispatcher, ses, sqs, _, _ = world
    ses.script = [ses_error("SendingPausedException", "Sending is paused for this account.")]
    sqs.queues[TX] = [message(1), message(2)]
    summary = dispatcher.run()
    assert summary["paused"] == "pause_account" and summary["sent"] == 1  # r2 was already on its way
    assert ("r1", 300) in sqs.visibility
    assert sqs.deleted == ["r2"]


def test_an_s3_failure_on_a_pointer_payload_is_retried_not_dead_lettered(world):
    dispatcher, ses, sqs, _, _ = world

    class BrokenS3:
        def get_object(self, **kwargs):
            raise ses_error("ServiceUnavailable", "x", 503)

    dispatcher.s3 = BrokenS3()
    pointer = message(1, count=2)
    pointer["Body"] = json.dumps({"v": 1, "dedupe_id": "id1", "s3": {"bucket": "amzn-s3-demo-bucket", "key": "k"}})
    sqs.queues[BULK] = [pointer]
    summary = dispatcher.run()
    assert summary["requeued"] == 1 and summary["dead_lettered"] == 0
    assert sqs.dead == [] and sqs.deleted == [] and ses.calls == []


def test_a_parameter_validation_error_is_dead_lettered(world):
    dispatcher, ses, sqs, _, _ = world
    ses.script = [ParamValidationError(report="Invalid value for FromEmailAddress, a@b.example")]
    sqs.queues[TX] = [message(1)]
    summary = dispatcher.run()
    assert summary["dead_lettered"] == 1 and summary["requeued"] == 0 and sqs.deleted == ["r1"]
    reason = sqs.dead[0][2]["MessageAttributes"]["Reason"]["StringValue"]
    assert reason == "ParamValidationError"


def test_lambda_handler_builds_the_dispatcher_from_the_environment(monkeypatch):
    clock = Clock()
    requested, configs = [], {}
    clients = {"sesv2": FakeSes(clock), "sqs": FakeSqs(clock), "dynamodb": FakeDdb(), "s3": object()}

    def fake_client(name, *args, **kwargs):
        requested.append(name)
        configs[name] = kwargs.get("config")
        return clients[name]

    import boto3

    monkeypatch.setattr(boto3, "client", fake_client)
    for key, value in {
        "TX_QUEUE_URL": TX, "BULK_QUEUE_URL": BULK, "TX_DLQ_URL": TX_DLQ, "BULK_DLQ_URL": BULK_DLQ,
        "DEDUPE_TABLE": "example-table", "CONFIGURATION_SET": "example-set",
        "UTILIZATION": "0.5", "RATE_CAP": "3", "RUN_SECONDS": "0.05", "SEND_WORKERS": "20",
    }.items():
        monkeypatch.setenv(key, value)
    summary = dispatcher_module.lambda_handler({}, None)
    assert summary["sent"] == 0 and summary["paused"] is None
    assert summary["rate"] == 3.0  # RATE_CAP wins over 0.5 * 10
    assert {"sesv2", "sqs", "dynamodb", "s3"} <= set(requested)
    assert clients["sqs"].receives > 0
    # SES calls must never retry hidden: the dispatcher owns every retry decision.
    ses_config = configs["sesv2"]
    assert ses_config is not None
    assert ses_config.retries == {"mode": "standard", "total_max_attempts": 1}
    assert ses_config.connect_timeout == 5 and ses_config.read_timeout == 10
    assert ses_config.max_pool_connections == 20  # one connection per send worker
    # the workers also share the SQS and DynamoDB clients, so their pools are sized the same way,
    # and a stuck connection cannot hold a worker for long (default retries stay)
    for name in ("sqs", "dynamodb"):
        config = configs[name]
        assert config is not None and config.max_pool_connections == 20, name
        assert config.connect_timeout == 5 and config.read_timeout == 10, name


def test_lambda_handler_pool_size_has_a_floor_of_ten(monkeypatch):
    clock = Clock()
    configs = {}
    clients = {"sesv2": FakeSes(clock), "sqs": FakeSqs(clock), "dynamodb": FakeDdb(), "s3": object()}

    def fake_client(name, *args, **kwargs):
        configs[name] = kwargs.get("config")
        return clients[name]

    import boto3

    monkeypatch.setattr(boto3, "client", fake_client)
    for key, value in {
        "TX_QUEUE_URL": TX, "BULK_QUEUE_URL": BULK, "TX_DLQ_URL": TX_DLQ, "BULK_DLQ_URL": BULK_DLQ,
        "DEDUPE_TABLE": "example-table", "RUN_SECONDS": "0.05", "SEND_WORKERS": "2",
    }.items():
        monkeypatch.setenv(key, value)
    dispatcher_module.lambda_handler({}, None)
    assert [configs[name].max_pool_connections for name in ("sesv2", "sqs", "dynamodb")] == [10, 10, 10]


# -- concurrent sending ---------------------------------------------------------

WAIT = 5  # seconds: every blocking wait in these tests has a timeout so a regression fails instead of hanging


def addresses(*indexes):
    return ["r%d-0@example.com" % i for i in indexes]


def test_settings_send_workers_default_and_range():
    base = {"TX_QUEUE_URL": TX, "BULK_QUEUE_URL": BULK, "TX_DLQ_URL": TX_DLQ, "BULK_DLQ_URL": BULK_DLQ}
    assert Settings.from_env(base).send_workers == 10
    assert Settings.from_env(dict(base, SEND_WORKERS="1")).send_workers == 1
    assert Settings.from_env(dict(base, SEND_WORKERS="32")).send_workers == 32
    for bad in ("0", "33", "-1", "abc", "2.5", ""):
        with pytest.raises(ValueError):
            Settings.from_env(dict(base, SEND_WORKERS=bad))
    with pytest.raises(ValueError):
        Settings(TX, BULK, TX_DLQ, BULK_DLQ, send_workers=0)


def test_sends_overlap_when_there_are_several_workers(world):
    dispatcher, ses, sqs, _, _ = with_workers(world, 4, max_rate=40)  # 20/s, so one pull takes all 8
    barrier = threading.Barrier(4, timeout=WAIT)
    ses.during = barrier.wait  # a call returns only when 4 calls are in flight: sequential sending breaks the barrier
    sqs.queues[BULK] = [message(i) for i in range(8)]
    summary = dispatcher.run()
    assert summary["sent"] == 8 and len(sqs.deleted) == 8
    assert ses.max_active == 4


def test_one_worker_sends_one_call_at_a_time_in_order(world):
    dispatcher, ses, sqs, _, _ = world
    sqs.queues[BULK] = [message(i) for i in range(5)]
    dispatcher.run()
    assert ses.max_active == 1
    assert [p["Destination"]["ToAddresses"][0] for _, p in ses.calls] == addresses(*range(5))


class MainThreadOnly:
    """Records which threads touched the dispatcher's own state."""

    def __init__(self):
        self.threads = {}

    def note(self, name):
        self.threads.setdefault(name, set()).add(threading.get_ident())


def guarded_dispatcher(world, monkeypatch, tracker):
    """The world's dispatcher with every piece of its own state watched: counts, paused, quota, controller, bucket."""
    from ses_kit.send.bucket import RateController, TokenBucket

    dispatcher = world[0]

    class Guarded(Dispatcher):
        pass

    def watched(name):
        def get(self):
            tracker.note(name)
            return self.__dict__["_" + name]

        def put(self, value):
            tracker.note(name)
            self.__dict__["_" + name] = value

        return property(get, put)

    Guarded.paused, Guarded.quota_left = watched("paused"), watched("quota_left")

    class WatchedCounts(dict):
        def __getitem__(self, key):
            tracker.note("counts")
            return super().__getitem__(key)

        def __setitem__(self, key, value):
            tracker.note("counts")
            super().__setitem__(key, value)

    for owner, names in ((TokenBucket, ("try_take", "available", "seconds_until_available", "set_rate")),
                         (RateController, ("tick", "on_throttle", "set_ceiling"))):
        for name in names:
            def wrap(real=getattr(owner, name), label=owner.__name__ + "." + name):
                def wrapper(*args, **kwargs):
                    tracker.note(label)
                    return real(*args, **kwargs)

                return wrapper

            monkeypatch.setattr(owner, name, wrap())
    guarded = Guarded(dispatcher.s, dispatcher.ses, dispatcher.sqs, dispatcher.dedupe, clock=dispatcher.clock,
                      sleep=dispatcher.sleep, rng=dispatcher.rng, emit=dispatcher.emit)
    guarded.counts = WatchedCounts(guarded.counts)
    return guarded


def test_only_the_main_thread_changes_dispatcher_state(world, monkeypatch):
    with_workers(world, 4, max_rate=40)
    _, ses, sqs, ddb, _ = world
    main = threading.get_ident()
    tracker = MainThreadOnly()
    dispatcher = guarded_dispatcher(world, monkeypatch, tracker)
    ddb.items.add("id5")  # one duplicate, handled by a worker
    ses.errors = {
        addresses(1)[0]: ses_error("TooManyRequestsException", "Maximum sending rate exceeded.", 429),
        addresses(2)[0]: ses_error("ServiceUnavailable", "x", 503),
        addresses(3)[0]: ses_error("MessageRejected", "x"),
    }
    sqs.queues[BULK] = [message(i) for i in range(8)]
    dispatcher.run()
    assert {"counts", "paused", "quota_left", "TokenBucket.try_take", "RateController.on_throttle"} <= set(tracker.threads)
    assert all(threads == {main} for threads in tracker.threads.values()), tracker.threads
    assert ses.threads and main not in ses.threads


def test_the_worker_does_the_per_message_io_and_the_main_thread_does_the_releases(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    main = threading.get_ident()
    seen_in = []

    def spy(owner, name):
        real = getattr(owner, name)

        def wrapper(*args, **kwargs):
            seen_in.append((name, threading.get_ident()))
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    for name in ("delete_message", "change_message_visibility", "send_message", "receive_message"):
        spy(sqs, name)
    for name in ("mark", "seen"):
        spy(dispatcher.dedupe, name)
    ses.errors = {addresses(1)[0]: ses_error("MessageRejected", "x"), addresses(2)[0]: ses_error("ServiceUnavailable", "x", 503)}
    sqs.queues[BULK] = [message(i) for i in range(6)]
    dispatcher.run()
    on_worker = {name for name, thread in seen_in if thread != main}
    on_main = {name for name, thread in seen_in if thread == main}
    assert {"seen", "mark", "delete_message"} == on_worker  # the per-message calls of a successful send
    # queue pulls, backoff releases and dead letters stay on the main thread
    assert {"receive_message", "change_message_visibility", "send_message"} <= on_main
    assert not on_main & {"seen", "mark"}


def test_an_error_in_one_message_does_not_stop_the_others_of_its_batch(world):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    ses.errors = {
        addresses(1)[0]: ses_error("MessageRejected", "x"),  # permanent
        addresses(3)[0]: ses_error("ServiceUnavailable", "x", 503),  # transient
    }
    sqs.queues[BULK] = [message(i) for i in range(6)]
    summary = dispatcher.run()
    assert summary["sent"] == 4 and summary["dead_lettered"] == 1 and summary["requeued"] == 1
    assert sorted(sqs.deleted) == ["r0", "r1", "r2", "r4", "r5"]  # r1 is deleted after it went to the DLQ
    assert sqs.dead[0][1] == message(1)["Body"] and sqs.dead[0][0] == BULK_DLQ
    assert [h for h, _ in sqs.visibility] == ["r3"]
    assert ddb.items == {"id0", "id2", "id4", "id5"}  # sent ones are marked, failed ones are not


def test_two_throttled_messages_halve_the_rate_once(world):
    dispatcher, ses, sqs, _, _ = with_workers(world, 4, max_rate=40, run_seconds=3)  # shorter than the 5 s cooldown
    throttle = ses_error("TooManyRequestsException", "Maximum sending rate exceeded.", 429)
    ses.errors = {addresses(1)[0]: throttle, addresses(2)[0]: throttle}
    sqs.queues[BULK] = [message(i) for i in range(5)]
    summary = dispatcher.run()
    assert summary["throttled"] == 2 and summary["requeued"] == 2 and summary["sent"] == 3
    assert dispatcher.ctrl.rate == dispatcher.ctrl.ceiling * 0.5  # not a quarter
    assert dispatcher.bucket.rate == dispatcher.ctrl.rate
    assert sorted(sqs.deleted) == ["r0", "r3", "r4"]


def test_a_quota_error_in_one_message_still_finishes_the_rest_of_its_batch(world):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    ses.errors = {addresses(2)[0]: ses_error("TooManyRequestsException", "Daily message quota exceeded.", 429)}
    sqs.queues[BULK] = [message(i) for i in range(5)]
    sqs.queues[TX] = []
    summary = dispatcher.run()
    assert summary["paused"] == "pause_quota" and summary["sent"] == 4
    assert sorted(sqs.deleted) == ["r0", "r1", "r3", "r4"] and ("r2", 300) in sqs.visibility
    assert ddb.items == {"id0", "id1", "id3", "id4"}
    assert sqs.receives == 2  # nothing is pulled after the pause


def test_a_pause_holds_pulled_messages_that_never_reached_a_worker(world):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, run_seconds=0.5)
    ses.errors = {addresses(1)[0]: ses_error("TooManyRequestsException", "Daily message quota exceeded.", 429)}
    # r1 takes 50 tokens, r2 cannot be paced before the deadline, r3 is behind it
    sqs.queues[BULK] = [message(1, recipients=50), message(2, recipients=50), message(3)]
    summary = dispatcher.run()
    assert summary["paused"] == "pause_quota" and summary["sent"] == 0 and len(ses.calls) == 1
    assert ("r1", 300) in sqs.visibility
    assert ("r2", 0) in sqs.visibility  # released when the deadline hit, before the pause was known
    assert ("r3", 300) in sqs.visibility  # released after the batch was handled, and the run was paused
    assert sqs.deleted == [] and ddb.items == set()


def test_the_quota_guard_counts_messages_already_waiting_for_a_worker(world):
    dispatcher, ses, sqs, _, _ = with_workers(world, 4, max_rate=40)
    ses.quota.update({"Max24HourSend": 1000, "SentLast24Hours": 998})  # room for two more recipients
    sqs.queues[BULK] = [message(i) for i in range(3)]
    summary = dispatcher.run()
    assert summary["sent"] == 2 and summary["paused"] == "quota_guard"
    assert len(ses.calls) == 2 and ("r2", 300) in sqs.visibility


def test_a_failed_send_gives_its_quota_back(world):
    dispatcher, ses, sqs, _, _ = with_workers(world, 4, max_rate=40)
    ses.quota.update({"Max24HourSend": 1000, "SentLast24Hours": 990})
    ses.errors = {addresses(1)[0]: ses_error("ServiceUnavailable", "x", 503)}
    sqs.queues[BULK] = [message(i) for i in range(4)]
    dispatcher.run()
    assert dispatcher.quota_left == 7  # 10 - 3 sent


def test_an_unexpected_error_from_a_send_is_raised_after_the_batch_is_handled(world):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    ses.errors = {addresses(1)[0]: RuntimeError("boom")}
    sqs.queues[BULK] = [message(i) for i in range(4)]
    with pytest.raises(RuntimeError, match="boom"):
        dispatcher.run()
    # the other three really were sent, so they are marked and deleted; r1's outcome is unknown, so it is
    # left alone and reappears after its visibility timeout (a duplicate at worst, never a loss)
    assert sorted(sqs.deleted) == ["r0", "r2", "r3"] and ddb.items == {"id0", "id2", "id3"}
    assert all(handle != "r1" for handle, _ in sqs.visibility)


def test_a_failed_delete_after_a_send_still_counts_as_sent_and_the_message_stays_queued(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    real_delete = sqs.delete_message

    def delete(QueueUrl, ReceiptHandle):
        if ReceiptHandle == "r1":
            raise ses_error("ServiceUnavailable", "x", 503)
        real_delete(QueueUrl, ReceiptHandle)

    monkeypatch.setattr(sqs, "delete_message", delete)
    sqs.queues[BULK] = [message(i) for i in range(4)]
    summary = dispatcher.run()  # no exception escapes
    assert summary["sent"] == 4 and len(ses.calls) == 4
    assert sorted(sqs.deleted) == ["r0", "r2", "r3"]  # r1 was not deleted: it reappears and the dedupe table stops a resend
    assert ddb.items == {"id0", "id1", "id2", "id3"}  # r1 was marked before its delete was tried
    assert all(handle != "r1" for handle, _ in sqs.visibility)  # and it is not backed off or dead-lettered


def test_a_failed_delete_of_a_duplicate_still_counts_as_deduped(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = world
    ddb.items.add("id1")

    def delete(QueueUrl, ReceiptHandle):
        raise ses_error("ServiceUnavailable", "x", 503)

    monkeypatch.setattr(sqs, "delete_message", delete)
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["deduped"] == 1 and summary["sent"] == 0 and ses.calls == []


def test_a_message_deduped_by_the_worker_is_deleted_there_and_not_sent(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    ddb.items.update({"id1", "id3"})
    main = threading.get_ident()
    delete_threads = {}
    real_delete = sqs.delete_message

    def delete(QueueUrl, ReceiptHandle):
        delete_threads[ReceiptHandle] = threading.get_ident()
        real_delete(QueueUrl, ReceiptHandle)

    monkeypatch.setattr(sqs, "delete_message", delete)
    sqs.queues[BULK] = [message(i) for i in range(5)]
    summary = dispatcher.run()
    assert summary["deduped"] == 2 and summary["sent"] == 3 and len(ses.calls) == 3
    assert sorted(sqs.deleted) == ["r0", "r1", "r2", "r3", "r4"]
    assert delete_threads["r1"] != main and delete_threads["r3"] != main
    assert dispatcher.quota_left == 997  # the two duplicates gave their quota back
    assert addresses(1)[0] not in [p["Destination"]["ToAddresses"][0] for _, p in ses.calls]


def test_a_duplicate_does_not_give_its_tokens_back(world):
    dispatcher, ses, sqs, ddb, _ = world  # 5 per second, burst 5
    ddb.items.update({"id%d" % i for i in range(30)})
    sqs.queues[BULK] = [message(i) for i in range(30)]
    summary = dispatcher.run()
    assert summary["deduped"] == 30 and ses.calls == []
    assert 4.5 <= sqs.deleted_at[-1] - START <= 6.5  # duplicates are paced like sends: (30 - 5 burst) / 5 per second


def test_a_failing_dedupe_lookup_and_mark_do_not_stop_the_send_in_the_worker(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    failure = EndpointConnectionError(endpoint_url="https://example.com")

    def broken(_):
        raise failure

    monkeypatch.setattr(dispatcher.dedupe, "seen", broken)
    monkeypatch.setattr(dispatcher.dedupe, "mark", broken)
    sqs.queues[BULK] = [message(i) for i in range(4)]
    summary = dispatcher.run()
    assert summary["sent"] == 4 and summary["deduped"] == 0 and sorted(sqs.deleted) == ["r0", "r1", "r2", "r3"]


def test_an_unexpected_exception_from_mark_does_not_lose_the_delete_of_a_sent_message(world, monkeypatch):
    dispatcher, ses, sqs, _, _ = world

    def broken(_):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatcher.dedupe, "mark", broken)
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    assert summary["sent"] == 1 and sqs.deleted == ["r1"]


def test_a_send_error_leaves_the_message_undeleted_and_unmarked(world):
    dispatcher, ses, sqs, ddb, _ = world
    ses.errors = {addresses(1)[0]: ses_error("ServiceUnavailable", "x", 503)}
    entry = dispatcher_module._Ready("bulk", message(1), {"Destination": {"ToAddresses": addresses(1)}}, "id1", 1, 1)
    result = dispatcher._work(entry)
    assert result.outcome == "send_error" and isinstance(result.error, ClientError) and result.entry is entry
    assert sqs.deleted == [] and ddb.items == set()


def test_a_successful_work_result_says_sent_and_the_order_is_send_mark_delete(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = world
    order = []
    for owner, name, label in ((dispatcher.dedupe, "seen", "seen"), (ses, "send_email", "send"),
                               (dispatcher.dedupe, "mark", "mark"), (sqs, "delete_message", "delete")):
        def wrap(real=getattr(owner, name), label=label):
            def wrapper(*args, **kwargs):
                order.append(label)
                return real(*args, **kwargs)

            return wrapper

        monkeypatch.setattr(owner, name, wrap())
    entry = dispatcher_module._Ready("bulk", message(1), {"Destination": {"ToAddresses": addresses(1)}}, "id1", 1, 1)
    result = dispatcher._work(entry)
    assert result.outcome == "sent" and result.error is None
    assert order == ["seen", "send", "mark", "delete"]


def test_seen_mark_and_delete_of_several_messages_run_at_the_same_time(world, monkeypatch):
    dispatcher, ses, sqs, ddb, _ = with_workers(world, 4, max_rate=40)
    barriers = {name: threading.Barrier(4, timeout=WAIT) for name in ("seen", "mark", "delete")}
    in_flight = {name: 0 for name in barriers}
    peak = dict(in_flight)
    lock = threading.Lock()

    def meet(owner, method, name):
        real = getattr(owner, method)

        def wrapper(*args, **kwargs):
            with lock:
                in_flight[name] += 1
                peak[name] = max(peak[name], in_flight[name])
            try:
                barriers[name].wait()  # returns only when 4 calls are in flight: serial I/O breaks the barrier
                return real(*args, **kwargs)
            finally:
                with lock:
                    in_flight[name] -= 1

        monkeypatch.setattr(owner, method, wrapper)

    meet(dispatcher.dedupe, "seen", "seen")
    meet(dispatcher.dedupe, "mark", "mark")
    meet(sqs, "delete_message", "delete")
    sqs.queues[BULK] = [message(i) for i in range(8)]
    summary = dispatcher.run()
    assert summary["sent"] == 8 and len(sqs.deleted) == 8
    assert peak == {"seen": 4, "mark": 4, "delete": 4}
    assert not any(barrier.broken for barrier in barriers.values())


def test_a_duplicate_id_in_one_batch_is_sent_once(world):
    dispatcher, ses, sqs, _, _ = with_workers(world, 4, max_rate=40)
    twin = message(2)
    twin["Body"] = message(1)["Body"]  # same dedupe id as r1
    sqs.queues[BULK] = [message(1), twin]
    summary = dispatcher.run()
    assert summary["sent"] == 1 and summary["deduped"] == 1 and len(ses.calls) == 1
    assert sorted(sqs.deleted) == ["r1", "r2"]


class RecordingPool:
    """Stands in for ThreadPoolExecutor and records how it is used."""

    created = []

    def __init__(self, max_workers=None):
        self.max_workers = max_workers
        self.shutdowns = 0
        self.real = ThreadPoolExecutor(max_workers=max_workers)
        RecordingPool.created.append(self)

    def submit(self, *args, **kwargs):
        return self.real.submit(*args, **kwargs)

    def shutdown(self, *args, **kwargs):
        self.shutdowns += 1
        self.real.shutdown(*args, **kwargs)


@pytest.fixture
def recorded_pools(monkeypatch):
    RecordingPool.created = []
    monkeypatch.setattr(dispatcher_module, "ThreadPoolExecutor", RecordingPool)
    return RecordingPool.created


def test_one_pool_per_run_sized_by_send_workers_and_shut_down(world, recorded_pools):
    dispatcher, ses, sqs, _, _ = with_workers(world, 3)  # 5/s: 12 messages need several pulls
    sqs.queues[BULK] = [message(i) for i in range(12)]
    dispatcher.run()
    assert len(ses.calls) == 12 and sqs.receives > 2
    assert len(recorded_pools) == 1
    assert recorded_pools[0].max_workers == 3 and recorded_pools[0].shutdowns == 1


def test_the_pool_is_shut_down_when_run_raises(world, recorded_pools):
    dispatcher, ses, sqs, _, _ = with_workers(world, 2)
    ses.script = [RuntimeError("boom")]
    sqs.queues[BULK] = [message(1)]
    with pytest.raises(RuntimeError, match="boom"):
        dispatcher.run()
    assert len(recorded_pools) == 1 and recorded_pools[0].shutdowns == 1


def test_no_pool_is_left_when_the_account_cannot_be_read(world, recorded_pools):
    dispatcher, ses, sqs, _, _ = world
    ses.quota = {}
    with pytest.raises(RuntimeError, match="MaxSendRate"):
        dispatcher.run()
    assert recorded_pools == []  # the account is read before any pool is created


# -- timing diagnostics ------------------------------------------------------------------------------
def capture_emit(dispatcher):
    emitted = []
    dispatcher.emit = lambda namespace, metrics, *a, **k: emitted.append((namespace, metrics))
    return emitted


def test_timing_totals_follow_the_injected_clock(world):
    dispatcher, ses, sqs, _, clock = world
    emitted = capture_emit(dispatcher)
    sqs.queues[TX] = [message(1), message(2)]
    sqs.queues[BULK] = [message(3)]
    real_receive = sqs.receive_message
    empty_bulk_polls = []

    def slow_receive(QueueUrl, MaxNumberOfMessages=1, WaitTimeSeconds=0, **kwargs):
        clock.now += 0.1  # every receive call takes 0.1 s on the fake clock
        response = real_receive(QueueUrl, MaxNumberOfMessages, WaitTimeSeconds, **kwargs)
        if not response and WaitTimeSeconds:
            empty_bulk_polls.append(WaitTimeSeconds)  # the fake sleeps this long for an empty long poll
        return response

    sqs.receive_message = slow_receive
    ses.during = lambda: setattr(clock, "now", clock.now + 0.5)  # every send takes 0.5 s
    token_sleeps = []
    clock_sleep = clock.sleep
    dispatcher.sleep = lambda seconds: (token_sleeps.append(seconds), clock_sleep(seconds))[0]
    summary = dispatcher.run()
    assert summary["sent"] == 3
    metrics = emitted[0][1]
    assert metrics["Pulls"] == (2, "Count")  # one tx pull with two messages, one bulk pull with one
    assert metrics["PulledMessages"] == (3, "Count")
    assert metrics["ReceiveSeconds"][1] == "Seconds"
    assert metrics["ReceiveSeconds"][0] == pytest.approx(0.1 * sqs.receives + sum(empty_bulk_polls))
    assert metrics["WaitSeconds"][1] == "Seconds"
    assert metrics["WaitSeconds"][0] == pytest.approx(1.5)  # three sends, one worker, 0.5 s each
    assert metrics["TokenWaitSeconds"][1] == "Seconds"
    assert metrics["TokenWaitSeconds"][0] == pytest.approx(sum(token_sleeps))
    assert metrics["TokenWaitSeconds"][0] == 0  # three messages fit in the burst: no wait for tokens


def failure_metrics(world, monkeypatch, mark=False, delete=False, seen=False):
    dispatcher, ses, sqs, ddb, _ = world
    emitted = capture_emit(dispatcher)

    def broken(*args, **kwargs):
        raise ses_error("ServiceUnavailable", "x", 503)

    if mark:
        monkeypatch.setattr(dispatcher.dedupe, "mark", broken)
    if delete:
        monkeypatch.setattr(sqs, "delete_message", broken)
    if seen:
        ddb.items.add("id1")
    sqs.queues[BULK] = [message(1)]
    summary = dispatcher.run()
    return summary, emitted[0][1], dispatcher, sqs


def test_a_mark_failure_is_counted_and_the_message_is_still_deleted_and_sent(world, monkeypatch):
    summary, metrics, dispatcher, sqs = failure_metrics(world, monkeypatch, mark=True)
    assert summary["sent"] == 1 and sqs.deleted == ["r1"]
    assert metrics["MarkFailures"] == (1, "Count") and metrics["DeleteFailures"] == (0, "Count")
    assert dispatcher.diag["mark_failures"] == 1


def test_a_delete_failure_after_a_send_is_counted(world, monkeypatch):
    summary, metrics, _, _ = failure_metrics(world, monkeypatch, delete=True)
    assert summary["sent"] == 1
    assert metrics["DeleteFailures"] == (1, "Count") and metrics["MarkFailures"] == (0, "Count")


def test_a_delete_failure_of_a_duplicate_is_counted(world, monkeypatch):
    summary, metrics, _, _ = failure_metrics(world, monkeypatch, delete=True, seen=True)
    assert summary["deduped"] == 1
    assert metrics["DeleteFailures"] == (1, "Count")


def test_without_failures_both_counts_are_zero(world, monkeypatch):
    summary, metrics, _, _ = failure_metrics(world, monkeypatch)
    assert summary["sent"] == 1
    assert metrics["MarkFailures"] == (0, "Count") and metrics["DeleteFailures"] == (0, "Count")


def test_failure_counts_are_not_in_the_summary(world, monkeypatch):
    summary, _, _, _ = failure_metrics(world, monkeypatch, mark=True, delete=True)
    assert set(summary) == {"sent", "throttled", "dead_lettered", "deduped", "requeued", "paused", "rate"}


def test_timing_diagnostics_stay_out_of_the_summary(world):
    dispatcher, _, sqs, _, _ = world
    sqs.queues[TX] = [message(1)]
    summary = dispatcher.run()
    assert set(summary) == {"sent", "throttled", "dead_lettered", "deduped", "requeued", "paused", "rate"}


def test_timing_totals_are_zero_when_nothing_is_pulled(world):
    dispatcher, ses, sqs, _, clock = world
    emitted = capture_emit(dispatcher)
    dispatcher.s = dataclasses.replace(dispatcher.s, run_seconds=3)
    dispatcher.run()
    metrics = emitted[0][1]
    assert metrics["Pulls"][0] == 0 and metrics["PulledMessages"][0] == 0 and metrics["WaitSeconds"][0] == 0
    assert metrics["ReceiveSeconds"][0] > 0  # the empty long polls still cost time


def test_wait_time_is_counted_when_a_send_raises(world):
    dispatcher, ses, sqs, _, clock = world
    ses.script = [RuntimeError("boom")]
    ses.during = lambda: setattr(clock, "now", clock.now + 0.5)
    sqs.queues[BULK] = [message(1)]
    with pytest.raises(RuntimeError, match="boom"):
        dispatcher.run()
    assert dispatcher.diag["wait_seconds"] == pytest.approx(0.5)


def test_token_wait_counts_the_sleeps_for_tokens(world):
    dispatcher, _, sqs, _, clock = world
    emitted = capture_emit(dispatcher)
    sqs.queues[BULK] = [message(i) for i in range(30)]  # 5/s with a burst of 5: most of the run is spent waiting
    token_sleeps = []
    clock_sleep = clock.sleep
    dispatcher.sleep = lambda seconds: (token_sleeps.append(seconds), clock_sleep(seconds))[0]
    dispatcher.run()
    waited = emitted[0][1]["TokenWaitSeconds"]
    assert waited[1] == "Seconds" and waited[0] == pytest.approx(sum(token_sleeps))
    assert 4.0 <= waited[0] <= 6.5  # about (30 - 5) / 5 seconds
