# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a managed Flink output may declare: rules the job does not enforce, policies, grants."""

import copy
import json
import logging
from unittest.mock import patch

import pytest
import yaml

from fluid_build.cli import build_parser
from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.streaming.compiler import compile_contract, validation_errors, validation_notes
from fluid_build.streaming.rules import rule_findings

LOG = logging.getLogger("test")


def _column(contract, name):
    schema = contract["exposes"][0]["contract"]["schema"]
    return next(column for column in schema if column["name"] == name)


def _quality(severity):
    return [
        {
            "type": "library",
            "metric": "invalidValues",
            "severity": severity,
            "name": "severity-in-set",
            "arguments": {"validValues": ["a", "b"]},
        }
    ]


@pytest.mark.parametrize("severity", ["warn", "warning", "info"])
def test_a_rule_declared_non_blocking_compiles_and_is_noted(contract, severity):
    before = compile_contract(copy.deepcopy(contract))
    _column(contract, "event_id")["quality"] = _quality(severity)
    after = compile_contract(contract)
    assert [a.digest for a in after] == [a.digest for a in before]  # nothing is compiled from it
    (note,) = validation_notes(contract)
    assert "severity-in-set" in note and "does not enforce" in note
    assert validation_errors(contract) == []


def test_validate_shows_the_note_and_strict_still_passes(contract):
    _column(contract, "event_id")["quality"] = _quality("warn")
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    assert result.is_valid
    assert any("severity-in-set" in note for note in result.notes)
    assert not any("severity-in-set" in w for w in result.warnings)


@pytest.mark.parametrize("severity", ["error", "critical", None])
def test_a_blocking_rule_is_refused_naming_the_rule_and_the_fixes(contract, severity):
    entry = _quality(severity)[0] if severity else {"type": "library", "name": "nameless-severity"}
    if severity is None:
        entry["severity"] = None
    _column(contract, "event_id")["quality"] = [entry]
    with pytest.raises(ValueError) as refused:
        compile_contract(contract)
    message = str(refused.value)
    assert entry["name"] in message and "warn severity" in message and "batch build" in message


def test_a_validation_rule_has_no_severity_so_it_blocks(contract):
    _column(contract, "event_id")["validationRules"] = [{"type": "regex", "constraint": "^e-"}]
    with pytest.raises(ValueError, match=r"regex.*warn severity"):
        compile_contract(contract)


def test_a_dq_rule_is_read_at_its_declared_severity(contract):
    spec = contract["exposes"][0]["contract"]
    spec["dq"] = {"rules": [{"id": "fresh", "type": "freshness", "severity": "warn"}]}
    compile_contract(contract)
    assert "fresh" in validation_notes(contract)[0]
    spec["dq"]["rules"][0]["severity"] = "critical"
    with pytest.raises(ValueError, match="fresh"):
        compile_contract(contract)


def test_a_stream_column_rule_is_read_the_same_way(contract):
    stream = contract["builds"][0]["properties"]["stream"]
    stream["schema"][0]["quality"] = _quality("warn")
    compile_contract(contract)
    assert "severity-in-set" in validation_notes(contract)[0]
    stream["schema"][0]["quality"] = _quality("error")
    with pytest.raises(ValueError, match="severity-in-set"):
        compile_contract(contract)


@pytest.mark.parametrize("where", ["expose", "column", "nested", "stream"])
def test_a_policy_is_refused_naming_the_key_whatever_its_severity_neighbours(contract, where):
    if where == "expose":
        contract["exposes"][0]["policy"] = {"privacy": {"masking": []}}
    elif where == "column":
        _column(contract, "event_id")["policy"] = {"privacy": {}}
    elif where == "nested":
        _column(contract, "customer")["fields"][0]["policy"] = {"privacy": {}}
    else:
        contract["builds"][0]["properties"]["stream"]["schema"][0]["policy"] = {"privacy": {}}
    with pytest.raises(ValueError, match=r"\.policy is a policy"):
        compile_contract(contract)


def test_an_unreadable_rule_block_is_refused_not_dropped(contract):
    contract["exposes"][0]["contract"]["dq"] = {"tests": ["check"]}
    with pytest.raises(ValueError, match="tests"):
        compile_contract(contract)


def test_lake_formation_governance_alone_does_not_refuse(contract):
    contract["governance"] = {"lakeFormation": {"admins": ["arn:aws:iam::111111111111:role/x"]}}
    assert compile_contract(contract)


def test_other_governance_keys_are_refused_by_name(contract):
    contract["governance"] = {"lakeFormation": {}, "unitCatalog": {}}
    with pytest.raises(ValueError, match=r"governance\.unitCatalog"):
        compile_contract(contract)


GRANT = {"principal": "group:analysts@library.example", "permissions": ["read"]}


def test_an_unscoped_grant_on_the_managed_output_is_refused(contract):
    contract["accessPolicy"] = {"grants": [GRANT]}
    with pytest.raises(ValueError) as refused:
        compile_contract(contract)
    message = str(refused.value)
    assert "group:analysts@library.example" in message and "orders" in message
    assert "Scope the grant to the batch exposes with resources" in message
    assert "fluid policy apply" in message


def test_a_grant_scoped_to_a_batch_expose_compiles(mixed):
    mixed["accessPolicy"] = {
        "grants": [{**GRANT, "resources": ["$.exposes[?(@.exposeId=='alarms')]"]}]
    }
    assert compile_contract(mixed)


@pytest.mark.parametrize(
    "resources",
    [
        ["$.exposes[?(@.exposeId=='orders')]"],
        ["$.exposes[*]"],
        ["$.exposes[?(@.kind=='table')]"],
        # An emptied scope names no expose, as every other reader of resources says.
        [],
    ],
)
def test_a_grant_that_covers_or_cannot_be_placed_is_refused(contract, resources):
    contract["accessPolicy"] = {"grants": [{**GRANT, "resources": resources}]}
    with pytest.raises(ValueError, match="accessPolicy.grants") as refused:
        compile_contract(contract)
    if resources == []:
        assert "scopes itself with '[]', which cannot be placed on an expose" in str(refused.value)


def test_verify_reports_a_warn_rule_as_not_passed_at_its_severity(contract, tmp_path):
    from fluid_build.cli.verify import run as verify

    _column(contract, "event_id")["quality"] = _quality("warn")
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    out = tmp_path / "evidence.json"
    evidence = [
        {
            "build": "ingest-orders",
            "status": "delivery-verified",
            "snapshotId": 1,
            "checkpointId": 2,
        }
    ]
    args = build_parser().parse_args(["verify", str(source), "--out", str(out), "--strict"])
    with patch("fluid_build.streaming.runtime.verify", return_value=evidence):
        assert verify(args, LOG) == 0  # a warn rule does not fail --strict
    (rule,) = json.loads(out.read_text())[0]["rules"]
    assert rule["passed"] is False and rule["actual"] == "not executed"
    assert rule["severity"] == "warn" and rule["rule"] == "severity-in-set"
    args = build_parser().parse_args(["verify", str(source), "--fail-on-warning"])
    with patch("fluid_build.streaming.runtime.verify", return_value=evidence):
        assert verify(args, LOG) == 1


def test_a_contract_with_no_rule_keeps_its_evidence_as_it_was(contract, tmp_path):
    from fluid_build.cli.verify import run as verify

    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    out = tmp_path / "evidence.json"
    evidence = [
        {
            "build": "ingest-orders",
            "status": "delivery-verified",
            "snapshotId": 1,
            "checkpointId": 2,
        }
    ]
    args = build_parser().parse_args(["verify", str(source), "--out", str(out)])
    with patch("fluid_build.streaming.runtime.verify", return_value=evidence):
        assert verify(args, LOG) == 0
    assert json.loads(out.read_text()) == [
        {
            "build": "ingest-orders",
            "status": "delivery-verified",
            "snapshotId": 1,
            "checkpointId": 2,
        }
    ]
    assert rule_findings(contract) == {}


def test_the_example_still_compiles_to_the_same_digest(contract):
    (artifact,) = compile_contract(contract)
    assert artifact.digest.startswith("2760a077")
