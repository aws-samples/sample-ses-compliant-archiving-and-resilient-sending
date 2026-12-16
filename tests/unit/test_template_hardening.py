# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Template settings that the release scanners (Checkov, cfn-guard) ask for, and the wiring they need."""
import fnmatch

import pytest
from test_templates import (  # helpers, not tests
    ARCHIVE, EVENTS, EXPORT, ROOT, SEND, TEMPLATES, as_list, load, resources, role_policy_statements, walk,
)

REPLICA = ROOT / "template" / "replica.yaml"
FUNCTION_STACKS = [(EXPORT, "export"), (SEND, "send"), (EVENTS, "events")]


def listed(value):
    return [value] if isinstance(value, (str, dict)) else list(value)


def of_type(template, type_name):
    return {name: body for name, body in resources(template) if body["Type"] == type_name}


def functions(template):
    return of_type(template, "AWS::Lambda::Function")


# --- R1: the TLS-only bucket policy rule, documented suppression only for that rule --------------------

def all_bucket_policies():
    for path in TEMPLATES:
        for name, body in of_type(load(path), "AWS::S3::BucketPolicy").items():
            yield pytest.param(path, name, body, id="%s:%s" % (path.name, name))


@pytest.mark.parametrize("path,name,body", list(all_bucket_policies()))
def test_each_bucket_policy_denies_insecure_transport_and_suppresses_only_the_one_rule(path, name, body):
    assert body["Metadata"] == {"guard": {"SuppressedRules": ["S3_BUCKET_SSL_REQUESTS_ONLY"]}}
    deny = [
        s for s in body["Properties"]["PolicyDocument"]["Statement"]
        if s["Effect"] == "Deny" and s["Action"] == "s3:*" and s["Principal"] == "*"
        and s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    ]
    assert len(deny) == 1
    assert len(deny[0]["Resource"]) == 2, "the bucket and its objects, never a bare *"
    # one reason comment above the Metadata line, pointing to the threat model
    lines = path.read_text().splitlines()
    start = lines.index("  %s:" % name)
    metadata = start + lines[start:].index("    Metadata:")
    assert lines[metadata - 1].startswith("    # ") and "docs/threat-model.txt" in lines[metadata - 1]


def test_suppression_metadata_is_used_nowhere_else():
    for path in TEMPLATES:
        for name, body in resources(load(path)):
            if body["Type"] != "AWS::S3::BucketPolicy":
                assert "Metadata" not in body or "guard" not in body["Metadata"], "%s in %s" % (name, path.name)
        text = path.read_text()
        assert "checkov" not in text.lower() and "nosec" not in text and "cfn_nag" not in text, path.name
        assert text.count("SuppressedRules") == len(of_type(load(path), "AWS::S3::BucketPolicy")), path.name


# --- R2: managed policies instead of inline policies ----------------------------------------------------

def all_roles():
    for path in TEMPLATES:
        for name, body in of_type(load(path), "AWS::IAM::Role").items():
            yield pytest.param(path, name, body, id="%s:%s" % (path.name, name))


@pytest.mark.parametrize("path,name,body", list(all_roles()))
def test_no_role_has_an_inline_policy_and_each_attaches_its_own_managed_policy(path, name, body):
    assert "Policies" not in body["Properties"]
    template = load(path)
    attached = [
        entry["Ref"] for entry in body["Properties"]["ManagedPolicyArns"]
        if isinstance(entry, dict) and "Ref" in entry and entry["Ref"] in of_type(template, "AWS::IAM::ManagedPolicy")
    ]
    assert len(attached) == 1, name
    policy = of_type(template, "AWS::IAM::ManagedPolicy")[attached[0]]["Properties"]
    assert "ManagedPolicyName" not in policy, "a generated name stays inside the IAM length limit"
    assert not set(policy) - {"PolicyDocument", "Description"}, "attached from the role, not from the policy"
    assert policy["PolicyDocument"]["Version"] == "2012-10-17"


def test_the_roles_are_the_five_the_scanners_counted():
    names = sorted((p.name, n) for p in TEMPLATES for n in of_type(load(p), "AWS::IAM::Role"))
    assert names == [
        ("archive.yaml", "ReplicationRole"), ("events.yaml", "AlertRole"), ("events.yaml", "DigestRole"),
        ("export.yaml", "FunctionRole"), ("send.yaml", "FunctionRole"),
    ]


# --- R3: function dead-letter queue, alarm, async retries -------------------------------------------------

@pytest.mark.parametrize("path,stack", FUNCTION_STACKS, ids=lambda v: getattr(v, "name", v))
def test_each_function_stack_has_one_encrypted_dead_letter_queue_with_an_alarm(path, stack):
    template = load(path)
    queue = of_type(template, "AWS::SQS::Queue")["FunctionDlq"]["Properties"]
    assert queue["QueueName"] == {"Fn::Sub": "${NamePrefix}-%s-function-dlq" % stack}
    assert queue["MessageRetentionPeriod"] == 1209600 and queue["KmsMasterKeyId"] == "alias/aws/sqs"
    assert queue["SqsManagedSseEnabled"] is False
    assert {"Key": "sample", "Value": "ses-kit"} in [dict(t) for t in queue["Tags"]]
    alarm = of_type(template, "AWS::CloudWatch::Alarm")["FunctionDlqAlarm"]["Properties"]
    assert alarm["Namespace"] == "AWS/SQS" and alarm["MetricName"] == "ApproximateNumberOfMessagesVisible"
    assert alarm["Dimensions"] == [{"Name": "QueueName", "Value": {"Fn::GetAtt": ["FunctionDlq", "QueueName"]}}]
    assert alarm["Period"] == 300 and alarm["EvaluationPeriods"] == 1 and alarm["Threshold"] == 1
    assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert alarm["AlarmActions"] == [{"Ref": "AlertTopic"}]
    assert alarm["AlarmName"] == {"Fn::Sub": "${NamePrefix}-%s-function-dlq" % stack}


@pytest.mark.parametrize("path,stack", FUNCTION_STACKS, ids=lambda v: getattr(v, "name", v))
def test_every_function_names_the_dead_letter_queue_and_its_role_may_send_to_it_only(path, stack):
    template = load(path)
    for name, body in functions(template).items():
        assert body["Properties"]["DeadLetterConfig"] == {"TargetArn": {"Fn::GetAtt": ["FunctionDlq", "Arn"]}}, name
        role = body["Properties"]["Role"]["Fn::GetAtt"][0]
        grants = [
            s for s in role_policy_statements(template, role)
            if isinstance(s, dict) and "sqs:SendMessage" in as_list(s.get("Action"))
            and {"Fn::GetAtt": ["FunctionDlq", "Arn"]} in listed(s["Resource"])
        ]
        assert len(grants) == 1 and as_list(grants[0]["Action"]) == ["sqs:SendMessage"], name
        assert listed(grants[0]["Resource"]) == [{"Fn::GetAtt": ["FunctionDlq", "Arn"]}], name


EXPECTED_RETRIES = {"Function": 0, "AlertFunction": 2, "DigestFunction": 2}


@pytest.mark.parametrize("path,stack", FUNCTION_STACKS, ids=lambda v: getattr(v, "name", v))
def test_async_retries_are_zero_for_scheduled_functions_and_two_for_alert_and_digest(path, stack):
    template = load(path)
    configs = of_type(template, "AWS::Lambda::EventInvokeConfig")
    assert len(configs) == len(functions(template))
    seen = set()
    for name, body in configs.items():
        props = body["Properties"]
        function = props["FunctionName"]["Ref"]
        assert props["Qualifier"] == "$LATEST" and function in functions(template), name
        assert props["MaximumRetryAttempts"] == EXPECTED_RETRIES[function], function
        assert props["MaximumEventAgeInSeconds"] == 3600 and isinstance(props["MaximumEventAgeInSeconds"], int), function
        seen.add(function)
    assert seen == set(functions(template))


# --- R4: log groups encrypted with the archive key ---------------------------------------------------------

def log_groups():
    for path, _ in FUNCTION_STACKS:
        for name, body in of_type(load(path), "AWS::Logs::LogGroup").items():
            yield pytest.param(path, name, body, id="%s:%s" % (path.name, name))


@pytest.mark.parametrize("path,name,body", list(log_groups()))
def test_each_log_group_uses_the_archive_key_and_a_name_the_key_policy_covers(path, name, body):
    props = body["Properties"]
    assert props["KmsKeyId"] == {"Ref": "KeyArn"}
    template = load(path)
    assert template["Parameters"]["KeyArn"]["Type"] == "String" and "Default" not in template["Parameters"]["KeyArn"]
    group_name = props["LogGroupName"]["Fn::Sub"]
    key_policy = of_type(load(ARCHIVE), "AWS::KMS::Key")["ArchiveKey"]["Properties"]["KeyPolicy"]["Statement"]
    statement = {s["Sid"]: s for s in key_policy}["AllowCloudWatchLogsToUseTheKey"]
    pattern = statement["Condition"]["ArnLike"]["kms:EncryptionContext:aws:logs:arn"]["Fn::Sub"]
    prefix = "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:"
    assert pattern.startswith(prefix)
    # Both strings, with the prefix filled in the same way, must match: the key policy is narrow but covers the group.
    assert fnmatch.fnmatchcase(group_name.replace("${NamePrefix}", "sampletest"),
                               pattern[len(prefix):].replace("${NamePrefix}", "sampletest"))
    assert not fnmatch.fnmatchcase("/aws/lambda/otherapp-exporter", pattern[len(prefix):].replace("${NamePrefix}", "sampletest"))


def test_the_archive_key_policy_has_the_documented_cloudwatch_logs_statement():
    # https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/encrypt-log-data-kms.html ("Encrypt log data in
    # CloudWatch Logs using AWS KMS"): service principal logs.<region>, the key actions, an encryption context condition.
    key_policy = of_type(load(ARCHIVE), "AWS::KMS::Key")["ArchiveKey"]["Properties"]["KeyPolicy"]["Statement"]
    statement = {s["Sid"]: s for s in key_policy}["AllowCloudWatchLogsToUseTheKey"]
    assert statement["Effect"] == "Allow" and statement["Resource"] == "*"
    assert statement["Principal"] == {"Service": {"Fn::Sub": "logs.${AWS::Region}.amazonaws.com"}}
    assert sorted(statement["Action"]) == [
        "kms:Decrypt", "kms:Describe*", "kms:Encrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*"]
    assert list(statement["Condition"]) == ["ArnLike"]
    assert list(statement["Condition"]["ArnLike"]) == ["kms:EncryptionContext:aws:logs:arn"]
    assert statement["Condition"]["ArnLike"]["kms:EncryptionContext:aws:logs:arn"] == {
        "Fn::Sub": "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/lambda/${NamePrefix}-*"}
    assert "encrypt-log-data-kms.html" in ARCHIVE.read_text()


def test_every_log_group_name_in_the_templates_starts_with_the_prefix_under_aws_lambda():
    names = [b["Properties"]["LogGroupName"]["Fn::Sub"] for p, _ in FUNCTION_STACKS for b in of_type(load(p), "AWS::Logs::LogGroup").values()]
    assert len(names) == 4 and all(n.startswith("/aws/lambda/${NamePrefix}-") for n in names)


# --- R5: reserved concurrency for the events functions ------------------------------------------------------

@pytest.mark.parametrize("function,reserved", [("AlertFunction", 5), ("DigestFunction", 1)])
def test_events_functions_reserve_a_literal_amount_of_concurrency(function, reserved):
    # A literal, not a parameter: cfn-guard LAMBDA_CONCURRENCY_CHECK compares the value with 0 and cannot read a Ref
    # (measured with cfn-guard 3.4.0); Checkov accepts either.
    value = functions(load(EVENTS))[function]["Properties"]["ReservedConcurrentExecutions"]
    assert value == reserved and isinstance(value, int)


def test_every_function_in_every_stack_has_reserved_concurrency():
    for path in TEMPLATES:
        for name, body in functions(load(path)).items():
            assert "ReservedConcurrentExecutions" in body["Properties"], "%s in %s" % (name, path.name)


# --- R6: optional VPC ----------------------------------------------------------------------------------------

VPC_POLICY = {"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"}


@pytest.mark.parametrize("path,stack", FUNCTION_STACKS, ids=lambda v: getattr(v, "name", v))
def test_vpc_is_optional_and_wired_to_every_function(path, stack):
    template = load(path)
    for parameter in ("SubnetIds", "SecurityGroupIds"):
        assert template["Parameters"][parameter]["Type"] == "CommaDelimitedList"
        assert template["Parameters"][parameter]["Default"] == ""
    empty = {parameter: {"Fn::Equals": [{"Fn::Join": ["", {"Ref": parameter}]}, ""]} for parameter in ("SubnetIds", "SecurityGroupIds")}
    assert template["Conditions"]["HasVpc"] == {"Fn::Not": [{"Fn::And": [empty["SubnetIds"], empty["SecurityGroupIds"]]}]}
    for name, body in functions(template).items():
        # Property level, so that cfn-guard (which cannot see through an If around the whole VpcConfig) finds both keys.
        # Empty lists, not NoValue, without a VPC: going back to no VPC then detaches the function.
        assert body["Properties"]["VpcConfig"] == {
            "SubnetIds": {"Fn::If": ["HasVpc", {"Ref": "SubnetIds"}, []]},
            "SecurityGroupIds": {"Fn::If": ["HasVpc", {"Ref": "SecurityGroupIds"}, []]}}, name
        role = of_type(template, "AWS::IAM::Role")[body["Properties"]["Role"]["Fn::GetAtt"][0]]
        arns = role["Properties"]["ManagedPolicyArns"]
        assert {"Fn::If": ["HasVpc", VPC_POLICY, {"Ref": "AWS::NoValue"}]} in arns, name


def test_the_vpc_access_policy_is_attached_only_through_the_condition():
    for path, _ in FUNCTION_STACKS:
        text = path.read_text()
        assert text.count("AWSLambdaVPCAccessExecutionRole") == len(of_type(load(path), "AWS::IAM::Role"))
        for role in of_type(load(path), "AWS::IAM::Role").values():
            plain = [e for e in role["Properties"]["ManagedPolicyArns"] if e == VPC_POLICY]
            assert not plain


def test_the_archive_and_replica_stacks_have_no_vpc_settings_because_they_have_no_functions():
    for path in (ARCHIVE, REPLICA):
        assert not functions(load(path)) and "SubnetIds" not in load(path)["Parameters"]


# --- R7: bucket ACL ---------------------------------------------------------------------------------------------

def all_buckets():
    for path in TEMPLATES:
        for name, body in of_type(load(path), "AWS::S3::Bucket").items():
            yield pytest.param(path, name, body, id="%s:%s" % (path.name, name))


@pytest.mark.parametrize("path,name,body", list(all_buckets()))
def test_each_bucket_states_the_private_acl_and_keeps_acls_disabled(path, name, body):
    # AWS::S3::Bucket: buckets are created with ACLs disabled (BucketOwnerEnforced) unless OwnershipControls enables
    # them, and then any AccessControl value other than Private fails to deploy. The templates set no OwnershipControls.
    assert body["Properties"]["AccessControl"] == "Private"
    assert "OwnershipControls" not in body["Properties"]


def test_no_template_enables_acls_through_ownership_controls():
    for path in TEMPLATES:
        keys = {key for node in walk(load(path)) for key in node}
        assert not keys & {"OwnershipControls", "ObjectOwnership"}, path.name


# --- no scanner suppression comments, no wildcard resource beyond the documented ones --------------------------

def test_no_template_carries_a_suppression_comment_for_checkov_or_cfn_nag():
    for path in TEMPLATES:
        text = path.read_text().lower()
        assert "checkov:skip" not in text and "cfn_nag" not in text and "nosec" not in text, path.name


def test_no_policy_statement_grants_kms_on_a_key_other_than_the_archive_key_or_the_topic_key():
    allowed = [{"Ref": "KeyArn"}, {"Ref": "AlertTopicKmsKeyId"}, {"Fn::GetAtt": ["ArchiveKey", "Arn"]}, {"Ref": "ReplicaKeyArn"}]
    for path in TEMPLATES:
        for node in walk(load(path)):
            if "Effect" in node and any(a.startswith("kms:") for a in as_list(node.get("Action"))) and "Principal" not in node:
                assert node["Resource"] in allowed, path.name



# --- I-1: the log group key is also used by the function role (kms:ViaService = logs) -----------------------------

LOG_KEY_ACTIONS = ["kms:DescribeKey", "kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*"]
POLICIES = [(EXPORT, "FunctionPolicy"), (SEND, "FunctionPolicy"), (EVENTS, "AlertPolicy"), (EVENTS, "DigestPolicy")]


def policy_statements(path, policy):
    return of_type(load(path), "AWS::IAM::ManagedPolicy")[policy]["Properties"]["PolicyDocument"]["Statement"]


@pytest.mark.parametrize("path,policy", POLICIES, ids=lambda v: getattr(v, "name", v))
def test_each_function_policy_has_one_log_key_statement_scoped_to_the_archive_key_and_the_logs_service(path, policy):
    statements = [s for s in policy_statements(path, policy) if isinstance(s, dict) and "Condition" in s]
    assert len(statements) == 1, policy
    statement = statements[0]
    assert statement["Effect"] == "Allow" and sorted(statement["Action"]) == sorted(LOG_KEY_ACTIONS)
    assert statement["Resource"] == {"Ref": "KeyArn"}
    assert statement["Condition"] == {"StringEquals": {"kms:ViaService": {"Fn::Sub": "logs.${AWS::Region}.amazonaws.com"}}}
    assert "KeyArn" in load(path)["Parameters"]


def test_a_kms_wildcard_action_in_a_role_policy_always_carries_the_via_service_condition():
    for path, policy in POLICIES:
        for statement in policy_statements(path, policy):
            if not isinstance(statement, dict) or "Action" not in statement:
                continue
            wildcard = [a for a in as_list(statement["Action"]) if "*" in a]
            if wildcard:
                assert set(wildcard) == {"kms:GenerateDataKey*", "kms:ReEncrypt*"}, (path.name, policy)
                assert list(statement["Condition"]["StringEquals"]) == ["kms:ViaService"], (path.name, policy)


# --- I-2: the function waits for its role and managed policy -------------------------------------------------------

@pytest.mark.parametrize("path,stack", FUNCTION_STACKS, ids=lambda v: getattr(v, "name", v))
def test_every_function_depends_on_its_managed_policy_so_the_dlq_permission_exists_first(path, stack):
    template = load(path)
    for name, body in functions(template).items():
        role = body["Properties"]["Role"]["Fn::GetAtt"][0]
        attached = [
            e["Ref"] for e in of_type(template, "AWS::IAM::Role")[role]["Properties"]["ManagedPolicyArns"]
            if isinstance(e, dict) and e.get("Ref") in of_type(template, "AWS::IAM::ManagedPolicy")
        ]
        assert len(attached) == 1
        # The role is a dependency already through Role: !GetAtt (cfn-lint W3005 says so if it is listed again).
        assert listed(body["DependsOn"]) == [attached[0]], name


# --- I-3: a KMS key on a queue and SqsManagedSseEnabled are two settings; say which one is on -----------------------

def all_queues():
    for path in TEMPLATES:
        for name, body in of_type(load(path), "AWS::SQS::Queue").items():
            yield pytest.param(path, name, body, id="%s:%s" % (path.name, name))


@pytest.mark.parametrize("path,name,body", list(all_queues()))
def test_every_queue_with_a_kms_key_switches_sqs_managed_sse_off(path, name, body):
    props = body["Properties"]
    assert props["KmsMasterKeyId"] == "alias/aws/sqs"
    assert props["SqsManagedSseEnabled"] is False


def test_there_are_seven_queues_in_all():
    assert len(list(all_queues())) == 7  # send 5 (two queues, their two dead-letter queues, the function one), export 1, events 1


# --- m-1: the VPC lists are given together or not at all -----------------------------------------------------------

def evaluate(node, values):
    """The few rule functions the templates use, on parameter values that are lists of strings."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return [evaluate(item, values) for item in node]
    (function, argument), = node.items()
    if function == "Ref":
        return values[argument]
    arguments = [evaluate(item, values) for item in argument]
    if function == "Fn::Not":
        return not arguments[0]
    if function == "Fn::And":
        return all(arguments)
    if function == "Fn::Or":
        return any(arguments)
    if function == "Fn::Equals":
        return arguments[0] == arguments[1]
    if function == "Fn::EachMemberEquals":
        return all(member == arguments[1] for member in arguments[0])
    raise AssertionError("rule function not modelled: %s" % function)


def rule_failures(template, values):
    failed = []
    for name, rule in template["Rules"].items():
        if "RuleCondition" in rule and not evaluate(rule["RuleCondition"], values):
            continue
        failed.extend(name for a in rule["Assertions"] if not evaluate(a["Assert"], values))
    return failed


@pytest.mark.parametrize("path,stack", FUNCTION_STACKS, ids=lambda v: getattr(v, "name", v))
def test_the_rules_accept_both_vpc_lists_or_neither_and_refuse_one_alone(path, stack):
    template = load(path)
    for rule in template["Rules"].values():
        assert all(a["AssertDescription"] for a in rule["Assertions"])
    nothing, subnets, groups = [""], ["subnet-xxxxxxxx", "subnet-yyyyyyyy"], ["sg-xxxxxxxx"]
    assert rule_failures(template, {"SubnetIds": nothing, "SecurityGroupIds": nothing}) == []
    assert rule_failures(template, {"SubnetIds": subnets, "SecurityGroupIds": groups}) == []
    assert rule_failures(template, {"SubnetIds": subnets, "SecurityGroupIds": nothing})
    assert rule_failures(template, {"SubnetIds": nothing, "SecurityGroupIds": groups})


def test_only_templates_with_the_vpc_parameters_have_rules():
    for path in TEMPLATES:
        template = load(path)
        assert ("Rules" in template) == ("SubnetIds" in template["Parameters"]), path.name
