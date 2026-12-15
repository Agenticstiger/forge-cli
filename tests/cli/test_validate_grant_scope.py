# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` warns on an accessPolicy grant whose scope it cannot read.

``fluid policy compile`` binds such a grant to no expose, on every platform, so the
contract reads as granting access that nothing grants. Only GCP and Databricks (whose
emitters refuse the grant) and a Kafka topic (whose own warning names it) used to say
so; a Snowflake, AWS or local contract passed ``--strict`` in silence.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.schema_manager import FluidSchemaManager

UNREADABLE = "contract_grant_scope_unreadable"
READER = "group:readers@example.com"

BINDINGS: Dict[str, Dict[str, Any]] = {
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "LIBRARY", "schema": "LENDING", "table": "LOANS"},
    },
    "aws": {
        "platform": "aws",
        "format": "athena_table",
        "location": {"database": "library", "table": "loans", "region": "eu-west-1"},
    },
    "local": {
        "platform": "local",
        "format": "parquet",
        "location": {"path": "runtime/out/loans.parquet"},
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "library", "dataset": "lending", "table": "loans"},
    },
    "databricks": {
        "platform": "databricks",
        "format": "delta_table",
        "location": {"database": "main", "schema": "lending", "table": "loans"},
    },
    "kafka": {"platform": "kafka", "format": "kafka_topic", "location": {"topic": "loans"}},
}


def _contract(platforms: List[str], *grants: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans_v1",
        "name": "Loans",
        "domain": "library",
        "metadata": {"owner": {"team": "library"}},
        "accessPolicy": {"grants": list(grants)},
        "exposes": [
            {
                "exposeId": f"loans_{platform}",
                "kind": "topic" if platform == "kafka" else "table",
                "binding": copy.deepcopy(BINDINGS[platform]),
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
            for platform in platforms
        ],
    }


def _grant(resources: Any, principal: str = READER, **extra: Any) -> Dict[str, Any]:
    return {"principal": principal, "permissions": ["read"], "resources": resources, **extra}


def _scope_warnings(contract: Dict[str, Any]) -> List[str]:
    result = FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)
    return [w for w in result.warnings if result.issue_meta[w][0] == UNREADABLE]


@pytest.mark.parametrize("platform", ["snowflake", "aws", "local"])
@pytest.mark.parametrize(
    "resources, shown",
    [
        # The schema's own example of a resources entry.
        (["$.exposes[?(@.kind=='table')]"], "\"$.exposes[?(@.kind=='table')]\""),
        (["$.exposes[0]"], "'$.exposes[0]'"),
        ([], "an empty resources list"),
    ],
    ids=["kind-filter", "index", "empty-list"],
)
def test_an_unreadable_scope_is_a_warning_on_every_platform(platform, resources, shown):
    (warning,) = _scope_warnings(_contract([platform], _grant(resources)))
    assert warning.startswith(f"accessPolicy.grants[0] ('{READER}') is scoped with {shown}, ")
    assert "fluid policy compile binds it to no expose" in warning
    assert "$.exposes[?(@.exposeId=='<id>')]" in warning


def test_a_write_grant_is_named_too():
    grant = _grant(["$.exposes[0]"], "group:cataloguers@example.com", permissions=["write"])
    (warning,) = _scope_warnings(_contract(["snowflake"], _grant(None), grant))
    assert warning.startswith("accessPolicy.grants[1] ('group:cataloguers@example.com')")


@pytest.mark.parametrize(
    "resources",
    [None, ["$.exposes[*]"], ["$.exposes"], ["$.exposes[?(@.exposeId=='loans_snowflake')]"]],
    ids=["absent", "star", "bare", "by-id"],
)
def test_a_readable_scope_says_nothing(resources):
    assert _scope_warnings(_contract(["snowflake"], _grant(resources))) == []


@pytest.mark.parametrize("platforms", [["gcp"], ["databricks"], ["gcp", "snowflake"]])
def test_beside_an_emitter_refusal_the_grant_is_still_named(platforms):
    """GCP and Databricks refuse such a grant only on the exposes they place one on."""
    (warning,) = _scope_warnings(_contract(platforms, _grant(["$.exposes[0]"])))
    assert warning.startswith(f"accessPolicy.grants[0] ('{READER}') is scoped with '$.exposes[0]'")


def test_a_kafka_only_contract_leaves_it_to_the_topic_warning():
    assert _scope_warnings(_contract(["kafka"], _grant(["$.exposes[0]"]))) == []


def test_a_kafka_topic_warning_that_names_the_grant_is_not_repeated():
    contract = _contract(["kafka", "snowflake"], _grant(["$.exposes[0]"]))
    result = FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)
    events = [result.issue_meta[w][0] for w in result.warnings if READER in w]
    assert events == ["contract_topic_grant_not_enforced"]


def test_validate_strict_fails_on_it(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    contract = _contract(["snowflake"], _grant(["$.exposes[?(@.kind=='table')]"]))
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), "utf-8")
    assert main(["validate", "contract.fluid.yaml"]) == 0
    capsys.readouterr()
    assert main(["validate", "contract.fluid.yaml", "--strict"]) != 0
    out = capsys.readouterr()
    assert "binds it to no expose" in out.out + out.err


def test_each_unreadable_grant_is_named_even_for_one_principal():
    """The topic warning names one grant; another of the same principal still gets its own."""
    contract = _contract(["kafka", "snowflake"], _grant(["$.exposes[0]"]), _grant([]))
    result = FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)
    named = [(result.issue_meta[w][0], w) for w in result.warnings if READER in w]
    assert [event for event, _ in named] == ["contract_topic_grant_not_enforced", UNREADABLE]
    assert named[1][1].startswith(f"accessPolicy.grants[1] ('{READER}') is scoped with an empty")


@pytest.mark.parametrize("binding", ["snowflake", ["snowflake"]])
def test_a_binding_that_is_not_a_mapping_does_not_break_the_check(binding):
    """The schema reports such a binding; the scope check must not add a crash of its own."""
    contract = _contract(["snowflake"], _grant(["$.exposes[0]"]))
    contract["exposes"][0]["binding"] = binding
    result = FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)
    assert not [e for e in result.errors if "Validation failed with error" in e]
