# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``management: session``: the same job as statements for a Flink SQL Gateway."""

import copy
import json
import logging

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import build_parser
from fluid_build.streaming.compiler import compile_contract, managed_config, validation_errors

LOG = logging.getLogger("test")
GATEWAY = "http://flink-gateway.lab.example:8083"


def to_session(contract, **session):
    """The example with its operator deployment replaced by a gateway."""
    cfg = managed_config(contract["builds"][0])
    cfg.pop("deployment")
    cfg["management"] = "session"
    cfg["session"] = {"gateway": GATEWAY, **session}
    return contract


def test_a_session_contract_compiles_the_same_statements_as_the_operator_one(contract):
    (operator,) = compile_contract(copy.deepcopy(contract))
    (session,) = compile_contract(to_session(contract))
    assert session.statements == operator.statements
    assert session.digest != operator.digest
    assert (session.target, session.provider, session.op) == (
        "session",
        "flink-session",
        "flink.submit",
    )
    assert session.resources == ()  # nothing for a cluster to apply
    assert validation_errors(contract) == []


def test_the_job_is_named_by_product_build_and_digest(contract):
    (artifact,) = compile_contract(to_session(contract))
    assert artifact.extra["jobName"] == (
        f"forge:commerce.nested-events/ingest-orders:{artifact.digest[:16]}"
    )
    assert artifact.extra["jobNamePrefix"] == "forge:commerce.nested-events/ingest-orders"
    assert artifact.extra["gateway"] == GATEWAY


def test_session_settings_are_set_before_the_statements_and_change_the_digest(contract):
    (plain,) = compile_contract(to_session(copy.deepcopy(contract)))
    (tuned,) = compile_contract(
        to_session(contract, parallelism=4, checkpointIntervalMs=20000, idleTimeoutMs=30000)
    )
    assert tuned.settings == (
        ("parallelism.default", "4"),
        ("execution.checkpointing.interval", "20000 ms"),
        ("table.exec.source.idle-timeout", "30000 ms"),
    )
    assert tuned.digest != plain.digest and tuned.statements == plain.statements


def test_the_plan_action_binds_the_gateway_and_the_job_name(contract):
    (artifact,) = compile_contract(to_session(contract))
    action = artifact.plan_action(1)
    assert (action["provider"], action["op"], action["action_type"]) == (
        "flink-session",
        "flink.submit",
        "flink.submit",
    )
    payload = action["payload"]
    assert payload["gateway"] == GATEWAY and payload["jobName"].startswith("forge:")
    assert payload["resources"] == [] and payload["artifactDigest"] == artifact.digest


def test_an_operator_plan_action_keeps_its_bytes(contract):
    (artifact,) = compile_contract(contract)
    assert sorted(artifact.plan_action(1)["payload"]) == [
        "artifactDigest",
        "resources",
        "stateImpact",
    ]


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda c: c.update(management="kubernetes"), r"must be one of \['operator', 'session'\]"),
        (lambda c: c.pop("session"), "session: required property is missing"),
        (lambda c: c.update(deployment={"name": "x"}), r"unknown key 'deployment'"),
        (lambda c: c["session"].update(gateway="ftp://h:1"), "expected a"),
        (lambda c: c["session"].update(gateway="http://u:pw@h:1"), "without inline credentials"),
        (lambda c: c["session"].update(gateway="http://h:1/?x=1"), "query/fragment"),
        (lambda c: c["session"].update(gateway="http://h\\x:1"), "backslash"),
        (lambda c: c["session"].update(gateway=""), "session.gateway"),
        (lambda c: c["session"].update(unknown=1), r"unknown key 'unknown'"),
        (lambda c: c["session"].update(auth={"tokenEnv": "gateway-token"}), "does not match"),
        (
            lambda c: c["session"].update(auth={"tokenEnv": "GATEWAY_TOKEN"}),
            "must be an https URL",  # a token over http, loopback included
        ),
    ],
)
def test_bad_session_configuration_is_refused_with_the_fix(contract, mutate, match):
    to_session(contract)
    mutate(managed_config(contract["builds"][0]))
    with pytest.raises(ValueError, match=match):
        compile_contract(contract)


def test_a_token_over_https_compiles_and_the_token_name_is_in_the_plan_not_its_value(contract):
    to_session(contract, auth={"tokenEnv": "GATEWAY_TOKEN"})
    managed_config(contract["builds"][0])["session"]["gateway"] = "https://gw.lab.example"
    (artifact,) = compile_contract(contract)
    assert artifact.extra["tokenEnv"] == "GATEWAY_TOKEN"
    assert "GATEWAY_TOKEN" not in artifact.sql


def test_the_operator_still_requires_its_deployment(contract):
    managed_config(contract["builds"][0]).pop("deployment")
    with pytest.raises(ValueError, match="deployment: required property is missing"):
        compile_contract(contract)


@pytest.mark.parametrize("bad", ["a b", "-x", ".hidden", "a'b", "a/b"])
def test_a_build_id_that_cannot_be_part_of_a_job_name_is_refused(contract, bad):
    to_session(contract)
    contract["builds"][0]["id"] = bad
    with pytest.raises(ValueError, match="build id"):
        compile_contract(contract)


def test_two_builds_on_one_gateway_with_one_name_clash_never_happens_by_id(contract):
    to_session(contract)
    other = copy.deepcopy(contract["builds"][0])
    other["id"] = "ingest-other"
    other["outputs"] = ["other"]
    contract["builds"].append(other)
    exposed = copy.deepcopy(contract["exposes"][0])
    exposed["exposeId"] = "other"
    exposed["binding"]["location"]["table"] = "other"
    contract["exposes"].append(exposed)
    assert len(compile_contract(contract)) == 2


def test_generate_writes_statement_files_a_script_and_a_manifest(contract, tmp_path):
    to_session(contract, parallelism=2)
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    out = tmp_path / "gen"
    args = build_parser().parse_args(["generate", "flink", str(source), "--out", str(out)])
    assert args.func(args, LOG) == 0
    (record,) = json.loads((out / "manifest.json").read_text())
    (artifact,) = compile_contract(contract)
    assert record["target"] == "session" and record["digest"] == artifact.digest
    assert record["jobName"] == artifact.extra["jobName"]
    directory = out / "session" / "ingest-orders"
    files = sorted(path.name for path in directory.iterdir())
    assert files == [f"{i:02d}-{kind}.sql" for i, kind in enumerate(["setup"] * 4 + ["insert"])] + [
        "submit.sql"
    ]
    script = (directory / "submit.sql").read_text()
    assert script.startswith("SET 'pipeline.name' = 'forge:commerce.nested-events/ingest-orders:")
    assert "SET 'parallelism.default' = '2';" in script
    assert script.count("INSERT INTO") == 1 and script.rstrip().endswith(";")
    assert "GATEWAY_TOKEN" not in script
    assert record["script"] == "session/ingest-orders/submit.sql"


def test_the_operator_manifest_keeps_its_keys(contract, tmp_path):
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    out = tmp_path / "gen"
    args = build_parser().parse_args(["generate", "flink", str(source), "--out", str(out)])
    assert args.func(args, LOG) == 0
    (record,) = json.loads((out / "manifest.json").read_text())
    assert sorted(record) == ["build", "digest", "resources", "sql"]


@pytest.mark.parametrize("command", ["apply", "verify", "diff"])
def test_a_session_build_is_never_reported_applied_verified_or_in_sync_yet(
    contract, tmp_path, command
):
    from unittest.mock import patch

    to_session(contract)
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    argv = [command, str(source)] + (["--yes"] if command == "apply" else [])
    args = build_parser().parse_args(argv)
    with patch("fluid_build.streaming.runtime.Kubectl.command", side_effect=AssertionError("k")):
        with pytest.raises(CLIError) as refused:
            args.func(args, LOG)
    assert "sql-client.sh -f" in str(refused.value.context)
