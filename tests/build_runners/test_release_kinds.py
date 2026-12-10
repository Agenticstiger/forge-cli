# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds may run from a sealed release: an allow list, not a deny list.

``fluid apply RELEASE_DIR`` runs a build from what the release holds. Only a build whose
code the release carries qualifies: inline SQL on the local engine (the SQL is inside the
contract) and a dbt build whose project the bundle packs. Every other kind, one added
later and one nobody has named included, is refused.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.build_runners import _release_kinds as kinds

pytestmark = pytest.mark.unit


def _build(**fields: Any) -> Dict[str, Any]:
    return {"id": "loans", **fields}


def _runtime(platform: str) -> Dict[str, Any]:
    return {"execution": {"runtime": {"platform": platform}}}


#: (name, build, the kind it is, whether it may run from a release)
CASES: List[Any] = [
    (
        "sql engine",
        _build(engine="sql", properties={"sql": "select 1"}),
        "embedded-sql-local",
        True,
    ),
    (
        "embedded-logic pattern",
        _build(pattern="embedded-logic", properties={"sql": "select 1"}),
        "embedded-sql-local",
        True,
    ),
    (
        "sql engine on duckdb",
        _build(engine="sql", properties={"sql": "select 1"}, **_runtime("duckdb")),
        "embedded-sql-local",
        True,
    ),
    ("dbt", _build(engine="dbt", repository="./dbt"), "dbt", True),
    ("dbt adapter", _build(engine="dbt-duckdb", repository="./dbt"), "dbt", True),
    (
        "sql on a warehouse",
        _build(engine="sql", properties={"sql": "select 1"}, **_runtime("snowflake")),
        "embedded-sql-snowflake",
        False,
    ),
    ("dbt on databricks", _build(engine="dbt", **_runtime("databricks")), "databricks-job", False),
    ("lakeflow", _build(engine="lakeflow"), "lakeflow", False),
    ("flink", _build(engine="flink"), "external", False),
    (
        "flink sql",
        _build(engine="sql", properties={"sql": "select 1", "language": "flink_sql"}),
        "external",
        False,
    ),
    (
        "python script",
        _build(pattern="hybrid-reference", properties={"model": "ingest"}),
        "python",
        False,
    ),
    ("python with a repository", _build(engine="python", repository="./scripts"), "python", False),
    ("meltano", _build(pattern="acquisition", engine="meltano"), "acquisition", False),
    ("dlt", _build(pattern="acquisition", engine="dlt"), "acquisition", False),
    ("airbyte", _build(pattern="acquisition", engine="airbyte"), "acquisition", False),
    ("duckdb acquisition", _build(pattern="acquisition", engine="duckdb"), "acquisition", False),
    ("debezium", _build(pattern="acquisition", engine="debezium"), "acquisition", False),
    ("kafka connect", _build(pattern="acquisition", engine="kafka-connect"), "acquisition", False),
    (
        "spark job",
        _build(engine="spark", properties={"parameters": {"spark": {"mode": "batch"}}}),
        "spark",
        False,
    ),
    ("spark without a runner", _build(engine="spark"), "spark", False),
    (
        "continuous sql",
        _build(
            engine="sql",
            properties={"sql": "select 1"},
            execution={"trigger": {"type": "continuous"}, "runtime": {"platform": "kinesis"}},
        ),
        "continuous",
        False,
    ),
    ("an engine nobody named", _build(engine="quantum-etl"), "python", False),
    ("no engine and no pattern", _build(), "python", False),
]


@pytest.mark.parametrize("name,build,kind,allowed", CASES, ids=[c[0] for c in CASES])
def test_each_kind_is_named_and_only_the_proven_ones_may_run(
    name: str, build: Dict[str, Any], kind: str, allowed: bool
) -> None:
    assert kinds.build_kind(build) == kind
    assert (kind in kinds.RELEASE_SAFE_KINDS) is allowed


def test_the_allow_list_is_exactly_the_two_proven_kinds() -> None:
    assert kinds.RELEASE_SAFE_KINDS == frozenset({"embedded-sql-local", "dbt"})


@pytest.mark.parametrize("bad", [None, "loans", 3, ["loans"], {}])
def test_a_build_that_is_not_a_mapping_is_a_kind_nobody_runs(bad: Any) -> None:
    kind = kinds.build_kind(bad)
    if isinstance(bad, dict):  # an empty mapping is a build with nothing declared
        assert kind == "python"
    else:
        assert kind == "unknown"
    assert kind not in kinds.RELEASE_SAFE_KINDS


def test_a_kind_that_is_not_listed_defaults_to_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A kind added to the classifier later is refused until someone lists it."""
    monkeypatch.setattr(kinds, "build_kind", lambda build: "teleport")
    contract = {"builds": [_build(engine="teleport")]}
    assert kinds.refused_builds(contract, packed_dbt=set()) == [("loans", "teleport")]


def test_refused_builds_names_each_build_and_its_kind() -> None:
    contract = {
        "builds": [
            _build(id="sql_ok", engine="sql", properties={"sql": "select 1"}),
            _build(id="script", engine="python"),
            _build(id="stream", pattern="acquisition", engine="kafka-connect"),
        ]
    }
    assert kinds.refused_builds(contract, packed_dbt=set()) == [
        ("script", "python"),
        ("stream", "acquisition"),
    ]


def test_a_dbt_build_runs_only_when_the_bundle_packs_its_project() -> None:
    contract = {"builds": [_build(id="orders", engine="dbt", repository="./dbt")]}
    assert kinds.refused_builds(contract, packed_dbt={"orders"}) == []
    assert kinds.refused_builds(contract, packed_dbt=set()) == [
        ("orders", "dbt (the bundle packs no project for it)")
    ]
    assert kinds.refused_builds(contract, packed_dbt={"another"}) == [
        ("orders", "dbt (the bundle packs no project for it)")
    ]


def test_a_build_without_an_id_is_named_by_its_position() -> None:
    contract = {"builds": [{"engine": "python"}, "text"]}
    assert kinds.refused_builds(contract, packed_dbt=set()) == [
        ("builds[0]", "python"),
        ("builds[1]", "unknown"),
    ]


@pytest.mark.parametrize("contract", [{}, {"builds": None}, {"builds": []}, {"id": "x"}])
def test_a_contract_with_no_builds_has_nothing_to_refuse(contract: Dict[str, Any]) -> None:
    assert kinds.refused_builds(contract, packed_dbt=set()) == []


def test_a_builds_field_that_is_not_a_list_is_refused() -> None:
    assert kinds.refused_builds({"builds": {"id": "x"}}, packed_dbt=set()) == [
        ("builds", "unknown")
    ]


def test_the_packed_projects_are_not_asked_before_the_bundle_is_read() -> None:
    contract = {"builds": [_build(id="orders", engine="dbt", repository="./dbt")]}
    assert kinds.refused_builds(contract, packed_dbt=None) == []
    contract["builds"].append(_build(id="script", engine="python"))
    assert kinds.refused_builds(contract, packed_dbt=None) == [("script", "python")]


def test_a_build_with_an_engine_nobody_runs_is_refused_by_that_engine() -> None:
    contract = {"builds": [_build(id="q", engine="quantum-etl"), _build(id="s", engine="python")]}
    assert kinds.refused_builds(contract, packed_dbt=set()) == [
        ("q", "python (engine 'quantum-etl')"),
        ("s", "python"),
    ]


@pytest.mark.parametrize("engine", [["a"], 3, {"x": 1}, True])
def test_an_engine_that_is_not_text_is_named_unknown(engine: Any) -> None:
    contract = {"builds": [_build(id="q", engine=engine)]}
    assert kinds.refused_builds(contract, packed_dbt=set()) == [("q", "unknown")]


def test_an_engine_is_cut_and_escaped_in_a_refusal() -> None:
    long_engine = "x" * 5_000
    ((_, shown),) = kinds.refused_builds(
        {"builds": [_build(id="q", engine=long_engine)]}, packed_dbt=set()
    )
    assert shown == "python (engine '" + "x" * 80 + "')"
    nasty = "a" + chr(10) + "b" + chr(27) + "[31m" + chr(0x202E)
    ((_, shown),) = kinds.refused_builds(
        {"builds": [_build(id="q", engine=nasty)]}, packed_dbt=set()
    )
    assert chr(10) not in shown and chr(27) not in shown and chr(0x202E) not in shown
