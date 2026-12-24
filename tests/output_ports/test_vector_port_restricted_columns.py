# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column that a restriction or a masking rule names is no embedding target of the vector port."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import main
from fluid_build.copilot.agents.ai_ready_agent import enforce_ai_ready
from fluid_build.output_ports.mcp.drivers.base import EngineDriver
from fluid_build.output_ports.vector import (
    build_rag_manifest,
    compile_pgvector_ddl,
    compile_vector_port,
    validate_vector_binding,
)
from fluid_build.policy.column_selection import ColumnSelectionError

pytestmark = pytest.mark.unit

LABEL = "ai-embeddable"


def _contract(policy: Optional[Dict[str, Any]] = None, *, labelled: bool = True) -> Dict[str, Any]:
    labels = {"labels": {LABEL: "true"}} if labelled else {}
    schema: List[Dict[str, Any]] = [
        {"name": "bed_id", "type": "bigint", "description": "The bed."},
        {"name": "story", "type": "text", "description": "How the bed came about.", **labels},
        {
            "name": "Remarks",
            "type": "text",
            "description": "What the gardeners say.",
            "tags": ["gardeners-only"],
            "fields": [{"name": "author", "type": "text"}],
            **labels,
        },
    ]
    expose: Dict[str, Any] = {
        "exposeId": "bed_stories",
        "kind": "table",
        "binding": {
            "platform": "pgvector",
            "format": "pgvector_table",
            "location": {"database": "garden", "schema": "public", "table": "beds"},
            "vectorConfig": {
                "dimensions": 384,
                "embeddingModel": "garden-model",
                "sourceKeyColumn": "bed_id",
            },
        },
        "contract": {"schema": schema},
    }
    if policy is not None:
        expose["policy"] = policy
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Beds",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "exposes": [expose],
    }


def _restriction(access: str = "deny", **selects: Any) -> Dict[str, Any]:
    entry = {"principal": "group:interns", "access": access, **selects}
    return {"authz": {"columnRestrictions": [entry]}}


RESTRICTED = {
    "denied": _restriction(columns=["Remarks"]),
    "masked for a group": _restriction("mask", columns=["Remarks"]),
    "allowed for a group": _restriction("allow", columns=["Remarks"]),
    "in other letters": _restriction(columns=["REMARKS"]),
    "by tag": _restriction(tag="gardeners-only"),
    "by a nested field": _restriction(columns=["Remarks.author"]),
    "by a masking rule": {"privacy": {"masking": [{"column": "Remarks", "strategy": "hash"}]}},
}
UNREADABLE = {
    "a tag that no column carries": _restriction(tag="visitors"),
    "a name that is no column": _restriction(columns=["harvest"]),
    "a restriction that is no mapping": {"authz": {"columnRestrictions": ["Remarks"]}},
    "a masking that is no list": {"privacy": {"masking": {"column": "Remarks"}}},
    "an authz that is a list": {"authz": [_restriction(columns=["Remarks"])["authz"]]},
    "a policy that is a list": [_restriction(columns=["Remarks"])],
    "a policy that is a text": "deny Remarks",
}


@pytest.mark.parametrize("policy", RESTRICTED.values(), ids=list(RESTRICTED))
def test_a_label_on_a_restricted_column_is_an_error_that_names_it(policy: Dict[str, Any]) -> None:
    contract = _contract(policy)
    [error] = validate_vector_binding(contract)[0]
    assert "'bed_stories'" in error and "'Remarks'" in error and LABEL in error
    assert "'story'" not in error
    for write in (compile_vector_port, compile_pgvector_ddl, build_rag_manifest):
        with pytest.raises(ValueError, match="'Remarks'"):
            write(contract)


@pytest.mark.parametrize("policy", UNREADABLE.values(), ids=list(UNREADABLE))
def test_a_rule_whose_columns_cannot_be_told_stops_the_port(policy: Dict[str, Any]) -> None:
    [error] = validate_vector_binding(_contract(policy))[0]
    assert "'bed_stories'" in error and ": policy" in error
    with pytest.raises(ValueError, match="'bed_stories'"):
        compile_vector_port(_contract(policy))


@pytest.mark.parametrize("policy", [None, {}, *RESTRICTED.values(), *UNREADABLE.values()])
def test_a_restriction_stops_nothing_where_no_column_is_labelled(policy: Any) -> None:
    assert validate_vector_binding(_contract(policy, labelled=False))[0] == []


@pytest.mark.parametrize("spelled", [" Remarks", "Remarks ", "Remarks\n", "\tRemarks"])
@pytest.mark.parametrize("by", ["tag", "name", "masking"])
def test_a_name_with_spaces_around_it_is_restricted_too(spelled: str, by: str) -> None:
    policy = {
        "tag": _restriction(tag="gardeners-only"),
        "name": _restriction(columns=[spelled]),
        "masking": {"privacy": {"masking": [{"column": spelled, "strategy": "hash"}]}},
    }[by]
    contract = _contract(policy)
    contract["exposes"][0]["contract"]["schema"][2]["name"] = spelled
    [error] = validate_vector_binding(contract)[0]
    assert "'Remarks'" in error
    unlabelled = _contract(policy, labelled=False)
    unlabelled["exposes"][0]["contract"]["schema"][2]["name"] = spelled
    assert enforce_ai_ready(unlabelled).embeddable_columns == ["bed_stories:story"]


@pytest.mark.parametrize("name", ["bed_id", "BED_ID", " bed_id ", '"bed_id"', "`bed_id`"])
def test_a_restricted_source_key_is_an_error_that_names_it(name: str) -> None:
    contract = _contract(_restriction(columns=["bed_id"]))
    contract["exposes"][0]["binding"]["vectorConfig"]["sourceKeyColumn"] = name
    [error] = validate_vector_binding(contract)[0]
    assert "sourceKeyColumn" in error and repr(name.strip()) in error
    with pytest.raises(ValueError, match="sourceKeyColumn"):
        compile_vector_port(contract)


def test_a_source_key_inside_a_restricted_column_is_an_error() -> None:
    contract = _contract(_restriction(columns=["Remarks"]))
    expose = contract["exposes"][0]
    del expose["contract"]["schema"][2]["labels"]
    expose["binding"]["vectorConfig"]["sourceKeyColumn"] = "Remarks.author"
    [error] = validate_vector_binding(contract)[0]
    assert "sourceKeyColumn" in error and "'Remarks.author'" in error


def test_a_restriction_on_another_column_changes_no_file() -> None:
    plain, restricted = _contract(), _contract(_restriction(columns=["planted_on"]))
    for contract in (plain, restricted):
        contract["exposes"][0]["contract"]["schema"].append({"name": "planted_on", "type": "date"})
    assert validate_vector_binding(restricted)[0] == []
    assert compile_vector_port(restricted) == compile_vector_port(plain)
    [target] = compile_vector_port(plain).targets
    assert [column["name"] for column in target.embeddable_columns] == ["story", "Remarks"]


@pytest.mark.parametrize("policy", RESTRICTED.values(), ids=list(RESTRICTED))
def test_the_agent_labels_no_restricted_column(policy: Dict[str, Any]) -> None:
    contract = _contract(policy, labelled=False)
    report = enforce_ai_ready(contract)
    labelled = {
        column["name"]
        for column in contract["exposes"][0]["contract"]["schema"]
        if LABEL in (column.get("labels") or {})
    }
    assert labelled == {"story"}
    assert report.embeddable_columns == ["bed_stories:story"]


@pytest.mark.parametrize("policy", UNREADABLE.values(), ids=list(UNREADABLE))
def test_the_agent_labels_nothing_where_the_restricted_columns_cannot_be_told(
    policy: Dict[str, Any],
) -> None:
    contract = _contract(policy, labelled=False)
    assert enforce_ai_ready(contract).embeddable_columns == []
    assert LABEL not in json.dumps(contract)


@pytest.mark.parametrize("policy", RESTRICTED.values(), ids=list(RESTRICTED))
def test_the_mcp_port_drops_the_column(policy: Dict[str, Any]) -> None:
    restricted = EngineDriver._compute_restricted_columns(_contract(policy)["exposes"][0])
    assert "Remarks" in restricted and "story" not in restricted


@pytest.mark.parametrize("policy", UNREADABLE.values(), ids=list(UNREADABLE))
def test_the_mcp_port_serves_no_expose_whose_restrictions_cannot_be_read(policy: Any) -> None:
    with pytest.raises(ColumnSelectionError):
        EngineDriver._compute_restricted_columns(_contract(policy)["exposes"][0])


def _run(*arguments: str) -> int:
    try:
        return int(main(list(arguments)) or 0)
    except SystemExit as exc:
        return int(exc.code or 0)


def test_the_commands_stop_and_name_the_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("contract.json").write_text(json.dumps(_contract(RESTRICTED["denied"])), encoding="utf-8")
    assert _run("generate", "vector", "contract.json", "--out", "vector") != 0
    assert "'Remarks'" in "".join(capsys.readouterr())
    assert not Path("vector").exists()
    assert _run("validate", "contract.json") != 0
    assert "'Remarks'" in "".join(capsys.readouterr())
