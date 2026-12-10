# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build that sends failing rows to a topic: the operator's list, and a statement-set submit."""

import copy
import logging
from unittest.mock import patch

import pytest

from fluid_build.credentials.protected_env import is_protected_env_key
from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.policy import (
    TARGET_ALLOWLIST_ENV,
    FlinkPolicyError,
    refuse_unless_dead_letter_allowed,
)
from fluid_build.streaming.runtime import Kubectl, inspect_drift, reconcile, verify

from .fake_gateway import FakeGateway
from .test_row_rules import TOPIC, column, routed
from .test_session_submit import table_rows
from .test_session_target import to_session

LOG = logging.getLogger("test")
ENTRY = f"kafka-write:kafka:9092/{TOPIC}"


@pytest.fixture
def checked(contract):
    """The example with a rule that compiles and a dead letter topic."""
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    return routed(contract)


@pytest.mark.parametrize("entry_point", ["apply", "dry-run", "diff", "verify"])
def test_the_topic_must_be_listed_before_any_kubectl_call(checked, monkeypatch, entry_point):
    monkeypatch.delenv(TARGET_ALLOWLIST_ENV, raising=False)
    with patch.object(Kubectl, "command", side_effect=AssertionError("kubectl ran")) as command:
        with pytest.raises(FlinkPolicyError) as refused:
            if entry_point == "diff":
                inspect_drift(checked)
            elif entry_point == "verify":
                verify(checked, timeout_seconds=0)
            else:
                reconcile(checked, dry_run=entry_point == "dry-run")
    command.assert_not_called()
    assert ENTRY in refused.value.why and f'{TARGET_ALLOWLIST_ENV}="{ENTRY}"' in refused.value.fix
    assert "OPERATOR environment" in refused.value.fix


def test_a_listed_topic_passes_and_the_fix_keeps_what_was_listed(checked, monkeypatch):
    monkeypatch.setenv(TARGET_ALLOWLIST_ENV, "kafka-write:kafka:9092/other")
    cfg = checked["builds"][0]["properties"]["parameters"]["flink"]
    with pytest.raises(FlinkPolicyError) as refused:
        refuse_unless_dead_letter_allowed(cfg, TOPIC)
    assert f'"kafka-write:kafka:9092/other,{ENTRY}"' in refused.value.fix
    monkeypatch.setenv(TARGET_ALLOWLIST_ENV, f"kafka-write:kafka:9092/other,{ENTRY}")
    refuse_unless_dead_letter_allowed(cfg, TOPIC)


def test_every_broker_the_job_lists_needs_its_entry(checked, monkeypatch):
    cfg = checked["builds"][0]["properties"]["parameters"]["flink"]
    cfg["source"]["bootstrapServers"] = "kafka-a:9092, kafka-b:9093"
    monkeypatch.setenv(TARGET_ALLOWLIST_ENV, f"kafka-write:kafka-a:9092/{TOPIC}")
    with pytest.raises(FlinkPolicyError) as refused:
        refuse_unless_dead_letter_allowed(cfg, TOPIC)
    assert f"kafka-write:kafka-b:9093/{TOPIC}" in refused.value.why
    assert f"kafka-a:9092/{TOPIC}" not in refused.value.why  # the one that is listed


def test_a_build_with_no_topic_needs_no_entry(contract, monkeypatch):
    monkeypatch.delenv(TARGET_ALLOWLIST_ENV, raising=False)
    (artifact,) = compile_contract(contract)
    assert artifact.dead_letter_topic is None
    refuse_unless_dead_letter_allowed(
        contract["builds"][0]["properties"]["parameters"]["flink"], artifact.dead_letter_topic
    )
    assert reconcile(contract, dry_run=True)  # nothing to list


def test_the_operator_cannot_be_overridden_by_a_project_dotenv():
    assert is_protected_env_key(TARGET_ALLOWLIST_ENV)


def test_a_dry_run_with_the_topic_listed_plans_the_statement_set(checked, monkeypatch):
    monkeypatch.setenv(TARGET_ALLOWLIST_ENV, ENTRY)
    (result,) = reconcile(checked, dry_run=True)
    assert result["status"] == "planned"


# -- a session build: one statement set, one job -------------------------------------------


@pytest.fixture
def gateway():
    with FakeGateway() as fake:
        yield fake


@pytest.fixture
def session(checked, gateway, monkeypatch):
    monkeypatch.setenv(TARGET_ALLOWLIST_ENV, ENTRY)
    to_session(checked)
    checked["builds"][0]["properties"]["parameters"]["flink"]["session"]["gateway"] = gateway.url
    gateway.describe_rows = table_rows(checked)
    return checked


def test_the_session_runs_the_setup_then_one_statement_set_and_gets_one_job(
    session, gateway, tmp_path
):
    (result,) = reconcile(session, mode="amend", workspace=tmp_path, timeout_seconds=5)
    (artifact,) = compile_contract(session)
    assert result["status"] == "running" and result["digest"] == artifact.digest
    sent = [s for s in gateway.statements if s != "SHOW JOBS"]
    *setup, statement_set = artifact.statements
    assert sent[: len(setup)] == setup  # the view and the topic table among them
    assert any(s.startswith("CREATE TEMPORARY VIEW `forge_rows`") for s in sent)
    assert any(s.startswith("CREATE TEMPORARY TABLE `forge_dead_letter`") for s in sent)
    assert sent[-1] == statement_set and statement_set.startswith("EXECUTE STATEMENT SET")
    assert [s.split()[0] for s in sent].count("EXECUTE") == 1  # not one per INSERT
    assert len(gateway.jobs) == 1 and gateway.jobs[0]["name"] == artifact.extra["jobName"]
    assert not any(s.startswith("INSERT") for s in sent)  # only inside the set


@pytest.mark.parametrize("entry_point", ["apply", "diff", "verify"])
def test_a_session_build_asks_the_topic_before_any_request(
    session, gateway, tmp_path, monkeypatch, entry_point
):
    monkeypatch.delenv(TARGET_ALLOWLIST_ENV)
    with pytest.raises(FlinkPolicyError) as refused:
        if entry_point == "apply":
            reconcile(session, mode="amend", workspace=tmp_path, timeout_seconds=5)
        elif entry_point == "diff":
            inspect_drift(session)
        else:
            verify(session, timeout_seconds=0)
    assert ENTRY in refused.value.why
    assert gateway.statements == [] and not gateway.calls("POST", "/sessions")


def test_the_example_without_rules_is_a_session_build_of_one_insert(contract, gateway, tmp_path):
    to_session(contract)
    contract["builds"][0]["properties"]["parameters"]["flink"]["session"]["gateway"] = gateway.url
    gateway.describe_rows = table_rows(contract)
    (artifact,) = compile_contract(copy.deepcopy(contract))
    reconcile(contract, mode="amend", workspace=tmp_path, timeout_seconds=5)
    assert [s for s in gateway.statements if s.startswith("INSERT")] == [artifact.statements[-1]]
    assert not any("EXECUTE STATEMENT SET" in s for s in gateway.statements)
