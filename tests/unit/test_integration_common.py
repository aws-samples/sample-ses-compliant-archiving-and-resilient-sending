# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import importlib.util
import pathlib

import pytest

SPEC = importlib.util.spec_from_file_location(
    "integration_common", pathlib.Path(__file__).resolve().parents[1] / "integration" / "common.py")
common = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(common)

CONFIG = """# comment
PROFILE=example-profile
PREFIX=sampletest
REGION=ap-southeast-1
REPLICA_REGION=ap-east-1
SENDER=sender@example.com
"""


def test_config_loads_known_keys(tmp_path):
    path = tmp_path / "config.env"
    path.write_text(CONFIG)
    assert common.load_config(path)["PREFIX"] == "sampletest"


def test_config_rejects_unknown_and_missing_keys(tmp_path):
    path = tmp_path / "config.env"
    path.write_text(CONFIG + "EXTRA=1\n")
    with pytest.raises(ValueError):
        common.load_config(path)
    path.write_text("PROFILE=x\n")
    with pytest.raises(ValueError):
        common.load_config(path)


def test_only_simulator_recipients_are_allowed():
    cfg = {"SENDER": "sender@example.com"}
    assert common.message(cfg, "bounce")["Destination"]["ToAddresses"] == [common.SIMULATOR["bounce"]]
    with pytest.raises(ValueError):
        common.assert_simulator({"Destination": {"ToAddresses": ["someone@example.org"]}})
    with pytest.raises(ValueError):
        common.assert_simulator({"Destination": {"BccAddresses": ["someone@example.org"]}})


def test_percentile_and_summary():
    assert common.percentile([1, 2, 3, 4, 100], 50) == 3
    assert common.percentile([], 50) is None
    assert common.summarize([1, 2, 3])["max"] == 3 and common.summarize([])["n"] == 0


SIM = common.SIMULATOR["success"]
GOOD = {"Destination": {"ToAddresses": [SIM]}, "Content": {"Simple": {}}}


@pytest.mark.parametrize("params", [
    {"Content": {"Simple": {}}},
    {"Destination": {}, "Content": {"Simple": {}}},
    {"Destination": {"ToAddresses": []}, "Content": {"Simple": {}}},
    {"Destination": {"ToAddresses": [SIM], "CcAddresses": ["someone@example.org"]}, "Content": {"Simple": {}}},
    {"Destination": {"ToAddresses": [SIM]}, "Content": {"Raw": {"Data": b"x"}}},
    {"Destination": {"ToAddresses": [SIM]}, "Content": {"Simple": {}}, "BulkEmailEntries": []},
    {"Destination": {"ToAddresses": [SIM]}, "Content": {"Simple": {}}, "ReplyToAddresses": [SIM]},
    {"Destination": {"ToAddresses": [SIM]}, "Content": {"Simple": {}}, "FeedbackForwardingEmailAddress": SIM},
], ids=["no-destination", "empty-destination", "empty-to", "cc", "raw", "bulk", "reply-to", "feedback"])
def test_assert_simulator_fails_closed(params):
    with pytest.raises(ValueError):
        common.assert_simulator(params)


def test_assert_simulator_accepts_a_plain_simulator_message():
    common.assert_simulator(GOOD)
