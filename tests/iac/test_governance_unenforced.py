# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Governance a target never applies: one refusal, and notes that never fail ``--strict``.

``policy.privacy.rowLevelPolicy`` is read by no AWS or GCP emitter, so those clouds refuse it
as Databricks does, at validate, plan, ``generate iac`` and apply, and the fix names
``policy.authz.rowFilters``. A local file has no principals, and AWS and GCP read some of
``policy.authz`` only to narrow a restriction: a validate NOTE (never a warning) says so,
``fluid plan`` and ``fluid apply`` print it, and ``fluid ship``'s ``validate --strict`` stays
green. ``fluid policy-apply`` tells the operator what it did not apply and keeps its exit code.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_notes import (
    governance_findings,
    governance_notes,
    refuse_row_level_policy,
)
from fluid_build.iac.governance_validation import validate_governance

pytestmark = pytest.mark.unit

_ANALYSTS = "group:analysts@example.org"
_BINDINGS: Dict[str, Dict[str, Any]] = {
    "aws": {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "database": "garden_club",
            "table": "members",
            "bucket": "garden-club-lake",
            "path": "curated/members/",
            "region": "us-east-1",
        },
        "principals": {_ANALYSTS: "arn:aws:iam::123456789012:role/analysts"},
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {
            "project": "garden-club-proj",
            "dataset": "club",
            "table": "members",
            "region": "europe-west1",
        },
        "principals": {_ANALYSTS: _ANALYSTS},
    },
    "gcs": {
        "platform": "gcp",
        "format": "gcs_file",
        "location": {
            "project": "garden-club-proj",
            "bucket": "garden-club-lake",
            "path": "members/",
            "region": "europe-west1",
        },
        "principals": {_ANALYSTS: _ANALYSTS},
    },
    "local": {
        "platform": "local",
        "format": "parquet",
        "location": {"path": "out/members.parquet"},
    },
}
CLOUDS = ["aws", "gcp", "gcs"]
_ROW_LEVEL = {"expression": "region = 'EU'"}


def _contract(
    target: str,
    *,
    policy: Optional[Dict[str, Any]] = None,
    grants: bool = False,
    lifecycle: Optional[Dict[str, Any]] = None,
    lake_formation: bool = False,
) -> Dict[str, Any]:
    binding = copy.deepcopy(_BINDINGS[target])
    if lake_formation:
        binding["governance"] = {
            "lakeFormation": {
                "registerLocation": True,
                "grants": [
                    {
                        "principal": "arn:aws:iam::123456789012:role/analysts",
                        "permissions": ["SELECT", "DESCRIBE"],
                    }
                ],
            }
        }
    expose: Dict[str, Any] = {
        "exposeId": "members",
        "kind": "table",
        "binding": binding,
        "contract": {
            "schema": [
                {"name": "member_id", "type": "integer"},
                {"name": "email", "type": "string"},
                {"name": "region", "type": "string"},
            ]
        },
    }
    if policy:
        expose["policy"] = copy.deepcopy(policy)
    if lifecycle:
        expose["lifecycle"] = copy.deepcopy(lifecycle)
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": f"club.garden.members_{target}",
        "name": "Garden Club Members",
        "description": "Members of a garden club",
        "domain": "club",
        "metadata": {"layer": "Gold", "owner": {"team": "club-secretary"}},
        "builds": [
            {
                "id": "load_members",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS member_id, 'rose' AS email, 'EU' AS region"},
                "outputs": ["members"],
                "execution": {
                    "trigger": {"type": "manual"},
                    "runtime": {"platform": "gcp" if target == "gcs" else target},
                },
            }
        ],
        "exposes": [expose],
    }
    if grants:
        contract["accessPolicy"] = {"grants": [{"principal": _ANALYSTS, "permissions": ["read"]}]}
    return contract


def _write(tmp_path: Path, contract: Dict[str, Any], name: str = "c.fluid.yaml") -> str:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


def _flat(capsys: pytest.CaptureFixture) -> str:
    captured = capsys.readouterr()
    return " ".join((captured.out + " " + captured.err).split())


# ── rowLevelPolicy: refused on AWS and GCP ────────────────────────────────

_REFUSAL = "declares policy.privacy.rowLevelPolicy, which the {label} emitter does not map yet"
_LABELS = {"aws": "AWS", "gcp": "GCP", "gcs": "GCP"}


def _with_row_level(target: str) -> Dict[str, Any]:
    return _contract(target, policy={"privacy": {"rowLevelPolicy": _ROW_LEVEL}})


@pytest.mark.parametrize("target", CLOUDS)
def test_the_refusal_names_the_expose_and_the_field_that_works(target):
    contract = _with_row_level(target)
    errors, _warnings = validate_governance(contract)
    text = " ".join(errors)
    assert _REFUSAL.format(label=_LABELS[target]) in text
    assert "exposes[members]" in text
    assert "policy.authz.rowFilters" in text
    assert "BigQuery" in text and "Lake Formation" in text


@pytest.mark.parametrize("target", CLOUDS)
def test_the_emitter_helper_raises_the_same_refusal_with_a_stable_kind(target):
    exposure = _with_row_level(target)["exposes"][0]
    with pytest.raises(UnsupportedBindingError) as caught:
        refuse_row_level_policy(exposure, 0, "aws" if target == "aws" else "gcp")
    assert caught.value.kind == f"{'aws' if target == 'aws' else 'gcp'}-governance-unmapped"


@pytest.mark.parametrize("target", CLOUDS)
def test_validate_refuses_it(tmp_path, capsys, target):
    code = main(["validate", _write(tmp_path, _with_row_level(target))])
    assert code != 0
    assert _REFUSAL.format(label=_LABELS[target]) in _flat(capsys)


@pytest.mark.parametrize("target", CLOUDS)
def test_plan_refuses_it(tmp_path, capsys, target):
    code = main(["plan", _write(tmp_path, _with_row_level(target)), "--out", str(tmp_path / "p")])
    assert code != 0
    assert _REFUSAL.format(label=_LABELS[target]) in _flat(capsys)
    assert not (tmp_path / "p").exists()


@pytest.mark.parametrize("target", CLOUDS)
def test_generate_iac_refuses_it_and_writes_no_module(tmp_path, capsys, target):
    out = tmp_path / "iac"
    code = main(["generate", "iac", _write(tmp_path, _with_row_level(target)), "--out", str(out)])
    assert code != 0
    assert _REFUSAL.format(label=_LABELS[target]) in _flat(capsys)
    assert not (out / "main.tf.json").exists()


@pytest.mark.parametrize("target", CLOUDS)
def test_apply_refuses_it_before_anything_is_planned_on_the_cloud(
    tmp_path, capsys, monkeypatch, target
):
    from fluid_build.iac import runner

    # The refusal comes from the emitter, which runs after apply has found `tofu`: stand in
    # for the binary, so the test reads the same on a machine without it. Nothing is run.
    monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
    path = _write(tmp_path, _with_row_level(target))
    code = main(["apply", path, "--mode", "dry-run", "--yes"])
    assert code != 0
    out = _flat(capsys)
    assert _REFUSAL.format(label=_LABELS[target]) in out
    assert "opentofu_plan_failed" not in out


def test_a_contract_that_uses_row_filters_instead_is_not_refused(tmp_path):
    policy = {
        "authz": {
            "readers": [_ANALYSTS],
            "rowFilters": [{"principal": _ANALYSTS, "where": "region = 'EU'"}],
        }
    }
    contract = _contract("gcp", policy=policy, grants=True)
    errors, _warnings = validate_governance(contract)
    assert errors == []
    out = tmp_path / "iac"
    assert main(["generate", "iac", _write(tmp_path, contract), "--out", str(out)]) == 0
    assert "google_bigquery_row_access_policy" in (out / "main.tf.json").read_text()


@pytest.mark.parametrize("target", CLOUDS)
def test_an_expose_that_declares_no_row_level_policy_is_not_refused(target):
    errors, _warnings = validate_governance(_contract(target))
    assert errors == []


def test_a_row_level_policy_on_another_clouds_expose_is_not_this_clouds_refusal():
    contract = _with_row_level("aws")
    contract["exposes"].append(_contract("gcp")["exposes"][0] | {"exposeId": "other"})
    errors, _warnings = validate_governance(contract)
    assert len(errors) == 1 and "exposes[members]" in errors[0]


# ── the notes ────────────────────────────────────────────────────────────

_LOCAL_ALL = {
    "authz": {
        "readers": [_ANALYSTS],
        "writers": [_ANALYSTS],
        "columnRestrictions": [{"principal": _ANALYSTS, "columns": ["email"], "access": "deny"}],
        "rowFilters": [{"principal": _ANALYSTS, "where": "region = 'EU'"}],
    },
    "privacy": {"rowLevelPolicy": _ROW_LEVEL},
}


def test_a_local_expose_is_told_what_a_local_file_cannot_hold():
    contract = _contract(
        "local", policy=_LOCAL_ALL, grants=True, lifecycle={"retention": "P90D", "expire": True}
    )
    notes = governance_notes(contract)
    assert len(notes) == 2
    assert notes[0] == (
        "exposes[members]: a local apply holds no access control, because a local file has no "
        "principals: nothing enforces accessPolicy.grants, policy.authz.writers, "
        "policy.privacy.rowLevelPolicy on a local file; policy.authz.columnRestrictions, "
        "policy.authz.rowFilters, policy.authz.readers are enforced only when the MCP output "
        "port serves the file."
    )
    assert notes[1] == (
        "exposes[members]: lifecycle.expire does not apply to a local file, so nothing deletes "
        "it after the retention. Remove old files with your own job."
    )


def test_a_local_expose_with_nothing_declared_gets_no_note():
    assert governance_findings(_contract("local")) == []
    assert governance_findings(_contract("local", lifecycle={"retention": "P90D"})) == []


@pytest.mark.parametrize(
    "target, field, expected",
    [
        (
            "aws",
            "readers",
            "exposes[members]: AWS grants no table access from policy.authz.readers. "
            "governance.lakeFormation.grants give access.",
        ),
        (
            "aws",
            "writers",
            "exposes[members]: AWS grants no table access from policy.authz.writers. "
            "governance.lakeFormation.grants give access.",
        ),
        (
            "gcp",
            "readers",
            "exposes[members]: GCP grants no table access from policy.authz.readers. "
            "accessPolicy.grants give access; readers only narrow a column restriction or a "
            "row filter on this cloud.",
        ),
        (
            "gcp",
            "writers",
            "exposes[members]: GCP grants no table access from policy.authz.writers. "
            "accessPolicy.grants give access.",
        ),
    ],
)
def test_readers_and_writers_alone_are_noted_on_aws_and_gcp(target, field, expected):
    contract = _contract(target, policy={"authz": {field: [_ANALYSTS]}})
    assert governance_notes(contract) == [expected]


def test_gcp_readers_that_narrow_a_restriction_or_a_filter_are_not_noted():
    for authz in (
        {
            "readers": [_ANALYSTS],
            "columnRestrictions": [
                {"principal": _ANALYSTS, "columns": ["email"], "access": "deny"}
            ],
        },
        {
            "readers": [_ANALYSTS],
            "rowFilters": [{"principal": _ANALYSTS, "where": "region = 'EU'"}],
        },
    ):
        assert governance_notes(_contract("gcp", policy={"authz": authz})) == []


def test_aws_readers_are_noted_even_beside_a_restriction_because_no_grant_reads_them():
    authz = {
        "readers": [_ANALYSTS],
        "columnRestrictions": [{"principal": _ANALYSTS, "columns": ["email"], "access": "deny"}],
    }
    notes = governance_notes(_contract("aws", policy={"authz": authz}, lake_formation=True))
    assert len(notes) == 1 and "policy.authz.readers" in notes[0]


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_each_note_has_a_fix(target):
    policy = _LOCAL_ALL if target == "local" else {"authz": {"writers": [_ANALYSTS]}}
    found = governance_findings(_contract(target, policy=policy))
    assert found and all(note and fix for note, fix in found)


# ── validate: a note, never a warning; strict and ship stay green ──────────


def _noted_contract(target: str) -> Dict[str, Any]:
    if target == "local":
        return _contract(
            "local", policy=_LOCAL_ALL, grants=True, lifecycle={"retention": "P90D", "expire": True}
        )
    return _contract(target, policy={"authz": {"readers": [_ANALYSTS], "writers": [_ANALYSTS]}})


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_validate_notes_it_and_strict_still_passes(tmp_path, capsys, target):
    path = _write(tmp_path, _noted_contract(target))
    assert main(["validate", path]) == 0
    out = _flat(capsys)
    assert "Valid FLUID contract" in out and "Validation Notes:" in out
    assert "warning(s)" not in out
    assert main(["validate", path, "--strict"]) == 0
    out = _flat(capsys)
    assert "Validation Notes:" in out and "treated as errors" not in out


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_validate_json_reports_it_under_notes_and_not_under_warnings(tmp_path, capsys, target):
    contract = _noted_contract(target)
    path = _write(tmp_path, contract)
    assert main(["validate", path, "--strict", "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] is True and report["errors"] == [] and report["warnings"] == []
    expected = governance_notes(contract)
    assert [n for n in report["notes"] if n in expected] == expected
    issue = next(i for i in report["issues"] if i["message"] == expected[0])
    assert issue["severity"] != "warning" and issue["fix"]


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_the_validate_stage_of_ship_does_not_fail_on_it(tmp_path, capsys, target):
    """``fluid ship`` bundles, then runs ``fluid validate <bundle> --strict``, by default."""
    from fluid_build.cli._ship_stages import ShipOptions, StageAction, _validate

    action = StageAction(num=2, name="validate")
    _validate(action, ShipOptions(contract="c.fluid.yaml"), None)  # type: ignore[arg-type]
    assert "--strict" in action.argv and action.argv[0] == "validate"

    path = _write(tmp_path, _noted_contract(target))
    bundle = tmp_path / "bundle.tgz"
    assert main(["bundle", path, "--format", "tgz", "--out", str(bundle)]) == 0
    capsys.readouterr()
    assert main(["validate", str(bundle), "--strict"]) == 0
    out = _flat(capsys)
    assert "[info]" in out and governance_notes(_noted_contract(target))[0] in out
    assert "treated as errors" not in out


# ── plan and apply print it ──────────────────────────────────────────────────


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_plan_prints_the_notes(tmp_path, capsys, target):
    path = _write(tmp_path, _noted_contract(target))
    assert main(["plan", path, "--out", str(tmp_path / "plan.json")]) == 0
    out = _flat(capsys)
    for note in governance_notes(_noted_contract(target)):
        assert f"Note: {note}" in out


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_the_printed_notes_do_not_change_the_plan_bytes(tmp_path, capsys, monkeypatch, target):
    from fluid_build.cli import plan as plan_cmd

    path = _write(tmp_path, _noted_contract(target))
    with_notes = tmp_path / "with.json"
    assert main(["plan", path, "--out", str(with_notes)]) == 0
    capsys.readouterr()
    monkeypatch.setattr(plan_cmd, "print_governance_notes", lambda contract: None)
    without_notes = tmp_path / "without.json"
    assert main(["plan", path, "--out", str(without_notes)]) == 0
    plans = [json.loads(p.read_text(encoding="utf-8")) for p in (with_notes, without_notes)]
    for plan in plans:
        plan.pop("generated_at")
    assert plans[0] == plans[1] and plans[0]["planDigest"].startswith("sha256:")


def test_apply_prints_the_local_notes_and_still_applies(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path, _noted_contract("local"))
    assert main(["apply", path, "--mode", "amend-and-build", "--yes"]) == 0
    out = _flat(capsys)
    for note in governance_notes(_noted_contract("local")):
        assert f"Note: {note}" in out
    assert (tmp_path / "out" / "members.parquet").exists()


# ── AWS accessPolicy without Lake Formation grants: said at plan and apply ──


def _aws_access_only() -> Dict[str, Any]:
    return _contract("aws", grants=True)


def test_plan_and_apply_print_the_warning_validate_gives_for_aws_access_policy(tmp_path, capsys):
    from fluid_build.iac.governance_validation import aws_access_warnings

    contract = _aws_access_only()
    expected = aws_access_warnings(contract)
    assert (
        len(expected) == 1
        and "accessPolicy.grants are not enforced on aws binding(s) members" in expected[0]
    )
    _errors, warnings = validate_governance(contract)
    assert expected == [w for w in warnings if "accessPolicy.grants" in w]

    path = _write(tmp_path, contract)
    assert main(["plan", path, "--out", str(tmp_path / "plan.json")]) == 0
    assert f"Warning: {expected[0]}" in _flat(capsys)
    main(["apply", path, "--mode", "dry-run", "--yes"])
    assert f"Warning: {expected[0]}" in _flat(capsys)


def test_the_aws_warning_is_not_printed_when_the_binding_has_lake_formation_grants(
    tmp_path, capsys
):
    from fluid_build.iac.governance_validation import aws_access_warnings

    assert aws_access_warnings(_contract("aws", grants=True, lake_formation=True)) == []
    assert aws_access_warnings(_contract("gcp", grants=True)) == []
    assert aws_access_warnings(_contract("aws")) == []


# ── policy-apply: what it did not apply, with the exit code unchanged ──────


def _compile(tmp_path: Path, contract: Dict[str, Any]) -> str:
    out = tmp_path / "bindings.json"
    assert main(["policy", "compile", _write(tmp_path, contract), "--out", str(out)]) == 0
    return str(out)


@pytest.mark.parametrize("mode", ["check", "enforce"])
def test_policy_apply_on_gcp_says_it_applied_nothing_and_exits_zero(tmp_path, capsys, mode):
    bindings = _compile(tmp_path, _contract("gcp", grants=True))
    capsys.readouterr()
    assert main(["policy-apply", bindings, "--mode", mode]) == 0
    out = _flat(capsys)
    assert "Note: no bindings were applied by this command." in out
    assert "GCP IAM is provisioned declaratively by `fluid apply`" in out


@pytest.mark.parametrize("mode", ["check", "enforce"])
def test_policy_apply_on_aws_names_what_fluid_apply_does_write(tmp_path, capsys, mode):
    bindings = _compile(tmp_path, _contract("aws", grants=True))
    capsys.readouterr()
    assert main(["policy-apply", bindings, "--mode", mode]) == 0
    out = _flat(capsys)
    assert "'aws' provider has no standalone policy applier" in out
    assert "only as the binding's governance.lakeFormation grants" in out
    assert "applied during `fluid apply` (stage 7)" not in out


# ── one emitter refuses only its own cloud's exposes ──────────────────────────


def test_each_emitter_leaves_the_other_clouds_expose_alone():
    from fluid_build.iac import IAC_PLUGINS

    mixed = _with_row_level("aws")
    mixed["exposes"].append(_contract("gcp")["exposes"][0] | {"exposeId": "other"})
    # The GCP emitter writes the gcp expose only: the AWS expose's refusal is the AWS emitter's.
    assert IAC_PLUGINS["gcp"].emit(mixed)
    with pytest.raises(UnsupportedBindingError, match="aws|AWS"):
        IAC_PLUGINS["aws"].emit(mixed)


def test_an_iceberg_table_in_lakekeeper_may_declare_it_because_a_query_engine_enforces_it():
    contract = _with_row_level("aws")
    binding = contract["exposes"][0]["binding"]
    binding.update(format="iceberg")
    binding["location"] = {
        "catalog": "lakekeeper",
        "uri": "https://lakekeeper.example.org/catalog",
        "warehouse": "club",
        "database": "club",
        "table": "members",
    }
    assert row_level_policy_errors(contract) == []


def row_level_policy_errors(contract: Dict[str, Any]) -> List[str]:
    from fluid_build.iac.governance_notes import row_level_policy_refusals

    return [str(refusal) for _index, refusal in row_level_policy_refusals(contract)]


# ── grants that name another expose are not this expose's ─────────────────────


def test_a_grant_scoped_to_a_cloud_expose_is_not_noted_on_a_sibling_local_expose():
    contract = _contract("local", policy={"authz": {"writers": [_ANALYSTS]}})
    contract["exposes"][0]["exposeId"] = "files"
    contract["exposes"].append(_contract("gcp", grants=True)["exposes"][0])
    contract["accessPolicy"] = {
        "grants": [
            {
                "principal": _ANALYSTS,
                "permissions": ["read"],
                "resources": ["$.exposes[?(@.exposeId=='members')]"],
            }
        ]
    }
    notes = governance_notes(contract)
    assert len(notes) == 1 and "accessPolicy.grants" not in notes[0]
    assert "policy.authz.writers" in notes[0]


# ── policy-apply by a provider alias, and the AWS warning for a refused expose ──


@pytest.mark.parametrize("alias", ["aws", "AWS", "s3", "glue"])
def test_the_aws_policy_apply_text_follows_the_provider_aliases(alias):
    from fluid_build.cli.policy_apply import _no_applier_text

    assert "only as the binding's governance.lakeFormation grants" in _no_applier_text(alias)


def test_an_aws_expose_the_emitter_refuses_is_not_also_reported_as_an_access_gap():
    from fluid_build.iac.governance_validation import aws_access_warnings

    contract = _contract(
        "aws",
        grants=True,
        policy={
            "authz": {
                "columnRestrictions": [
                    {"principal": _ANALYSTS, "columns": ["email"], "access": "deny"}
                ]
            }
        },
    )
    errors, warnings = validate_governance(contract)
    assert errors, "a restriction with no Lake Formation grant is refused"
    assert (
        aws_access_warnings(contract) == [w for w in warnings if "accessPolicy.grants" in w] == []
    )


def test_a_contract_the_note_helpers_cannot_read_costs_the_text_and_not_the_plan(monkeypatch):
    from fluid_build.cli import plan as plan_cmd
    from fluid_build.iac import governance_notes as notes_module

    def boom(contract):
        raise TypeError("unreadable")

    monkeypatch.setattr(notes_module, "governance_notes", boom)
    plan_cmd.print_governance_notes(_noted_contract("local"))


# ── an exposeId is contract text: no control character reaches a message as written ──

_HOSTILE_ID = "m\x1b[31m\nforged\x07"


def _hostile(target: str, **kwargs: Any) -> Dict[str, Any]:
    contract = _contract(target, **kwargs)
    contract["exposes"][0]["exposeId"] = _HOSTILE_ID
    return contract


def _clean(text: str) -> bool:
    return not any(ch in text for ch in ("\x1b", "\x07", "\n", "\r"))


@pytest.mark.parametrize("target", CLOUDS)
def test_the_refusal_spells_a_control_character_in_the_expose_id(target):
    contract = _hostile(target, policy={"privacy": {"rowLevelPolicy": _ROW_LEVEL}})
    errors, _warnings = validate_governance(contract)
    text = " ".join(errors)
    assert errors and _clean(text) and "\\x1b" in text
    exposure = contract["exposes"][0]
    with pytest.raises(UnsupportedBindingError) as caught:
        refuse_row_level_policy(exposure, 0, "aws" if target == "aws" else "gcp")
    assert _clean(str(caught.value)) and "\\x1b" in str(caught.value)


@pytest.mark.parametrize("target", ["local", "aws", "gcp"])
def test_the_notes_spell_a_control_character_in_the_expose_id(target):
    contract = _hostile(
        target, policy=_LOCAL_ALL if target == "local" else {"authz": {"writers": [_ANALYSTS]}}
    )
    found = governance_findings(contract)
    assert found
    for note, fix in found:
        assert _clean(note) and _clean(fix) and "\\x1b" in note


def test_the_aws_access_warning_spells_a_control_character_in_the_expose_id():
    from fluid_build.iac.governance_validation import aws_access_warnings

    warnings = aws_access_warnings(_hostile("aws", grants=True))
    assert len(warnings) == 1 and _clean(warnings[0]) and "\\x1b" in warnings[0]
