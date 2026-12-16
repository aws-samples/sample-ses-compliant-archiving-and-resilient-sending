# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline checks on the CloudFormation templates and the deploy script that feeds them."""
import importlib
import pathlib
import re

import pytest
from cfnlint.decode import cfn_yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
TEMPLATES = sorted((ROOT / "template").glob("*.yaml"))
TAGGABLE = {
    "AWS::KMS::Key", "AWS::S3::Bucket", "AWS::DynamoDB::Table", "AWS::SNS::Topic", "AWS::SQS::Queue",
    "AWS::Lambda::Function", "AWS::IAM::Role", "AWS::SES::MailManagerArchive", "AWS::SES::ConfigurationSet",
    "AWS::SES::Tenant",
}


def load(path):
    template = cfn_yaml.load(str(path))
    return template[0] if isinstance(template, tuple) else template


def resources(template):
    for name, body in template["Resources"].items():
        if name.startswith("Fn::ForEach::"):
            inner = body[2]
            for inner_name, inner_body in inner.items():
                yield inner_name, inner_body
        else:
            yield name, body


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_every_taggable_resource_carries_the_sample_tag(path):
    for name, body in resources(load(path)):
        if body["Type"] not in TAGGABLE:
            continue
        tags = body.get("Properties", {}).get("Tags", [])
        assert {"Key": "sample", "Value": "ses-kit"} in [dict(t) for t in tags], "%s lacks the sample tag" % name


# Wildcard actions that are documented: the key policy root statement, the data key family, and the two families of the
# CloudWatch Logs key statement (https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/encrypt-log-data-kms.html).
DOCUMENTED_WILDCARD_ACTIONS = {"kms:*", "kms:GenerateDataKey*", "kms:ReEncrypt*", "kms:Describe*"}


def as_list(value):
    return [value] if isinstance(value, str) else list(value or [])


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_no_allow_statement_grants_everyone_or_every_action(path):
    for node in walk(load(path)):
        if node.get("Effect") != "Allow":
            continue
        principal = node.get("Principal")
        assert principal != "*"
        assert not (isinstance(principal, dict) and "*" in as_list(principal.get("AWS"))), "Allow to AWS: *"
        for action in as_list(node.get("Action")):
            assert "*" not in action or action in DOCUMENTED_WILDCARD_ACTIONS, "undocumented wildcard %s" % action


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_lambda_functions_use_one_runtime_and_a_log_group(path):
    for name, body in resources(load(path)):
        if body["Type"] != "AWS::Lambda::Function":
            continue
        props = body["Properties"]
        assert props["Runtime"] == "python3.13", name
        assert "LoggingConfig" in props, name


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_every_lambda_handler_exists_in_the_package(path):
    for name, body in resources(load(path)):
        if body["Type"] != "AWS::Lambda::Function":
            continue
        module, _, function = body["Properties"]["Handler"].rpartition(".")
        assert callable(getattr(importlib.import_module(module), function)), name


def test_deploy_script_supplies_every_parameter_that_has_no_default():
    script = (ROOT / "scripts" / "deploy.sh").read_text()
    for path in TEMPLATES:
        for name, spec in load(path)["Parameters"].items():
            if "Default" not in spec:
                assert '"%s=' % name in script, "%s of %s is never passed by deploy.sh" % (name, path.name)


def test_deploy_script_passes_only_parameters_that_exist_in_a_template():
    script = (ROOT / "scripts" / "deploy.sh").read_text()
    passed = set(re.findall(r'"([A-Z][A-Za-z0-9]+)=[$]', script)) - {"LocationConstraint"}  # an S3 create-bucket argument
    known = {name for path in TEMPLATES for name in load(path)["Parameters"]}
    assert passed, "no parameters found in deploy.sh"
    assert passed <= known, "deploy.sh passes unknown parameters: %s" % sorted(passed - known)
    assert "AlertTopicKmsKeyId" in passed


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_stateful_resources_are_retained_on_delete_and_replace(path):
    kept = {"AWS::KMS::Key", "AWS::S3::Bucket", "AWS::DynamoDB::Table", "AWS::SES::MailManagerArchive"}
    for name, body in resources(load(path)):
        if name == "DedupeTable":
            continue  # a TTL cache of message ids with an unnamed table: nothing to preserve, a loss only risks a duplicate
        if body["Type"] in kept:
            assert body.get("DeletionPolicy") == "Retain", "%s in %s" % (name, path.name)
            assert body.get("UpdateReplacePolicy") == "Retain", "%s in %s" % (name, path.name)


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_buckets_block_public_access_and_deny_insecure_transport(path):
    template = load(path)
    all_resources = dict(resources(template))
    policies = [b for b in all_resources.values() if b["Type"] == "AWS::S3::BucketPolicy"]
    for name, body in all_resources.items():
        if body["Type"] != "AWS::S3::Bucket":
            continue
        block = body["Properties"].get("PublicAccessBlockConfiguration", {})
        for flag in ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets"):
            assert block.get(flag) is True, "%s lacks %s" % (name, flag)
        denies = [
            statement
            for policy in policies if policy["Properties"]["Bucket"] == {"Ref": name}
            for statement in policy["Properties"]["PolicyDocument"]["Statement"]
            if statement["Effect"] == "Deny" and statement.get("Condition", {}).get("Bool", {}).get("aws:SecureTransport") == "false"
        ]
        assert denies, "%s has no insecure-transport deny in %s" % (name, path.name)


@pytest.mark.parametrize("path", [ROOT / "template" / "archive.yaml", ROOT / "template" / "replica.yaml"], ids=lambda p: p.name)
def test_object_lock_is_conditional_and_off_by_default(path):
    template = load(path)
    assert template["Parameters"]["ObjectLockMode"]["Default"] == "NONE"
    locked = 0
    for name, body in resources(template):
        if body["Type"] != "AWS::S3::Bucket":
            continue
        for key in ("ObjectLockEnabled", "ObjectLockConfiguration"):
            if key in body["Properties"]:
                locked += 1
                value = body["Properties"][key]
                assert isinstance(value, dict) and value["Fn::If"][0] in template["Conditions"], "%s.%s" % (name, key)
                assert value["Fn::If"][0] == "LockOn"
    assert locked == 2


def functions_with_handler(fragment):
    found = [
        body["Properties"]
        for path in TEMPLATES
        for _, body in resources(load(path))
        if body["Type"] == "AWS::Lambda::Function" and fragment in body["Properties"]["Handler"]
    ]
    assert len(found) == 1
    return found[0]


@pytest.mark.parametrize("fragment", ["export.exporter", "send.dispatcher"])
def test_single_flight_functions_have_reserved_concurrency_one(fragment):
    assert functions_with_handler(fragment)["ReservedConcurrentExecutions"] == 1


def test_dispatcher_timeout_leaves_room_after_the_run_and_queues_outlive_it():
    props = functions_with_handler("send.dispatcher")
    run_seconds = int(props["Environment"]["Variables"]["RUN_SECONDS"])
    assert props["Timeout"] > run_seconds + 10
    queues = [b for _, b in resources(load(ROOT / "template" / "send.yaml")) if b["Type"] == "AWS::SQS::Queue"]
    redriven = [q for q in queues if "RedrivePolicy" in q["Properties"]]
    assert len(redriven) == 2
    for queue in redriven:
        assert queue["Properties"]["VisibilityTimeout"] > props["Timeout"]


def test_send_workers_parameter_feeds_the_dispatcher_and_matches_the_code_limits():
    from ses_kit.send.dispatcher import MAX_SEND_WORKERS, Settings

    template = load(SEND)
    parameter = template["Parameters"]["SendWorkers"]
    assert parameter["Type"] == "Number" and parameter["Default"] == 10
    assert parameter["MinValue"] == 1 and parameter["MaxValue"] == MAX_SEND_WORKERS == 32
    variables = functions_with_handler("send.dispatcher")["Environment"]["Variables"]
    assert variables["SEND_WORKERS"] == {"Ref": "SendWorkers"}
    assert Settings.from_env({**{k: "x" for k in ("TX_QUEUE_URL", "BULK_QUEUE_URL", "TX_DLQ_URL", "BULK_DLQ_URL")}}).send_workers == parameter["Default"]


def test_the_dispatcher_memory_parameter_sets_its_cpu_and_defaults_to_one_vcpu():
    template = load(SEND)
    parameter = template["Parameters"]["DispatcherMemoryMb"]
    assert parameter["Type"] == "Number" and parameter["Default"] == 1769
    assert parameter["MinValue"] == 512 and parameter["MaxValue"] == 10240
    text = " ".join(parameter["Description"].split())
    assert "CPU scales with memory" in text and "1769 MB is one full vCPU" in text
    assert functions_with_handler("send.dispatcher")["MemorySize"] == {"Ref": "DispatcherMemoryMb"}


def emitted_by_the_code():
    source = {p.name: p.read_text() for p in (ROOT / "src" / "ses_kit").rglob("*.py")}
    return source["exporter.py"], source["dispatcher.py"]


def test_alarms_use_only_known_metrics_and_the_code_emits_the_custom_ones():
    allowed = {
        ("AWS/Lambda", "Errors"), ("AWS/SQS", "ApproximateAgeOfOldestMessage"),
        ("AWS/SQS", "ApproximateNumberOfMessagesVisible"), ("SesKit/Export", "DaysBehind"), ("SesKit/Send", "Paused"),
        ("SesKit/Send", "DeleteFailures"),
    }
    exporter, dispatcher = emitted_by_the_code()
    assert 'emit("SesKit/Export", {"DaysBehind"' in exporter and '{"Archive": cfg.name}' in exporter
    assert 'NAMESPACE = "SesKit/Send"' in dispatcher and 'metrics["Paused"]' in dispatcher
    assert 'metrics["DeleteFailures"]' in dispatcher and 'metrics["MarkFailures"]' in dispatcher
    archive_names = {"sg", "hk"}
    seen = set()
    for path in TEMPLATES:
        for name, body in resources(load(path)):
            if body["Type"] != "AWS::CloudWatch::Alarm":
                continue
            props = body["Properties"]
            metric = (props["Namespace"], props["MetricName"])
            assert metric in allowed, "%s uses %s" % (name, metric)
            seen.add(metric)
            dims = {d["Name"]: d["Value"] for d in props.get("Dimensions", [])}
            if metric == ("SesKit/Export", "DaysBehind"):
                assert set(dims) == {"Archive"} and dims["Archive"] in archive_names, name
                assert '"name":"%s"' % dims["Archive"] in str(load(ROOT / "template" / "export.yaml")["Resources"]["Function"])
            if metric in (("SesKit/Send", "Paused"), ("SesKit/Send", "DeleteFailures")):
                assert dims == {}, name
    assert ("SesKit/Export", "DaysBehind") in seen and ("SesKit/Send", "Paused") in seen
    assert ("SesKit/Send", "DeleteFailures") in seen


def test_no_template_uses_the_aws_managed_sns_key():
    for path in TEMPLATES:
        assert "alias/aws/sns" not in path.read_text(), path.name


@pytest.mark.parametrize("name", ["events.yaml", "export.yaml", "send.yaml"])
def test_alert_topic_encryption_is_an_optional_customer_managed_key(name):
    template = load(ROOT / "template" / name)
    param = template["Parameters"]["AlertTopicKmsKeyId"]
    assert param["Default"] == "" and param["Type"] == "String"
    assert "HasTopicKey" in template["Conditions"]
    key = template["Resources"]["AlertTopic"]["Properties"]["KmsMasterKeyId"]
    assert key == {"Fn::If": ["HasTopicKey", {"Ref": "AlertTopicKmsKeyId"}, {"Ref": "AWS::NoValue"}]}


# --- final review fixes ------------------------------------------------------------------------------

ARCHIVE = ROOT / "template" / "archive.yaml"
EXPORT = ROOT / "template" / "export.yaml"
SEND = ROOT / "template" / "send.yaml"
EVENTS = ROOT / "template" / "events.yaml"


def statements(template):
    return [node for node in walk(template) if "Effect" in node and ("Action" in node or "Principal" in node)]


def service_statements(template, service="ses.amazonaws.com"):
    return [
        node for node in statements(template)
        if isinstance(node.get("Principal"), dict) and node["Principal"].get("Service") == service
    ]


def test_ses_service_statements_in_the_archive_template_carry_no_source_conditions():
    # Documented exception: archiving does not support aws:SourceArn, aws:SourceAccount, aws:SourceOrgID or
    # aws:SourceOrgPaths (https://docs.aws.amazon.com/ses/latest/dg/eb-policies.html).
    template = load(ARCHIVE)
    found = service_statements(template)
    assert len(found) == 3, "the export bucket policy has two and the key policy has one"
    for node in found:
        assert "Condition" not in node, node.get("Sid")
    assert ARCHIVE.read_text().count("eb-policies.html") >= 2, "the template must cite the documentation page"


def test_the_archive_key_policy_follows_the_documented_two_statements_plus_root():
    key = dict(resources(load(ARCHIVE)))["ArchiveKey"]["Properties"]["KeyPolicy"]["Statement"]
    by_sid = {node["Sid"]: node for node in key}
    service = by_sid["AllowSesToUseTheKey"]
    assert service["Principal"] == {"Service": "ses.amazonaws.com"}
    assert sorted(service["Action"]) == ["kms:Decrypt", "kms:DescribeKey", "kms:GenerateDataKey*"]
    assert "Condition" not in service
    root = by_sid["AccountAdministration"]
    assert root["Action"] == "kms:*"
    via = by_sid["AllowAccountIdentitiesToUseTheKeyThroughSes"]
    assert sorted(via["Action"]) == ["kms:Decrypt", "kms:DescribeKey", "kms:GenerateDataKey*"]
    assert via["Principal"]["AWS"] == {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"}
    assert via["Condition"] == {"StringEquals": {"kms:ViaService": {"Fn::Sub": "ses.${AWS::Region}.amazonaws.com"}}}


def test_the_export_bucket_policy_has_exactly_the_documented_ses_statements():
    policy = dict(resources(load(ARCHIVE)))["ExportBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    allowed = {node["Sid"]: node for node in policy if node["Effect"] == "Allow"}
    assert sorted(allowed["AllowMailManagerExportList"]["Action"]) == ["s3:GetBucketLocation", "s3:ListBucket"]
    assert sorted(allowed["AllowMailManagerExportObjects"]["Action"]) == [
        "s3:GetObject", "s3:PutObject", "s3:PutObjectAcl", "s3:PutObjectTagging"]


def role_policy_statements(template, role_name):
    """The statements of every managed policy attached to a role; a role carries no inline Policies."""
    all_resources = dict(resources(template))
    properties = all_resources[role_name]["Properties"]
    assert "Policies" not in properties, "%s has an inline policy" % role_name
    statements_found = []
    for entry in properties["ManagedPolicyArns"]:
        if isinstance(entry, dict) and "Ref" in entry and all_resources[entry["Ref"]]["Type"] == "AWS::IAM::ManagedPolicy":
            statements_found.extend(all_resources[entry["Ref"]]["Properties"]["PolicyDocument"]["Statement"])
    assert statements_found, role_name
    return statements_found


def role_actions(template, function_name):
    """Every action granted by the managed policies of the role of one Lambda function."""
    all_resources = dict(resources(template))
    role_name = all_resources[function_name]["Properties"]["Role"]["Fn::GetAtt"][0]
    actions = set()
    for node in walk(role_policy_statements(template, role_name)):
        if node.get("Effect") == "Allow":
            actions.update(as_list(node["Action"]))
    return actions


def test_the_exporter_role_has_the_documented_s3_and_key_actions_and_the_export_calls():
    template = load(EXPORT)
    assert template["Parameters"]["KeyArn"]["Type"] == "String" and "Default" not in template["Parameters"]["KeyArn"]
    actions = role_actions(template, "Function")
    assert {
        "s3:ListBucket", "s3:GetBucketLocation", "s3:PutObject", "s3:PutObjectAcl", "s3:PutObjectTagging",
        "s3:GetObject", "kms:GenerateDataKey", "kms:Decrypt", "kms:DescribeKey",
    } <= actions
    policy = role_policy_statements(template, "FunctionRole")
    by_action = {a: node for node in policy if isinstance(node, dict) and "Action" in node for a in as_list(node["Action"])}
    assert by_action["s3:ListBucket"]["Resource"] == {"Fn::Sub": "arn:${AWS::Partition}:s3:::${ExportBucketName}"}
    assert by_action["s3:PutObject"]["Resource"] == {"Fn::Sub": "arn:${AWS::Partition}:s3:::${ExportBucketName}/*"}
    assert by_action["kms:DescribeKey"]["Resource"] == {"Ref": "KeyArn"}
    archive_arns = [
        {"Fn::Sub": "arn:${AWS::Partition}:ses:${AWS::Region}:${AWS::AccountId}:mailmanager-archive/${ArchiveSgId}"},
        {"Fn::Sub": "arn:${AWS::Partition}:ses:${AWS::Region}:${AWS::AccountId}:mailmanager-archive/${ArchiveHkId}"},
    ]
    for action in ("ses:StartArchiveExport", "ses:GetArchiveExport"):
        assert by_action[action]["Resource"] == archive_arns, "%s must name exactly the two archives, never *" % action
    granting = [n for n in policy if isinstance(n, dict) and {"ses:StartArchiveExport", "ses:GetArchiveExport"} & set(as_list(n.get("Action")))]
    assert len(granting) == 1, "one statement grants the two export actions, so no second statement can widen them"


# What each function calls, written by hand from the code (an action the code uses but the role lacks fails at run time).
EXPECTED_ACTIONS = {
    (EXPORT, "Function"): {
        "dynamodb:GetItem", "dynamodb:PutItem", "sns:Publish", "ses:StartArchiveExport", "ses:GetArchiveExport",
        "s3:ListBucket", "s3:GetBucketLocation", "s3:PutObject", "s3:PutObjectAcl", "s3:PutObjectTagging", "s3:GetObject",
        "kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey",
    },
    (SEND, "Function"): {
        "ses:GetAccount", "ses:SendEmail", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility",
        "sqs:SendMessage", "dynamodb:GetItem", "dynamodb:PutItem", "s3:GetObject",
        "kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey",
    },
    (EVENTS, "AlertFunction"): {"sns:Publish"},
    (EVENTS, "DigestFunction"): {"ses:ListSuppressedDestinations", "sns:Publish"},
}


@pytest.mark.parametrize("path,function", sorted(EXPECTED_ACTIONS), ids=lambda v: v.name if hasattr(v, "name") else v)
def test_each_function_role_grants_the_actions_its_code_uses(path, function):
    granted = role_actions(load(path), function)
    missing = EXPECTED_ACTIONS[(path, function)] - granted
    assert not missing, "role of %s lacks %s" % (function, sorted(missing))


def test_the_dispatcher_role_does_not_carry_unused_queue_attribute_access():
    assert "sqs:GetQueueAttributes" not in role_actions(load(SEND), "Function")
    assert "GetQueueAttributes" not in (ROOT / "src" / "ses_kit" / "send" / "dispatcher.py").read_text()


def handler_source(properties):
    module = properties["Handler"].rpartition(".")[0]
    return (ROOT / "src" / (module.replace(".", "/") + ".py")).read_text()


def all_functions():
    for path in TEMPLATES:
        for name, body in resources(load(path)):
            if body["Type"] == "AWS::Lambda::Function":
                yield pytest.param(body["Properties"], id="%s:%s" % (path.name, name))


@pytest.mark.parametrize("properties", list(all_functions()))
def test_template_environment_and_handler_code_agree(properties):
    source = handler_source(properties)
    template_vars = set(properties.get("Environment", {}).get("Variables", {}))
    read = set(re.findall(r'(?:environ|env)(?:\.get\(|\[)\s*"([A-Z][A-Z0-9_]*)"', source))
    required = set(re.findall(r'(?:environ|env)\[\s*"([A-Z][A-Z0-9_]*)"\s*\]', source))
    assert template_vars <= read, "set in the template but never read: %s" % sorted(template_vars - read)
    assert required <= template_vars, "required by the code but not set in the template: %s" % sorted(required - template_vars)


def test_the_archives_string_parses_with_the_exporter_parser():
    from ses_kit.export.exporter import parse_archives

    variables = dict(resources(load(EXPORT)))["Function"]["Properties"]["Environment"]["Variables"]
    raw = variables["ARCHIVES"]["Fn::Sub"]
    values = {"ArchiveSgId": "sg-archive-id", "ArchiveHkId": "hk-archive-id", "ExportBucketName": "amzn-s3-demo-export-bucket"}
    filled = re.sub(r"\$\{(\w+)\}", lambda m: values[m.group(1)], raw)
    archives = parse_archives(filled)
    assert [(a.name, a.archive_id, a.bucket, a.prefix) for a in archives] == [
        ("sg", "sg-archive-id", "amzn-s3-demo-export-bucket", "sg-customers"),
        ("hk", "hk-archive-id", "amzn-s3-demo-export-bucket", "hk-customers"),
    ]


def test_settle_hours_is_a_bounded_parameter_wired_to_the_exporter():
    template = load(EXPORT)
    param = template["Parameters"]["SettleHours"]
    assert (param["Type"], param["Default"], param["MinValue"], param["MaxValue"]) == ("Number", 2, 0, 24)
    variables = dict(resources(template))["Function"]["Properties"]["Environment"]["Variables"]
    assert variables["SETTLE_HOURS"] == {"Ref": "SettleHours"}


def test_max_results_is_bounded_by_the_measured_service_limit_and_defaults_agree():
    template = load(EXPORT)
    param = template["Parameters"]["MaxResults"]
    assert (param["Default"], param["MinValue"], param["MaxValue"]) == (250000, 1, 250000)
    text = " ".join(param["Description"].split())
    assert "measured on one run in 2026-12" in text and "250000" in text
    assert "Too many messages match the search filter" in text and "MaxResults + 1" in text
    for name in ("exporter.py", "backfill.py"):
        source = next(p for p in (ROOT / "src" / "ses_kit" / "export").glob(name)).read_text()
        assert "50000" not in source.replace("250000", ""), name
        assert str(param["Default"]) in source, name


def test_payloads_outlive_the_queue_retention():
    template = load(SEND)
    all_resources = dict(resources(template))
    rule = all_resources["PayloadBucket"]["Properties"]["LifecycleConfiguration"]["Rules"][0]
    retention_days = max(
        all_resources[name]["Properties"]["MessageRetentionPeriod"] for name in ("TransactionalQueue", "BulkQueue")
    ) / 86400
    assert retention_days == 14 and rule["ExpirationInDays"] == 15


def test_the_send_stack_configuration_set_is_optional_and_explains_the_archive_default():
    param = load(SEND)["Parameters"]["ConfigurationSet"]
    assert param["Default"] == ""
    assert "so they are archived" in " ".join(param["Description"].split())


def test_replication_reads_the_lock_state_only_when_object_lock_is_on():
    conditional = [
        node for node in walk(role_policy_statements(load(ARCHIVE), "ReplicationRole")) if isinstance(node, dict) and "Fn::If" in node and node["Fn::If"][0] == "LockOn"
    ]
    assert len(conditional) == 1
    statement = conditional[0]["Fn::If"][1]
    assert sorted(statement["Action"]) == ["s3:GetObjectLegalHold", "s3:GetObjectRetention"]
    assert conditional[0]["Fn::If"][2] == {"Ref": "AWS::NoValue"}


@pytest.mark.parametrize("name", ["events.yaml", "export.yaml", "send.yaml"])
def test_the_alert_topic_key_parameter_accepts_only_a_key_arn_or_nothing(name):
    pattern = re.compile(load(ROOT / "template" / name)["Parameters"]["AlertTopicKmsKeyId"]["AllowedPattern"])
    assert pattern.fullmatch("")
    assert pattern.fullmatch("arn:aws:kms:ap-southeast-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab")
    assert pattern.fullmatch("arn:aws:kms:ap-southeast-1:123456789012:key/mrk-0123456789abcdef0123456789abcdef")
    for bad in ("alias/example", "alias/aws/sns", "1234abcd-12ab-34cd-56ef-1234567890ab",
                "arn:aws:kms:ap-southeast-1:123456789012:alias/example"):
        assert not pattern.fullmatch(bad), bad


@pytest.mark.parametrize("path,roles", [(EXPORT, ["FunctionRole"]), (EVENTS, ["AlertRole", "DigestRole"])])
def test_roles_that_publish_get_key_access_only_when_the_topic_is_encrypted(path, roles):
    all_resources = dict(resources(load(path)))
    for role in roles:
        conditional = [
            node for node in walk(role_policy_statements(load(path), role)) if isinstance(node, dict) and node.get("Fn::If", [None])[0] == "HasTopicKey"
        ]
        assert len(conditional) == 1, role
        _, statement, otherwise = conditional[0]["Fn::If"]
        assert sorted(statement["Action"]) == ["kms:Decrypt", "kms:GenerateDataKey"]
        assert statement["Resource"] == {"Ref": "AlertTopicKmsKeyId"} and otherwise == {"Ref": "AWS::NoValue"}


@pytest.mark.parametrize("name", ["events.yaml", "export.yaml", "send.yaml"])
def test_the_key_parameter_text_names_only_cloudwatch(name):
    text = " ".join(load(ROOT / "template" / name)["Parameters"]["AlertTopicKmsKeyId"]["Description"].split())
    assert "cloudwatch.amazonaws.com" in text and "events.amazonaws.com" not in text.replace("EventBridge does not publish", "")
    assert "EventBridge does not publish" in text


def test_the_utilization_pattern_rejects_zero_and_accepts_real_shares():
    pattern = re.compile(load(SEND)["Parameters"]["Utilization"]["AllowedPattern"])
    for good in ("0.8", "0.05", "0.50", "1", "1.0", "1.00", "0.0001"):
        assert pattern.fullmatch(good), good
    for bad in ("0", "0.0", "0.00", "1.5", "2", ".5", "abc", ""):
        assert not pattern.fullmatch(bad), bad


def test_texts_say_enqueue_not_every_system_that_sends():
    for path in (SEND, ROOT / "src" / "ses_kit" / "send" / "dispatcher.py"):
        assert "every system that sends mail" not in path.read_text(), path.name
        assert "every system that calls enqueue()" in path.read_text(), path.name


# --- settings that static scanners ask for -----------------------------------------------------------

def queues_of_the_send_stack():
    found = {n: b for n, b in resources(load(SEND)) if b["Type"] == "AWS::SQS::Queue"}
    assert len(found) == 5, "two message queues, their two dead-letter queues and the function dead-letter queue"
    return found


def test_every_queue_is_encrypted_with_the_aws_managed_sqs_key_and_sqs_managed_sse_is_switched_off():
    for name, body in queues_of_the_send_stack().items():
        props = body["Properties"]
        assert props["KmsMasterKeyId"] == "alias/aws/sqs", name
        assert props["SqsManagedSseEnabled"] is False, "%s: SQS owned keys and a KMS key are two ways, say which" % name
        assert "KmsDataKeyReusePeriodSeconds" not in props, name


def test_the_dispatcher_role_has_no_kms_statement_for_the_queues_only_for_the_archive_key():
    # The key policy of the AWS managed key allows every principal of the account through SQS.
    statements_of_role = [
        node for node in walk(role_policy_statements(load(SEND), "FunctionRole")) if node.get("Effect") == "Allow"
    ]
    for node in statements_of_role:
        for action in as_list(node["Action"]):
            if action.startswith("kms:"):
                assert node["Resource"] == {"Ref": "KeyArn"}, "a kms statement for something other than the archive key"


def test_the_payload_bucket_is_versioned_and_old_versions_and_markers_do_not_pile_up():
    props = dict(resources(load(SEND)))["PayloadBucket"]["Properties"]
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    rules = {rule["Id"]: rule for rule in props["LifecycleConfiguration"]["Rules"]}
    expire = props["LifecycleConfiguration"]["Rules"][0]
    assert expire["Id"] == "expire-payloads" and expire["ExpirationInDays"] == 15 and expire["Prefix"] == "payloads/"
    assert expire["NoncurrentVersionExpiration"] == {"NoncurrentDays": 1}
    markers = [r for r in rules.values() if r.get("ExpiredObjectDeleteMarker") is True]
    assert len(markers) == 1, "one rule removes delete markers that no version is behind"
    for rule in rules.values():
        assert rule["Status"] == "Enabled"
        assert rule.get("NoncurrentVersionExpiration", {}).get("NoncurrentDays") == 1, rule["Id"]
    # S3 refuses a rule that sets both a number of days and ExpiredObjectDeleteMarker.
    assert "ExpirationInDays" not in markers[0]


def test_the_dedupe_table_has_point_in_time_recovery():
    props = dict(resources(load(SEND)))["DedupeTable"]["Properties"]
    assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}


@pytest.mark.parametrize("path,table", [(EXPORT, "StateTable"), (SEND, "DedupeTable")])
def test_both_tables_are_encrypted_with_the_archive_key(path, table):
    template = load(path)
    key = template["Parameters"]["KeyArn"]
    assert key["Type"] == "String" and "Default" not in key
    sse = dict(resources(template))[table]["Properties"]["SSESpecification"]
    assert sse == {"SSEEnabled": True, "SSEType": "KMS", "KMSMasterKeyId": {"Ref": "KeyArn"}}


def test_the_dispatcher_role_can_use_the_archive_key_for_the_dedupe_table():
    template = load(SEND)
    policy = role_policy_statements(template, "FunctionRole")
    # The statement for the encrypted log group carries a ViaService condition and is tested in test_template_hardening.
    granted = [node for node in policy if "kms:Decrypt" in as_list(node["Action"]) and "Condition" not in node]
    assert len(granted) == 1
    assert sorted(granted[0]["Action"]) == ["kms:Decrypt", "kms:DescribeKey", "kms:GenerateDataKey"]
    assert granted[0]["Resource"] == {"Ref": "KeyArn"} and granted[0]["Effect"] == "Allow"
    assert {"kms:GenerateDataKey", "kms:Decrypt", "kms:DescribeKey"} <= role_actions(template, "Function")


# --- optional S3 server access logging -----------------------------------------------------------------

LOGGED = [(ARCHIVE, "ExportBucket", "export-bucket"), (ROOT / "template" / "replica.yaml", "ReplicaBucket", "replica-bucket"),
          (SEND, "PayloadBucket", "payload-bucket")]


@pytest.mark.parametrize("path,bucket,purpose", LOGGED, ids=lambda v: v.name if hasattr(v, "name") else v)
def test_each_bucket_logs_to_an_existing_bucket_only_when_one_is_named(path, bucket, purpose):
    template = load(path)
    param = template["Parameters"]["AccessLogBucketName"]
    assert param["Type"] == "String" and param["Default"] == ""
    assert template["Conditions"]["HasAccessLog"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": "AccessLogBucketName"}, ""]}]}
    logging = dict(resources(template))[bucket]["Properties"]["LoggingConfiguration"]
    assert logging == {"Fn::If": [
        "HasAccessLog",
        {"DestinationBucketName": {"Ref": "AccessLogBucketName"},
         "LogFilePrefix": {"Fn::Sub": "${AWS::StackName}/%s/" % purpose}},
        {"Ref": "AWS::NoValue"},
    ]}


@pytest.mark.parametrize("path", [p for p, _, _ in LOGGED], ids=lambda p: p.name)
def test_the_access_log_bucket_parameter_accepts_a_bucket_name_or_nothing(path):
    pattern = re.compile(load(path)["Parameters"]["AccessLogBucketName"]["AllowedPattern"])
    for good in ("", "amzn-s3-demo-logs", "amzn-s3-demo.logs.1", "abc", "a" * 63, "1amzn-s3-demo-logs9"):
        assert pattern.fullmatch(good), good
    for bad in ("ab", "a" * 64, "Amzn-S3-Demo-Logs", "amzn_s3_demo_logs", "-amzn-s3-demo", "amzn-s3-demo-", ".amzn-s3-demo", "amzn-s3-demo/", "amzn-s3-demo/prefix",
                "arn:aws:s3:::amzn-s3-demo-logs", "amzn-s3-demo logs", "amzn-s3-demo-logs\n"):
        assert not pattern.fullmatch(bad), repr(bad)


def test_no_template_creates_a_log_bucket():
    for path in TEMPLATES:
        buckets = [n for n, b in resources(load(path)) if b["Type"] == "AWS::S3::Bucket"]
        assert not [n for n in buckets if "log" in n.lower()], path.name
