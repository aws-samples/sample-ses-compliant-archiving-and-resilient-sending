# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Run deploy.sh and destroy.sh with --dry-run against a fake `aws` that never reaches the network."""
import json
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]

FAKE_AWS = """#!{python}
import json, os, sys

args = sys.argv[1:]
with open(os.environ["FAKE_AWS_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
query = args[args.index("--query") + 1] if "--query" in args else ""
if args[:2] == ["sts", "get-caller-identity"]:
    print("123456789012")
elif args[:2] == ["s3api", "head-bucket"]:
    sys.exit(255 if os.environ.get("FAKE_NO_BUCKETS") else 0)
elif args[:2] == ["cloudformation", "describe-stacks"]:
    missing = os.environ.get("FAKE_MISSING_OUTPUT", "")
    print("None" if missing and "'%s'" % missing in query else "ses-kit" if "Tags" in query else "fake-value")
elif args[:2] in (["s3", "cp"], ["cloudformation", "deploy"]):
    pass
elif args[:2] == ["mailmanager", "list-archives"]:
    name = args[args.index("--query") + 1].split("'")[1]
    mode = os.environ.get("FAKE_LIST_ARCHIVES", "")
    if mode == "pages":  # one output line per page: pages without a match print None
        print("None")
        print("archive-" + name)
        print("None")
    elif mode == "same-id-twice":
        print("archive-" + name)
        print("archive-" + name)
    elif mode == "two-pages":
        print("archive-" + name + "-one")
        print("None")
        print("archive-" + name + "-two")
    elif mode == "two-in-a-page":  # a page with two matches prints them tab separated
        print("archive-" + name + "-one\tarchive-" + name + "-two")
    elif mode == "nothing":
        print("None")
        print("None")
        print("")
    else:
        print("archive-" + name)
elif args[:2] == ["mailmanager", "get-archive"]:
    print("arn:aws:ses:ap-southeast-1:123456789012:mailmanager-archive/" + args[args.index("--archive-id") + 1])
elif args[:2] == ["mailmanager", "list-tags-for-resource"]:
    print(os.environ.get("FAKE_ARCHIVE_TAG", "None"))
elif args[:1] in (["kms"], ["dynamodb"]):
    sys.exit(255)
else:
    sys.stderr.write("fake aws: unexpected call %r\\n" % (args,))
    sys.exit(99)
"""

READ_ONLY = {
    ("sts", "get-caller-identity"), ("s3api", "head-bucket"), ("cloudformation", "describe-stacks"),
    ("mailmanager", "list-archives"), ("mailmanager", "get-archive"), ("mailmanager", "list-tags-for-resource"),
    ("kms", "describe-key"), ("dynamodb", "describe-table"),
}


@pytest.fixture
def sandbox(tmp_path):
    """A copy of the repo scripts, templates and code, and a fake aws first on PATH."""
    for name in ("scripts", "template", "src"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    aws = fake_bin / "aws"
    aws.write_text(FAKE_AWS.format(python=sys.executable))
    aws.chmod(aws.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "aws-calls.log"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("AWS_") and key not in ("FAKE_NO_BUCKETS", "FAKE_ARCHIVE_TAG", "FAKE_LIST_ARCHIVES", "FAKE_MISSING_OUTPUT")
    }
    env.update(
        PATH="%s%s%s" % (fake_bin, os.pathsep, os.environ["PATH"]), FAKE_AWS_LOG=str(log),
        AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "no-credentials"), AWS_CONFIG_FILE=str(tmp_path / "no-config"),
        AWS_EC2_METADATA_DISABLED="true",
    )

    def run(script, *args, **extra):
        process = subprocess.run(
            ["/usr/bin/env", "bash", str(tmp_path / "scripts" / script), *args], cwd=tmp_path, env=dict(env, **extra),
            capture_output=True, text=True, timeout=120, check=False)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return process, calls

    return run


def overrides(stdout, stack):
    """The Key=Value pairs given to `aws cloudformation deploy` for one stack, as a dict."""
    for line in stdout.splitlines():
        if not line.startswith("+ aws cloudformation deploy"):
            continue
        words = shlex.split(line[2:])
        if words[words.index("--stack-name") + 1] == "sampletest-" + stack:
            pairs = words[words.index("--parameter-overrides") + 1:]
            return dict(pair.split("=", 1) for pair in pairs)
    raise AssertionError("no deploy line for stack %s in:\n%s" % (stack, stdout))


def only_reads(calls):
    return all(tuple(call[:2]) in READ_ONLY for call in calls)


def test_a_partial_deploy_overrides_only_what_was_passed_and_the_derived_values(sandbox):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "archive",
                             "--suppression-scope", "TENANT", "--dry-run")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "archive") == {"NamePrefix": "sampletest", "SuppressionScope": "TENANT"}
    assert only_reads(calls)


def test_the_replica_outputs_are_derived_values_and_always_passed(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--replica-region", "ap-east-1",
                         "--only", "archive", "--dry-run")
    assert process.returncode == 0, process.stderr
    assert set(overrides(process.stdout, "archive")) == {"NamePrefix", "ReplicaBucketArn", "ReplicaKeyArn"}


def test_every_option_that_is_passed_reaches_its_stack(sandbox):
    key = "arn:aws:kms:ap-southeast-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
    process, calls = sandbox(
        "deploy.sh", "--region", "ap-southeast-1", "--brands", "BrandA,BrandB", "--identity", "example.com",
        "--retention", "ONE_YEAR", "--object-lock", "GOVERNANCE", "--object-lock-days", "30", "--timezone", "Asia/Hong_Kong",
        "--max-results", "500", "--utilization", "0.5", "--rate-cap", "3", "--alert-email", "ops@example.com",
        "--alert-topic-key", key, "--dry-run")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "archive") == {
        "NamePrefix": "sampletest", "RetentionPeriod": "ONE_YEAR", "Brands": "BrandA,BrandB",
        "SendingIdentityName": "example.com", "ObjectLockMode": "GOVERNANCE", "ObjectLockDays": "30"}
    export = overrides(process.stdout, "export")
    assert {k: export[k] for k in ("TimeZone", "MaxResults", "AlertEmail", "AlertTopicKmsKeyId")} == {
        "TimeZone": "Asia/Hong_Kong", "MaxResults": "500", "AlertEmail": "ops@example.com", "AlertTopicKmsKeyId": key}
    send = overrides(process.stdout, "send")
    assert send["Utilization"] == "0.5" and send["RateCap"] == "3" and send["AlertTopicKmsKeyId"] == key
    assert overrides(process.stdout, "events")["AlertEmail"] == "ops@example.com"
    assert only_reads(calls)


def test_a_plain_deploy_passes_no_optional_parameter_at_all(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "archive") == {"NamePrefix": "sampletest"}
    assert set(overrides(process.stdout, "export")) == {
        "NamePrefix", "CodeBucket", "CodeKey", "ArchiveSgId", "ArchiveHkId", "ExportBucketName", "KeyArn"}
    assert set(overrides(process.stdout, "send")) == {"NamePrefix", "CodeBucket", "CodeKey", "ConfigurationSet", "KeyArn"}
    assert set(overrides(process.stdout, "events")) == {
        "NamePrefix", "CodeBucket", "CodeKey", "ConfigSetSgName", "ConfigSetHkName", "KeyArn"}


def test_the_send_stack_gets_the_sg_configuration_set_so_default_mail_is_archived(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "send", "--dry-run")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "send")["ConfigurationSet"] == "<ConfigSetSgName>"


def test_the_export_stack_gets_the_archive_key(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "export", "--dry-run")
    assert overrides(process.stdout, "export")["KeyArn"] == "<KeyArn>"


def test_the_send_stack_gets_the_archive_key_for_its_table(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "send", "--dry-run")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "send")["KeyArn"] == "<KeyArn>"


def test_the_events_stack_gets_the_archive_key_for_its_log_groups(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "events", "--dry-run")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "events")["KeyArn"] == "<KeyArn>"


@pytest.mark.parametrize("stack", ["export", "send", "events"])
def test_a_missing_key_output_of_the_archive_stack_stops_the_deploy_before_the_stack(sandbox, stack):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", stack, FAKE_MISSING_OUTPUT="KeyArn")
    assert process.returncode == 2, process.stderr
    assert "output KeyArn of stack sampletest-archive" in process.stderr
    assert not [call for call in calls if call[:2] == ["cloudformation", "deploy"]]


def test_with_the_key_output_present_the_send_stack_is_deployed_with_it(sandbox):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "send")
    assert process.returncode == 0, process.stderr
    deploys = [call for call in calls if call[:2] == ["cloudformation", "deploy"]]
    assert len(deploys) == 1 and "KeyArn=fake-value" in deploys[0]


@pytest.mark.parametrize("args,message", [
    (["--brands", "BrandA,BrandB,BrandA"], "more than once"),
    (["--alert-topic-key", "alias/example"], "key ARN"),
    (["--alert-topic-key", "1234abcd-12ab-34cd-56ef-1234567890ab"], "key ARN"),
    (["--alert-topic-key", "arn:aws:kms:ap-southeast-1:123456789012:alias/example"], "key ARN"),
])
def test_bad_options_are_refused_before_anything_runs(sandbox, args, message):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", *args)
    assert process.returncode == 2 and message in process.stderr
    assert calls == []


@pytest.mark.parametrize("value", ["0", "-1", "250001", "1.5", "abc", "99999999999999999999"])
def test_max_results_must_be_between_one_and_the_service_maximum(sandbox, value):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", "--max-results", value)
    assert process.returncode == 2 and "--max-results must be an integer from 1 to 250000" in process.stderr
    assert calls == []


@pytest.mark.parametrize("value", ["1", "250000"])
def test_max_results_accepts_both_ends_of_the_range(sandbox, value):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", "--max-results", value)
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "export")["MaxResults"] == value


NEW_OPTIONS = [
    # option, value, stack, parameter
    ("--lookback-days", "7", "export", "LookbackDays"),
    ("--settle-hours", "2.5", "export", "SettleHours"),
    ("--send-workers", "16", "send", "SendWorkers"),
    ("--dispatcher-memory", "2048", "send", "DispatcherMemoryMb"),
]


@pytest.mark.parametrize("option,value,stack,parameter", NEW_OPTIONS)
def test_each_new_option_overrides_exactly_its_parameter_on_its_stack(sandbox, option, value, stack, parameter):
    plain, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run")
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", option, value)
    assert process.returncode == 0, process.stderr
    for name in ("archive", "export", "send", "events"):
        expected = dict(overrides(plain.stdout, name))
        if name == stack:
            expected[parameter] = value
        assert overrides(process.stdout, name) == expected, name
    assert only_reads(calls)


def test_all_new_options_together_reach_their_stacks(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", "--lookback-days", "30",
                         "--settle-hours", "0", "--send-workers", "1", "--dispatcher-memory", "10240")
    assert process.returncode == 0, process.stderr
    export, send = overrides(process.stdout, "export"), overrides(process.stdout, "send")
    assert (export["LookbackDays"], export["SettleHours"]) == ("30", "0")
    assert (send["SendWorkers"], send["DispatcherMemoryMb"]) == ("1", "10240")


@pytest.mark.parametrize("option,value", [
    ("--lookback-days", "1"), ("--lookback-days", "30"), ("--settle-hours", "0"), ("--settle-hours", "24"),
    ("--settle-hours", "24.0"), ("--settle-hours", "0.5"), ("--settle-hours", "23.75"),
    ("--send-workers", "1"), ("--send-workers", "32"),
    ("--dispatcher-memory", "512"), ("--dispatcher-memory", "10240"),
])
def test_new_options_accept_both_ends_of_their_range(sandbox, option, value):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", option, value)
    assert process.returncode == 0, process.stderr


@pytest.mark.parametrize("option,value,message", [
    ("--lookback-days", "0", "--lookback-days must be an integer from 1 to 30"),
    ("--lookback-days", "31", "--lookback-days must be an integer from 1 to 30"),
    ("--lookback-days", "2.5", "--lookback-days must be an integer from 1 to 30"),
    ("--lookback-days", "abc", "--lookback-days must be an integer from 1 to 30"),
    ("--lookback-days", "-1", "--lookback-days must be an integer from 1 to 30"),
    ("--settle-hours", "24.5", "--settle-hours must be a number from 0 to 24"),
    ("--settle-hours", "25", "--settle-hours must be a number from 0 to 24"),
    ("--settle-hours", "-1", "--settle-hours must be a number from 0 to 24"),
    ("--settle-hours", "abc", "--settle-hours must be a number from 0 to 24"),
    ("--settle-hours", "1.", "--settle-hours must be a number from 0 to 24"),
    ("--settle-hours", "99999999999999999999", "--settle-hours must be a number from 0 to 24"),
    ("--send-workers", "0", "--send-workers must be an integer from 1 to 32"),
    ("--send-workers", "33", "--send-workers must be an integer from 1 to 32"),
    ("--send-workers", "1.5", "--send-workers must be an integer from 1 to 32"),
    ("--send-workers", "abc", "--send-workers must be an integer from 1 to 32"),
    ("--dispatcher-memory", "511", "--dispatcher-memory must be an integer from 512 to 10240"),
    ("--dispatcher-memory", "10241", "--dispatcher-memory must be an integer from 512 to 10240"),
    ("--dispatcher-memory", "1769.5", "--dispatcher-memory must be an integer from 512 to 10240"),
    ("--dispatcher-memory", "abc", "--dispatcher-memory must be an integer from 512 to 10240"),
    ("--dispatcher-memory", "99999999999999999999", "--dispatcher-memory must be an integer from 512 to 10240"),
])
def test_new_options_reject_values_outside_their_range(sandbox, option, value, message):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", option, value)
    assert process.returncode == 2 and message in process.stderr
    assert calls == []


def test_the_help_lists_the_new_options(sandbox):
    process, _ = sandbox("deploy.sh", "--help")
    text = " ".join(process.stdout.split())
    for option in ("--lookback-days N", "--settle-hours X", "--send-workers N", "--dispatcher-memory MB"):
        assert option in text


def test_the_help_shows_the_new_stack_default_of_the_service_maximum(sandbox):
    process, _ = sandbox("deploy.sh", "--help")
    assert "(1 to 250000; new stack: 250000)" in " ".join(process.stdout.split())


@pytest.mark.parametrize("value", ["0", "0.0", "0.00", "1.5", "abc"])
def test_utilization_must_be_above_zero(sandbox, value):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", "--utilization", value)
    assert process.returncode == 2 and calls == []


def test_the_help_says_unpassed_parameters_keep_their_value(sandbox):
    process, _ = sandbox("deploy.sh", "--help")
    text = " ".join(process.stdout.split())
    assert "keeps the value the stack already has" in text and "template default" in text


def test_destroy_deletes_an_archive_only_after_the_tag_check(sandbox):
    base = ("--region", "ap-southeast-1", "--include-data", "--dry-run")
    tagged, calls = sandbox("destroy.sh", *base, FAKE_NO_BUCKETS="1", FAKE_ARCHIVE_TAG="ses-kit")
    assert tagged.returncode == 0, tagged.stderr
    assert "+ aws mailmanager delete-archive --region ap-southeast-1 --archive-id archive-sampletest-sg" in tagged.stdout
    assert "--archive-id archive-sampletest-hk" in tagged.stdout
    assert only_reads(calls)
    other, calls = sandbox("destroy.sh", *base, FAKE_NO_BUCKETS="1", FAKE_ARCHIVE_TAG="other")
    assert "delete-archive" not in other.stdout and "not tagged sample=ses-kit" in other.stdout
    assert only_reads(calls)


def test_destroy_without_include_data_never_touches_the_archives(sandbox):
    process, calls = sandbox("destroy.sh", "--region", "ap-southeast-1", "--dry-run", FAKE_NO_BUCKETS="1")
    assert process.returncode == 0 and "mailmanager" not in process.stdout
    assert not any(call[0] == "mailmanager" for call in calls)


DESTROY = ("--region", "ap-southeast-1", "--include-data", "--dry-run")


@pytest.mark.parametrize("mode", ["pages", "same-id-twice"])
def test_destroy_finds_the_archive_when_other_pages_print_none_or_the_id_repeats(sandbox, mode):
    process, calls = sandbox("destroy.sh", *DESTROY, FAKE_NO_BUCKETS="1", FAKE_ARCHIVE_TAG="ses-kit",
                             FAKE_LIST_ARCHIVES=mode)
    assert process.returncode == 0, process.stderr
    assert "+ aws mailmanager delete-archive --region ap-southeast-1 --archive-id archive-sampletest-sg\n" in process.stdout
    assert "--archive-id None" not in process.stdout
    assert only_reads(calls)


@pytest.mark.parametrize("mode", ["two-pages", "two-in-a-page"])
def test_destroy_skips_an_archive_name_that_matches_two_different_ids(sandbox, mode):
    process, calls = sandbox("destroy.sh", *DESTROY, FAKE_NO_BUCKETS="1", FAKE_ARCHIVE_TAG="ses-kit",
                             FAKE_LIST_ARCHIVES=mode)
    assert process.returncode == 0, process.stderr
    assert "delete-archive" not in process.stdout
    assert "skip archive sampletest-sg: 2 archives have this name" in process.stdout
    assert not any(call[:2] == ["mailmanager", "get-archive"] for call in calls)
    assert only_reads(calls)


def test_destroy_reports_not_found_when_every_page_prints_none(sandbox):
    process, calls = sandbox("destroy.sh", *DESTROY, FAKE_NO_BUCKETS="1", FAKE_ARCHIVE_TAG="ses-kit",
                             FAKE_LIST_ARCHIVES="nothing")
    assert process.returncode == 0, process.stderr
    assert "skip archive sampletest-sg: not found" in process.stdout and "delete-archive" not in process.stdout
    assert not any(call[:2] == ["mailmanager", "get-archive"] for call in calls)


ACCESS_LOG_STACKS = {"archive": "AccessLogBucketName", "send": "AccessLogBucketName"}


def test_the_access_log_bucket_reaches_the_archive_and_send_stacks_only(sandbox):
    plain, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run")
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", "--access-log-bucket", "amzn-s3-demo-logs")
    assert process.returncode == 0, process.stderr
    for name in ("archive", "export", "send", "events"):
        expected = dict(overrides(plain.stdout, name))
        if name in ACCESS_LOG_STACKS:
            expected["AccessLogBucketName"] = "amzn-s3-demo-logs"
        assert overrides(process.stdout, name) == expected, name
    assert only_reads(calls)


def test_the_replica_stack_logs_to_its_own_bucket_in_its_own_region(sandbox):
    args = ("deploy.sh", "--region", "ap-southeast-1", "--replica-region", "ap-east-1", "--dry-run")
    process, _ = sandbox(*args, "--access-log-bucket", "amzn-s3-demo-logs-sg", "--replica-access-log-bucket", "amzn-s3-demo-logs-hk")
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "replica") == {"NamePrefix": "sampletest", "AccessLogBucketName": "amzn-s3-demo-logs-hk"}
    assert overrides(process.stdout, "archive")["AccessLogBucketName"] == "amzn-s3-demo-logs-sg"
    assert overrides(process.stdout, "send")["AccessLogBucketName"] == "amzn-s3-demo-logs-sg"
    only_sg, _ = sandbox(*args, "--access-log-bucket", "amzn-s3-demo-logs-sg")
    assert overrides(only_sg.stdout, "replica") == {"NamePrefix": "sampletest"}


def test_a_plain_deploy_passes_no_access_log_parameter(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--replica-region", "ap-east-1", "--dry-run")
    assert "AccessLogBucketName" not in process.stdout


@pytest.mark.parametrize("option,value", [
    ("--access-log-bucket", "ab"), ("--access-log-bucket", "Amzn-S3-Demo-Logs"), ("--access-log-bucket", "amzn_s3_demo_logs"),
    ("--access-log-bucket", "arn:aws:s3:::amzn-s3-demo-logs"), ("--access-log-bucket", "amzn-s3-demo-logs/prefix"),
    ("--access-log-bucket", "-amzn-s3-demo"), ("--access-log-bucket", "a" * 64),
    ("--replica-access-log-bucket", "Amzn-S3-Demo-Logs"),
])
def test_a_bad_access_log_bucket_name_is_refused_before_anything_runs(sandbox, option, value):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--replica-region", "ap-east-1", "--dry-run", option, value)
    assert process.returncode == 2 and option + " must be a bucket name" in process.stderr
    assert calls == []


def test_the_replica_access_log_bucket_needs_a_replica_region(sandbox):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", "--replica-access-log-bucket", "amzn-s3-demo-logs")
    assert process.returncode == 2 and "--replica-access-log-bucket needs --replica-region" in process.stderr
    assert calls == []


def test_the_help_explains_the_access_log_bucket_conditions(sandbox):
    process, _ = sandbox("deploy.sh", "--help")
    text = " ".join(process.stdout.split())
    assert "--access-log-bucket NAME" in text and "--replica-access-log-bucket NAME" in text
    assert "must already exist" in text and "same Region" in text


VPC_ARGS = ("--subnet-ids", "subnet-xxxxxxxxxxxxxxxxx,subnet-yyyyyyyyyyyyyyyyy", "--security-group-ids", "sg-xxxxxxxxxxxxxxxxx")


def test_the_vpc_options_reach_only_the_stacks_that_have_functions(sandbox):
    plain, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--replica-region", "ap-east-1", "--dry-run")
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--replica-region", "ap-east-1", "--dry-run", *VPC_ARGS)
    assert process.returncode == 0, process.stderr
    for name in ("replica", "archive", "export", "send", "events"):
        expected = dict(overrides(plain.stdout, name))
        if name in ("export", "send", "events"):
            expected["SubnetIds"] = "subnet-xxxxxxxxxxxxxxxxx,subnet-yyyyyyyyyyyyyyyyy"
            expected["SecurityGroupIds"] = "sg-xxxxxxxxxxxxxxxxx"
        assert overrides(process.stdout, name) == expected, name
    assert only_reads(calls)


def test_a_plain_deploy_passes_no_vpc_parameter(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run")
    assert "SubnetIds" not in process.stdout and "SecurityGroupIds" not in process.stdout


@pytest.mark.parametrize("args", [VPC_ARGS[:2], VPC_ARGS[2:]])
def test_the_vpc_options_are_required_together(sandbox, args):
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", *args)
    assert process.returncode == 2 and "--subnet-ids and --security-group-ids must be given together" in process.stderr
    assert calls == []


@pytest.mark.parametrize("option,value", [
    ("--subnet-ids", "vpc-xxxxxxxxxxxxxxxxx"), ("--subnet-ids", "subnet-xxxxxxxx,"), ("--subnet-ids", "subnet-xxxxxxxx subnet-yyyyyyyy"),
    ("--subnet-ids", "subnet-xxxxxxxx;rm"), ("--subnet-ids", "SUBNET-XXXXXXXX"),
    ("--security-group-ids", "subnet-xxxxxxxx"), ("--security-group-ids", "sg-xxxxxxxx,,sg-yyyyyyyy"),
    ("--security-group-ids", "sg-xxxxxxxx\nsg-yyyyyyyy"),
])
def test_bad_vpc_ids_are_refused_before_anything_runs(sandbox, option, value):
    other = ("--security-group-ids", "sg-xxxxxxxxxxxxxxxxx") if option == "--subnet-ids" else ("--subnet-ids", "subnet-xxxxxxxxxxxxxxxxx")
    process, calls = sandbox("deploy.sh", "--region", "ap-southeast-1", "--dry-run", option, value, *other)
    assert process.returncode == 2 and option + " must be a comma-separated list of" in process.stderr
    assert calls == []


def test_the_vpc_options_are_not_used_for_the_replica_or_archive_only_deploys(sandbox):
    process, _ = sandbox("deploy.sh", "--region", "ap-southeast-1", "--only", "archive", "--dry-run", *VPC_ARGS)
    assert process.returncode == 0, process.stderr
    assert overrides(process.stdout, "archive") == {"NamePrefix": "sampletest"}


def test_the_help_lists_the_vpc_options(sandbox):
    process, _ = sandbox("deploy.sh", "--help")
    text = " ".join(process.stdout.split())
    assert "--subnet-ids A,B" in text and "--security-group-ids A,B" in text and "together" in text
