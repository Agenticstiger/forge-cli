# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two exposes of one table: what forge picks itself leaves out what either restricts, and the
commands name an output port that can hand on what the other expose restricts."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.cli import main as cli_main
from fluid_build.copilot.agents.ai_ready_agent import _never_embedded
from fluid_build.output_ports.mcp.drivers.base import EngineDriver
from fluid_build.output_ports.vector import (
    compile_vector_port,
    embedded_columns,
    validate_vector_binding,
)
from fluid_build.policy.column_selection import ColumnSelectionError, restricted_columns
from fluid_build.policy.shared_table import restricted_on_table, shared_table_warnings
from fluid_build.profiler import references

pytestmark = pytest.mark.unit

GARDEN = {"database": "garden", "schema": "public", "table": "beds"}


def _expose(name: str, platform: str, location: Any, *denied: str) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": platform, "format": f"{platform}_table", "location": location},
        "contract": {
            "schema": [
                {"name": "bed", "type": "string"},
                {"name": "story", "type": "string", "labels": {"ai-embeddable": "true"}},
                {
                    "name": "address",
                    "type": "struct",
                    "fields": [{"name": "city", "type": "string"}],
                },
            ]
        },
    }
    if platform == "pgvector":
        expose["binding"]["vectorConfig"] = {"dimensions": 8}
    if denied:
        rule = {"principal": "group:interns", "access": "deny", "columns": list(denied)}
        expose["policy"] = {"authz": {"columnRestrictions": [rule]}}
    return expose


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": "garden.beds", "name": "Beds", "exposes": list(exposes)}


SAME = {
    "one spelling": ("postgres", GARDEN, "postgres", GARDEN),
    "pgvector": ("postgres", GARDEN, "pgvector", GARDEN),
    "default schema": ("postgres", GARDEN, "pgvector", {"database": "garden", "table": "beds"}),
    "letter case": ("snowflake", GARDEN, "snowflake", {**GARDEN, "table": "BEDS"}),
    "dotted name": ("snowflake", GARDEN, "snowflake", {"table": "garden.public.beds"}),
    "a file": ("local", {"path": "beds.csv"}, "local", {"path": "./beds.csv", "table": "b"}),
    "host on one": ("postgres", GARDEN, "postgres", {**GARDEN, "host": "a"}),
    "name": (
        "postgres",
        GARDEN,
        "postgres",
        {"database": "garden", "schema": "public", "name": "beds"},
    ),
    "bigquery": (
        "gcp",
        {"project": "garden", "dataset": "plots", "table": "beds"},
        "bigquery",
        {"project": "garden", "dataset": "plots", "table": "beds"},
    ),
}
OTHER = {
    "table": ("postgres", GARDEN, "postgres", {**GARDEN, "table": "sheds"}),
    "schema": ("postgres", GARDEN, "postgres", {**GARDEN, "schema": "archive"}),
    "database": ("postgres", GARDEN, "postgres", {**GARDEN, "database": "gym"}),
    "a view": ("snowflake", GARDEN, "snowflake", {**GARDEN, "table": None, "view": "beds_open"}),
    "quoted name": ("postgres", {**GARDEN, "table": '"Beds"'}, "postgres", GARDEN),
    "case, bigquery": (
        "gcp",
        {"project": "garden", "dataset": "plots", "table": "beds"},
        "gcp",
        {"project": "garden", "dataset": "plots", "table": "Beds"},
    ),
    "another file": ("local", {"path": "beds.csv"}, "local", {"path": "sheds.csv"}),
    "a database file": (
        "local",
        {"path": "garden.duckdb", "table": "beds"},
        "local",
        {"path": "garden.duckdb", "table": "sheds"},
    ),
    "host": ("postgres", {**GARDEN, "host": "a"}, "postgres", {**GARDEN, "host": "b"}),
    "account": ("snowflake", {**GARDEN, "account": "a"}, "snowflake", {**GARDEN, "account": "b"}),
    "no table": (
        "postgres",
        {"database": "garden", "schema": "public"},
        "postgres",
        {"database": "garden", "schema": "public"},
    ),
    "no location": ("postgres", None, "postgres", None),
}


@pytest.mark.parametrize("bindings", SAME.values(), ids=list(SAME))
def test_a_restriction_holds_for_the_other_expose_of_the_table(bindings: Any) -> None:
    first, second = _expose("raw", *bindings[:2], "story"), _expose("open", *bindings[2:])
    found = restricted_on_table(second, [first, second])
    assert found == {"story": "exposes[raw].policy.authz.columnRestrictions[0], on the same table,"}
    assert restricted_on_table(first, [first, second]) == restricted_columns(first)


@pytest.mark.parametrize("bindings", OTHER.values(), ids=list(OTHER))
def test_another_table_keeps_its_own_rules(bindings: Any) -> None:
    first, second = _expose("raw", *bindings[:2], "story"), _expose("open", *bindings[2:])
    assert restricted_on_table(second, [first, second]) == {}


def test_a_nested_field_counts_for_its_column_and_the_own_rule_is_named_first() -> None:
    first = _expose("raw", "postgres", GARDEN, "address.city", "story")
    second = _expose("open", "postgres", GARDEN, "story")
    found = restricted_on_table(second, [first, second])
    assert set(found) == {"address", "address.city", "story"}
    assert found["story"] == "policy.authz.columnRestrictions[0]"


def test_a_rule_of_the_other_expose_that_cannot_be_read_is_named() -> None:
    first = _expose("raw", "postgres", GARDEN, "harvest")
    second = _expose("open", "postgres", GARDEN)
    with pytest.raises(ColumnSelectionError, match=r"exposes\[raw\], which names the same table"):
        restricted_on_table(second, [first, second])


def _warned(contract: Any, **options: Any) -> str:
    [warning] = shared_table_warnings(contract, **options)
    return warning


@pytest.mark.parametrize("bindings", SAME.values(), ids=list(SAME))
def test_two_exposes_that_differ_are_named_once(bindings: Any) -> None:
    first, second = _expose("raw", *bindings[:2], "Story"), _expose("open", *bindings[2:])
    said = _warned(_contract(second, first), embedded=embedded_columns)
    assert "exposes[raw] and exposes[open] name one table, " in said and "beds" in said
    assert "exposes[raw] restricts 'story', and exposes[open] does not" in said
    assert "bind that expose to a view" in said


@pytest.mark.parametrize("bindings", OTHER.values(), ids=list(OTHER))
def test_two_tables_are_no_warning(bindings: Any) -> None:
    first, second = _expose("raw", *bindings[:2], "story"), _expose("open", *bindings[2:])
    assert shared_table_warnings(_contract(first, second)) == []


def test_exposes_that_restrict_the_same_column_are_no_warning() -> None:
    first = _expose("raw", "postgres", GARDEN, "story")
    second = _expose("open", "postgres", GARDEN)
    second["policy"] = {"privacy": {"masking": [{"column": "STORY", "strategy": "hash"}]}}
    assert shared_table_warnings(_contract(first, second)) == []


def test_a_column_the_other_expose_does_not_declare_is_no_warning() -> None:
    first = _expose("raw", "postgres", GARDEN, "story")
    second = _expose("open", "postgres", GARDEN)
    del second["contract"]["schema"][1]
    assert shared_table_warnings(_contract(first, second)) == []
    second["contract"] = {}
    assert "'story'" in _warned(_contract(first, second))


def test_a_rule_that_cannot_be_read_is_a_warning() -> None:
    first = _expose("raw", "postgres", GARDEN, "harvest")
    second = _expose("open", "postgres", GARDEN)
    assert "a rule of exposes[raw] cannot be read" in _warned(_contract(first, second))


@pytest.mark.parametrize("contract", [None, {}, {"exposes": None}, {"exposes": ["x", None, {}]}])
def test_a_contract_of_another_shape_is_no_error(contract: Any) -> None:
    assert shared_table_warnings(contract) == []


def test_a_path_in_a_rule_that_no_schema_explains_is_named() -> None:
    first = _expose("raw", "postgres", GARDEN, "t.story")
    first["contract"] = {}
    second = _expose("open", "postgres", GARDEN)
    assert "names 't.story'" in _warned(_contract(first, second))


def test_a_vector_port_is_warned_of_what_it_embeds_only() -> None:
    first = _expose("raw", "postgres", GARDEN, "bed")
    second = _expose("search", "pgvector", GARDEN)
    contract = _contract(first, second)
    assert shared_table_warnings(contract, embedded=embedded_columns) == []
    second["binding"]["vectorConfig"]["sourceKeyColumn"] = "bed"
    assert "'bed'" in _warned(contract, embedded=embedded_columns)
    second["contract"]["schema"][1].pop("labels")
    assert shared_table_warnings(contract, embedded=embedded_columns) == []


def test_both_ports_keep_what_they_hand_on() -> None:
    first = _expose("raw", "postgres", GARDEN, "story")
    second = _expose("search", "pgvector", GARDEN)
    contract = _contract(first, second)
    assert validate_vector_binding(contract)[0] == []
    [target] = compile_vector_port(contract).targets
    assert [column["name"] for column in target.embeddable_columns] == ["story"]
    assert EngineDriver._compute_restricted_columns(second) == set()


def _file(tmp_path: Path, *exposes: Dict[str, Any]) -> Path:
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        **_contract(*exposes),
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return path


def test_fluid_generate_vector_warns_and_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    first = _expose("raw", "postgres", GARDEN, "story")
    path = _file(tmp_path, first, _expose("search", "pgvector", GARDEN))
    assert cli_main(["generate", "vector", str(path), "--out", str(tmp_path / "out")]) == 0
    said = " ".join("".join(capsys.readouterr()).split())
    assert "warning: exposes[raw] and exposes[search] name one table" in said
    assert "story" in (tmp_path / "out" / "vector_manifest.json").read_text(encoding="utf-8")


def test_fluid_validate_notes_it_and_ends_as_before(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """Also under ``--strict``, which ``fluid ship`` uses: a warning would stop it."""
    both = [_expose("raw", "postgres", GARDEN, "story"), _expose("open", "postgres", GARDEN)]
    seen = {}
    for name in ("ruled", "no rule"):
        path = str(_file(tmp_path, *both))
        code = cli_main(["validate", path, "--offline", "--format", "json"])
        issues = json.loads(capsys.readouterr().out).get("issues", [])
        strict = cli_main(["validate", path, "--offline", "--strict"])
        capsys.readouterr()
        noted = [each["severity"] for each in issues if "name one table" in each["message"]]
        seen[name] = (code, strict, noted)
        both[0].pop("policy", None)
    assert seen == {"ruled": (0, 0, ["note"]), "no rule": (0, 0, [])}


@pytest.mark.parametrize("rule, said", [("story", "restricts 'story'"), ("harvest", "be read")])
def test_the_mcp_server_starts_and_warns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    rule: str,
    said: str,
) -> None:
    pytest.importorskip("mcp")
    started = []
    monkeypatch.setattr(
        "fluid_build.output_ports.mcp.run_stdio", lambda *a, **k: started.append(k) or 0
    )
    path = _file(
        tmp_path,
        _expose("raw", "postgres", GARDEN, rule),
        _expose("open", "postgres", GARDEN),
        _expose("shut", "postgres", GARDEN, "story"),
    )
    arguments = ["mcp", "output-port", "serve", str(path), "--expose-id"]
    cli_main([*arguments, "open"])
    err = capsys.readouterr().err
    assert started and "output-port: warning: exposes[raw] and exposes[open] name one" in err
    assert said in err and "exposes[open] and" not in err


@pytest.mark.parametrize("rule", ["t.story", "harvest"])
def test_a_rule_of_an_expose_without_a_schema_is_not_passed_over(rule: str) -> None:
    ruled, released = _expose("raw", "postgres", GARDEN, rule), _expose("open", "postgres", GARDEN)
    ruled["contract"] = {}
    with pytest.raises(ColumnSelectionError, match="declares no schema"):
        references._ruled(released, [ruled, released], {"bed", "story", "address"})
    assert _never_embedded(released, [ruled, released]) == {"bed", "story", "address"}


def test_the_agent_labels_no_column_that_the_other_expose_denies() -> None:
    first, second = (
        _expose("raw", "postgres", GARDEN, "Story"),
        _expose("open", "postgres", GARDEN),
    )
    assert _never_embedded(second, [first, second]) == {"story"}
    assert _never_embedded(second, [second]) == set()


@pytest.mark.parametrize(
    "denied, masked, held",
    [
        ("STORY", None, ["story"]),
        ("address.city", None, ["address"]),
        (None, "Story", ["story"]),
        (None, None, []),
    ],
)
@pytest.mark.parametrize("with_schema", [True, False])
@pytest.mark.parametrize("other", [True, False], ids=["other expose", "own rule"])
def test_a_table_is_not_released_whole_for_a_rule_in_other_letters(
    denied: Optional[str], masked: Optional[str], held: Any, with_schema: bool, other: bool
) -> None:
    ruled = _expose("raw", "postgres", GARDEN, *([denied] if denied else []))
    if masked:
        ruled["policy"] = {"privacy": {"masking": [{"column": masked, "strategy": "hash"}]}}
    if not with_schema:
        ruled["contract"] = {}
    released = _expose("open", "postgres", GARDEN) if other else ruled
    before = copy.deepcopy(released)
    in_table = {"bed", "story", "address"}
    named = references._ruled(released, [ruled, released], in_table)
    assert references._named_in(in_table, named) == held
    assert released == before


@pytest.mark.parametrize("with_schema", [True, False])
def test_a_rule_on_a_name_that_is_no_column_keeps_the_table(with_schema: bool) -> None:
    expose = _expose("raw", "postgres", GARDEN, "harvest")
    if not with_schema:
        expose["contract"] = {}
    with pytest.raises(ColumnSelectionError, match="'harvest'"):
        references._ruled(expose, [expose], {"bed", "story"})
