# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A ``kind: data_profile`` expose (0.7.7): what the schema accepts and refuses, and every
rule ``fluid validate`` adds that the schema cannot state."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
import yaml

from fluid_build.data_profile import lint_contract
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "contracts"
    / "data_profile"
    / "library_loans_077.yaml"
)


def _base() -> Dict[str, Any]:
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def _profile(doc: Dict[str, Any]) -> Dict[str, Any]:
    return doc["exposes"][1]["profile"]


def _source(doc: Dict[str, Any]) -> Dict[str, Any]:
    return doc["exposes"][0]


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _schema_errors(manager: FluidSchemaManager, doc: Dict[str, Any]) -> List[str]:
    return list(manager.validate_contract(doc, offline_only=True).errors)


def _errors(doc: Dict[str, Any]) -> List[str]:
    return [f.display for f in lint_contract(doc) if f.severity == "error"]


def _warnings(doc: Dict[str, Any]) -> List[str]:
    return [f.display for f in lint_contract(doc) if f.severity == "warning"]


def _pointers(doc: Dict[str, Any]) -> List[str]:
    return [f.pointer for f in lint_contract(doc) if f.severity == "error"]


# -- the fixture -----------------------------------------------------------------------


def test_the_library_profile_is_valid(manager):
    doc = _base()
    assert _schema_errors(manager, doc) == []
    assert lint_contract(doc) == []


def test_the_kind_is_refused_below_the_preview(manager):
    doc = _base()
    doc["fluidVersion"] = "0.7.6"
    assert _schema_errors(manager, doc)
    assert lint_contract(doc) == []


# -- the schema --------------------------------------------------------------------------


def _drop(*path: Any) -> Callable[[Dict[str, Any]], None]:
    def mutate(doc: Dict[str, Any]) -> None:
        node: Any = doc
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]

    return mutate


def _set(value: Any, *path: Any) -> Callable[[Dict[str, Any]], None]:
    def mutate(doc: Dict[str, Any]) -> None:
        node: Any = doc
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return mutate


P = ("exposes", 1, "profile")


@pytest.mark.parametrize(
    "mutate",
    [
        _drop("exposes", 1, "profile"),
        _drop("exposes", 1, "version"),
        _drop("exposes", 0, "contract"),
        _drop(*P, "source"),
        _drop(*P, "window"),
        _drop(*P, "columns"),
        _drop(*P, "families"),
        _drop(*P, "disclosure"),
        _drop(*P, "disclosure", "minCellSize"),
        _set(4, *P, "disclosure", "minCellSize"),
        _set(1, *P, "disclosure", "maxDominance"),
        _set(0, *P, "disclosure", "maxDominance"),
        _set("refused", *P, "disclosure", "differencing"),
        _set(["histogram", "means"], *P, "families"),
        _set(["0.5", "1"], *P, "quantiles"),
        _set(["0.50"], *P, "quantiles"),
        _set([0.5], *P, "quantiles"),
        _set(["0", 1], *P, "columns", 0, "edges"),
        _set(["0", "1e3"], *P, "columns", 0, "edges"),
        _set(["0"], *P, "columns", 0, "edges"),
        _set("-0.01", *P, "columns", 0, "resolution"),
        _drop(*P, "columns", 0, "edges"),
        _set("bucket", *P, "columns", 0, "domain"),
        _set(["branch", "membership", "event_type"], *P, "groupBy"),
        _set([["late_fee"]], *P, "pairs"),
        _set({"mode": "tumbling", "column": "event_ts"}, *P, "window"),
        _set({"mode": "rolling"}, *P, "window"),
        _set("1 week", *P, "window", "length"),
        _set("broadcast", *P, "announce"),
        _set(
            {"mechanism": "gaussian", "epsilon": "1", "budget": {"epsilon": "4", "period": "P30D"}},
            *P,
            "disclosure",
            "noise",
        ),
        _set({"mechanism": "laplace", "epsilon": "1"}, *P, "disclosure", "noise"),
        _set(
            {
                "mechanism": "laplace",
                "epsilon": "1",
                "budget": {"epsilon": "4", "period": "P30D"},
                "maxRowsPerEntity": 0,
            },
            *P,
            "disclosure",
            "noise",
        ),
        _set("unknown", *P, "colour"),
    ],
)
def test_the_schema_refuses(manager, mutate):
    doc = _base()
    mutate(doc)
    assert _schema_errors(manager, doc)


def test_a_snapshot_with_noise_is_accepted(manager):
    doc = _base()
    _profile(doc)["window"] = {"mode": "snapshot"}
    _profile(doc)["disclosure"]["noise"] = {
        "mechanism": "gaussian",
        "epsilon": "0.5",
        "delta": "0.000001",
        "budget": {"epsilon": "4", "period": "P30D"},
        "maxRowsPerEntity": 50,
    }
    assert _schema_errors(manager, doc) == []
    assert lint_contract(doc) == []


# -- validate: placement ---------------------------------------------------------------------


def test_a_contract_block_on_a_profile_is_refused_at_its_own_pointer():
    doc = _base()
    doc["exposes"][1]["contract"] = {"schema": [{"name": "x", "type": "string"}]}
    assert _pointers(doc) == ["/exposes/1/contract"]
    assert "no contract block" in _errors(doc)[0]


def test_a_profile_block_on_another_kind_is_refused():
    doc = _base()
    _source(doc)["profile"] = copy.deepcopy(_profile(doc))
    assert _pointers(doc) == ["/exposes/0/profile"]
    assert "kind 'table'" in _errors(doc)[0]


# -- validate: the source and its columns ---------------------------------------------------


@pytest.mark.parametrize(
    "mutate, said",
    [
        (_set("missing", *P, "source"), "not an exposeId"),
        (_set("loans_profile", *P, "source"), "itself a data_profile"),
    ],
)
def test_the_source_must_be_another_expose_of_the_contract(mutate, said):
    doc = _base()
    mutate(doc)
    assert len(_errors(doc)) == 1 and said in _errors(doc)[0]


def test_a_source_without_a_schema_is_refused():
    doc = _base()
    doc["exposes"].insert(
        0,
        {
            "exposeId": "branches_api",
            "kind": "api",
            "binding": {"platform": "local", "format": "json", "location": {"path": "a"}},
            "contract": {"openapiRef": "https://library.example/openapi.json"},
        },
    )
    doc["exposes"][2]["profile"]["source"] = "branches_api"
    assert any("no contract.schema" in e for e in _errors(doc))


@pytest.mark.parametrize(
    "mutate, pointer",
    [
        (_set("missing", *P, "columns", 1, "name"), "/exposes/1/profile/columns/1/name"),
        (_set("missing", *P, "entity"), "/exposes/1/profile/entity"),
        (_set("missing", *P, "window", "column"), "/exposes/1/profile/window/column"),
        (_set("missing", *P, "sequence", "time"), "/exposes/1/profile/sequence/time"),
    ],
)
def test_every_column_read_is_in_the_source(mutate, pointer):
    doc = _base()
    mutate(doc)
    assert pointer in _pointers(doc)


def test_a_column_profiled_twice_is_refused():
    doc = _base()
    _profile(doc)["columns"].append({"name": "branch", "domain": "category"})
    assert "/exposes/1/profile/columns/4/name" in _pointers(doc)


@pytest.mark.parametrize(
    "index, domain, edges",
    [(1, "range", ["0", "1"]), (0, "category", None)],
)
def test_a_domain_needs_its_column_type(index, domain, edges):
    doc = _base()
    column = _profile(doc)["columns"][index]
    column["domain"] = domain
    column.pop("edges", None)
    column.pop("resolution", None)
    if edges:
        column["edges"] = edges
    assert f"/exposes/1/profile/columns/{index}/domain" in _pointers(doc)


def test_a_time_column_must_hold_dates_or_timestamps():
    doc = _base()
    _profile(doc)["window"]["column"] = "branch"
    assert "/exposes/1/profile/window/column" in _pointers(doc)


# -- validate: edges, families, grouping and sequences ----------------------------------------


@pytest.mark.parametrize(
    "edges, resolution, pointer",
    [
        (["0", "5", "5"], "0.01", "/exposes/1/profile/columns/0/edges/2"),
        (["0", "5", "1"], "0.01", "/exposes/1/profile/columns/0/edges/2"),
        (["0", "2.5", "5"], "1", "/exposes/1/profile/columns/0/edges/1"),
        (["0", "5"], "0", "/exposes/1/profile/columns/0/resolution"),
    ],
)
def test_edges_increase_and_sit_on_the_resolution(edges, resolution, pointer):
    doc = _base()
    _profile(doc)["columns"][0].update(edges=edges, resolution=resolution)
    assert _pointers(doc) == [pointer]


def test_moments_need_a_resolution():
    doc = _base()
    del _profile(doc)["columns"][0]["resolution"]
    assert _pointers(doc) == ["/exposes/1/profile/columns/0"]
    _profile(doc)["families"] = ["histogram", "distinct"]
    del _profile(doc)["quantiles"]
    del _profile(doc)["sequence"]
    assert lint_contract(doc) == []


@pytest.mark.parametrize("family", ["moments", "quantiles"])
def test_range_families_need_a_range_column(family):
    doc = _base()
    _profile(doc)["columns"] = _profile(doc)["columns"][1:]
    _profile(doc)["families"] = ["histogram", family]
    del _profile(doc)["sequence"]
    assert any(f"{family} applies to range columns" in e for e in _errors(doc))


def test_quantiles_need_their_probabilities_and_the_reverse_warns():
    doc = _base()
    del _profile(doc)["quantiles"]
    assert any("profile.quantiles" in e for e in _errors(doc))
    doc = _base()
    _profile(doc)["families"].remove("quantiles")
    assert _errors(doc) == [] and len(_warnings(doc)) == 1


@pytest.mark.parametrize(
    "pairs, pointer",
    [
        ([["late_fee", "branch"]], "/exposes/1/profile/pairs/0/1"),
        ([["late_fee", "late_fee"]], "/exposes/1/profile/pairs/0"),
    ],
)
def test_pairs_are_two_different_range_columns(pairs, pointer):
    doc = _base()
    _profile(doc)["pairs"] = pairs
    assert _pointers(doc) == [pointer]


def test_group_by_names_a_category_column_of_the_profile():
    doc = _base()
    _profile(doc)["groupBy"] = ["late_fee"]
    assert _pointers(doc) == ["/exposes/1/profile/groupBy/0"]


def test_sequence_families_need_an_entity_a_sequence_and_a_category_activity():
    doc = _base()
    del _profile(doc)["entity"]
    assert any("has no entity" in e for e in _errors(doc))
    doc = _base()
    del _profile(doc)["sequence"]
    assert any("need profile.sequence" in e for e in _errors(doc))
    doc = _base()
    _profile(doc)["columns"] = [c for c in _profile(doc)["columns"] if c["name"] != "event_type"]
    assert "/exposes/1/profile/sequence/activity" in _pointers(doc)
    doc = _base()
    del _profile(doc)["sequence"]["dwellEdges"]
    assert any("dwell needs dwellEdges" in e for e in _errors(doc))


def test_dwell_edges_increase():
    doc = _base()
    _profile(doc)["sequence"]["dwellEdges"] = ["PT0S", "P1D", "PT24H"]
    assert _pointers(doc) == ["/exposes/1/profile/sequence/dwellEdges/2"]


def test_a_sequence_without_its_families_warns():
    doc = _base()
    _profile(doc)["families"] = ["histogram", "moments", "quantiles", "distinct"]
    assert _errors(doc) == []
    assert any("not used" in w for w in _warnings(doc))


# -- validate: disclosure ----------------------------------------------------------------------


def test_a_pii_column_is_never_a_category():
    doc = _base()
    _source(doc)["contract"]["schema"][2]["sensitivity"] = "phi"
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/domain"]


def test_the_entity_is_never_also_published():
    doc = _base()
    _source(doc)["contract"]["schema"][0]["sensitivity"] = "internal"
    _profile(doc)["columns"].append({"name": "member_id", "domain": "category"})
    assert "/exposes/1/profile/entity" in _pointers(doc)


def test_a_snapshot_needs_noise_or_accepted_differencing():
    doc = _base()
    _profile(doc)["window"] = {"mode": "snapshot"}
    assert _pointers(doc) == ["/exposes/1/profile/window/mode"]
    _profile(doc)["disclosure"]["differencing"] = "accepted"
    assert lint_contract(doc) == []


def test_a_snapshot_window_has_no_column_or_length():
    doc = _base()
    _profile(doc)["window"]["mode"] = "snapshot"
    _profile(doc)["disclosure"]["differencing"] = "accepted"
    assert _pointers(doc) == [
        "/exposes/1/profile/window/column",
        "/exposes/1/profile/window/length",
    ]


@pytest.mark.parametrize(
    "noise, pointer",
    [
        ({"epsilon": "0"}, "/exposes/1/profile/disclosure/noise/epsilon"),
        ({"delta": "0.01"}, "/exposes/1/profile/disclosure/noise/delta"),
        (
            {"budget": {"epsilon": "0.1", "period": "P30D"}},
            "/exposes/1/profile/disclosure/noise/budget/epsilon",
        ),
        ({"maxRowsPerEntity": None}, "/exposes/1/profile/disclosure/noise"),
    ],
)
def test_noise_rules(noise, pointer):
    doc = _base()
    base = {
        "mechanism": "laplace",
        "epsilon": "0.5",
        "budget": {"epsilon": "4", "period": "P30D"},
        "maxRowsPerEntity": 50,
    }
    base.update(noise)
    if base["maxRowsPerEntity"] is None:
        del base["maxRowsPerEntity"]
    _profile(doc)["disclosure"]["noise"] = base
    assert _pointers(doc) == [pointer]


@pytest.mark.parametrize("slo", ["P7D", "P6D", "PT1H"])
def test_freshness_must_outlast_the_window(slo):
    doc = _base()
    doc["exposes"][1]["qos"]["freshnessSLO"] = slo
    assert _pointers(doc) == ["/exposes/1/qos/freshnessSLO"]


def test_a_month_window_needs_a_freshness_longer_than_its_longest_month():
    doc = _base()
    _profile(doc)["window"]["length"] = "P1M"
    _profile(doc)["sequence"]["dwellEdges"] = ["PT0S", "P1D", "P28D"]
    doc["exposes"][1]["qos"]["freshnessSLO"] = "P31D"
    assert _pointers(doc) == ["/exposes/1/qos/freshnessSLO"]
    doc["exposes"][1]["qos"]["freshnessSLO"] = "P32D"
    assert lint_contract(doc) == []


@pytest.mark.parametrize(
    "change",
    [
        {"window": {"mode": "snapshot"}, "differencing": "accepted"},
        {"differencing": "accepted"},
        {"noise": True},
    ],
)
def test_a_summary_announcement_is_refused_where_counts_could_be_subtracted(change):
    doc = _base()
    profile = _profile(doc)
    profile["announce"] = "summary"
    if "window" in change:
        profile["window"] = change["window"]
    if "differencing" in change:
        profile["disclosure"]["differencing"] = change["differencing"]
    if change.get("noise"):
        profile["disclosure"]["noise"] = {
            "mechanism": "laplace",
            "epsilon": "0.5",
            "budget": {"epsilon": "4", "period": "P30D"},
            "maxRowsPerEntity": 50,
        }
    assert "/exposes/1/profile/announce" in _pointers(doc)


def test_a_summary_announcement_on_a_tumbling_window_is_accepted():
    doc = _base()
    _profile(doc)["announce"] = "summary"
    assert lint_contract(doc) == []


# -- validate: column restrictions on the source ----------------------------------------------


def _restrict(doc: Dict[str, Any], *restrictions: Dict[str, Any]) -> None:
    _source(doc)["policy"] = {
        "authz": {
            "readers": ["group:circulation-staff", "group:collection-planners"],
            "columnRestrictions": list(restrictions),
        }
    }


def test_a_column_denied_to_a_profile_reader_is_refused():
    doc = _base()
    _restrict(doc, {"principal": "collection-planners", "columns": ["branch"], "access": "deny"})
    assert "/exposes/1/profile/columns/2/name" in _pointers(doc)
    assert any("group:collection-planners" in e for e in _errors(doc))


def test_a_masked_column_is_refused_too():
    doc = _base()
    _restrict(
        doc,
        {
            "principal": "group:collection-planners",
            "columns": ["membership"],
            "access": "mask",
            "mask": "nullify",
        },
    )
    assert _pointers(doc) == ["/exposes/1/profile/columns/1/name"]


def test_an_allow_that_names_every_profile_reader_is_accepted():
    doc = _base()
    _restrict(
        doc,
        {"principal": "group:collection-planners", "columns": ["membership"], "access": "allow"},
    )
    assert lint_contract(doc) == []


def test_an_allow_that_leaves_out_a_grantee_of_the_profile_is_refused():
    doc = _base()
    _restrict(
        doc,
        {"principal": "group:collection-planners", "columns": ["membership"], "access": "allow"},
    )
    doc["accessPolicy"] = {
        "grants": [
            {
                "principal": "group:branch-managers",
                "permissions": ["read"],
                "resources": ["$.exposes[?(@.exposeId=='loans_profile')]"],
            }
        ]
    }
    assert _pointers(doc) == ["/exposes/1/profile/columns/1/name"]


def test_a_grant_to_another_expose_is_not_a_profile_reader():
    doc = _base()
    _restrict(
        doc,
        {"principal": "group:collection-planners", "columns": ["membership"], "access": "allow"},
    )
    doc["accessPolicy"] = {
        "grants": [
            {
                "principal": "group:branch-managers",
                "permissions": ["read"],
                "resources": ["$.exposes[?(@.exposeId=='loans')]"],
            }
        ]
    }
    assert lint_contract(doc) == []


def test_the_entity_may_be_restricted():
    doc = _base()
    _restrict(doc, {"principal": "collection-planners", "columns": ["member_id"], "access": "deny"})
    assert lint_contract(doc) == []


def test_readers_that_cannot_be_read_refuse_every_restricted_column():
    doc = _base()
    _restrict(doc, {"principal": "nobody", "columns": ["branch"], "access": "deny"})
    doc["accessPolicy"] = {"grants": "everyone"}
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


# -- validate: two profiles ---------------------------------------------------------------------


def test_a_second_profile_of_one_source_warns():
    doc = _base()
    second = copy.deepcopy(doc["exposes"][1])
    second["exposeId"] = "loans_profile_by_membership"
    doc["exposes"].append(second)
    assert _errors(doc) == []
    assert [f.pointer for f in lint_contract(doc)] == ["/exposes/2/profile/source"]


# -- fluid validate --------------------------------------------------------------------------


def _validate(tmp_path: Path, capsys, doc: Dict[str, Any]) -> Dict[str, Any]:
    from fluid_build.cli import main

    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    main(["validate", str(path), "--offline", "--format", "json"])
    out = capsys.readouterr().out
    return json.loads(out[out.index("{") :])


def test_fluid_validate_reports_the_rule_under_its_event(tmp_path, capsys):
    doc = _base()
    _profile(doc)["window"] = {"mode": "snapshot"}
    report = _validate(tmp_path, capsys, doc)
    assert report["valid"] is False
    issues = [i for i in report["issues"] if i["severity"] == "error"]
    assert [(i["code"], i["pointer"]) for i in issues] == [
        ("ERR_CONTRACT_DATA_PROFILE", "/exposes/1/profile/window/mode")
    ]


def test_fluid_validate_passes_the_library_profile(tmp_path, capsys):
    report = _validate(tmp_path, capsys, _base())
    assert report["valid"] is True, report["errors"]


# -- review follow-ups ---------------------------------------------------------------------


@pytest.mark.parametrize("key, value", [("edges", ["0", "1"]), ("resolution", "1")])
def test_a_category_column_has_no_edges_or_resolution(key, value):
    doc = _base()
    _profile(doc)["columns"][1][key] = value
    assert _pointers(doc) == [f"/exposes/1/profile/columns/1/{key}"]


@pytest.mark.parametrize("entity", ["branch", "event_type", "late_fee"])
def test_the_entity_is_never_grouped_paired_or_the_activity(entity):
    doc = _base()
    _source(doc)["contract"]["schema"][0]["sensitivity"] = "internal"
    _profile(doc)["entity"] = entity
    if entity == "late_fee":
        _profile(doc)["columns"].append({"name": "member_id", "domain": "category"})
        _profile(doc)["columns"] = [c for c in _profile(doc)["columns"] if c["name"] != "late_fee"]
        _profile(doc)["columns"].insert(
            0, {"name": "late_fee", "domain": "range", "edges": ["0", "25"], "resolution": "0.01"}
        )
        _profile(doc)["pairs"] = [["late_fee", "late_fee"]]
    assert "/exposes/1/profile/entity" in _pointers(doc)


@pytest.mark.parametrize(
    "mutate, column, pointer",
    [
        (lambda p: None, "event_ts", "/exposes/1/profile/window/column"),
        (lambda p: None, "event_type", "/exposes/1/profile/columns/3/name"),
        (lambda p: None, "branch", "/exposes/1/profile/columns/2/name"),
        (
            lambda p: p.update(pairs=[["late_fee", "fine"]])
            or p["columns"].append(
                {"name": "fine", "domain": "range", "edges": ["0", "5"], "resolution": "1"}
            ),
            "fine",
            "/exposes/1/profile/columns/4/name",
        ),
    ],
)
def test_every_read_path_is_checked_against_the_restrictions(mutate, column, pointer):
    """A restricted column is refused once, at the first place the profile reads it."""
    doc = _base()
    _source(doc)["contract"]["schema"].append({"name": "fine", "type": "integer"})
    mutate(_profile(doc))
    _restrict(doc, {"principal": "collection-planners", "columns": [column], "access": "deny"})
    assert pointer in _pointers(doc)


def test_a_conditional_read_grant_still_reads_the_profile():
    doc = _base()
    _restrict(
        doc,
        {"principal": "group:collection-planners", "columns": ["membership"], "access": "allow"},
    )
    doc["accessPolicy"] = {
        "grants": [
            {
                "principal": "group:branch-managers",
                "permissions": ["read"],
                "conditions": {"region": "north"},
            }
        ]
    }
    assert _pointers(doc) == ["/exposes/1/profile/columns/1/name"]


@pytest.mark.parametrize(
    "column, kind",
    [
        ("event_ts", "timestamp with time zone"),
        ("event_ts", "TIMESTAMP  WITHOUT TIME ZONE"),
        ("late_fee", "bigserial"),
        ("late_fee", "numeric(8, 2)"),
        ("branch", "clob"),
        ("branch", "varchar(40)"),
    ],
)
def test_every_schema_type_of_its_family_is_accepted(manager, column, kind):
    doc = _base()
    for item in _source(doc)["contract"]["schema"]:
        if item["name"] == column:
            item["type"] = kind
    assert _schema_errors(manager, doc) == []
    assert lint_contract(doc) == []


_HOSTILE = [None, 5, True, 1.5, "text", [], [5], [None], {}, {"x": 1}, [["a"]], [{"a": 1}]]


def _paths(node: Any, prefix: tuple = ()) -> list:
    out = [prefix]
    if isinstance(node, dict):
        for key, value in node.items():
            out += _paths(value, prefix + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            out += _paths(value, prefix + (index,))
    return out


@pytest.mark.parametrize("value", _HOSTILE, ids=repr)
def test_no_shape_crashes_the_lint(value):
    doc = _base()
    _restrict(doc, {"principal": "x", "columns": ["branch"], "access": "deny"})
    doc["accessPolicy"] = {"grants": [{"principal": "y", "permissions": ["read"]}]}
    targets = [("exposes", 1) + p for p in _paths(doc["exposes"][1]) if p]
    targets += [("exposes", 0) + p for p in _paths(doc["exposes"][0]) if p]
    targets += [("accessPolicy",) + p for p in _paths(doc["accessPolicy"])]
    for path in targets:
        mutated = copy.deepcopy(doc)
        node: Any = mutated
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        lint_contract(mutated)


# -- who reads the profile, as the bindings map principals ------------------------------------


def _grant(doc: Dict[str, Any], principal: str, permissions: List[str]) -> None:
    doc["accessPolicy"] = {
        "grants": [
            {
                "principal": principal,
                "permissions": permissions,
                "resources": ["$.exposes[?(@.exposeId=='loans_profile')]"],
            }
        ]
    }


def test_a_denied_principal_is_matched_through_the_source_binding():
    doc = _base()
    _restrict(doc, {"principal": "group:contractors", "columns": ["branch"], "access": "deny"})
    _source(doc)["binding"]["principals"] = {"group:contractors": "group:ext-staff@library.test"}
    _grant(doc, "group:ext-staff@library.test", ["read"])
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


def test_a_reader_is_matched_through_the_profile_binding():
    doc = _base()
    _restrict(
        doc, {"principal": "group:ext-staff@library.test", "columns": ["branch"], "access": "deny"}
    )
    doc["exposes"][1]["binding"]["principals"] = {"group:partners": "group:ext-staff@library.test"}
    _grant(doc, "group:partners", ["read"])
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


@pytest.mark.parametrize("permissions", [["delete"], ["write"], ["manage"], []])
def test_every_grant_reaches_the_profile_whatever_its_permissions(permissions):
    doc = _base()
    _restrict(doc, {"principal": "group:contractors", "columns": ["branch"], "access": "deny"})
    _grant(doc, "group:contractors", permissions)
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


def test_a_profile_writer_counts_as_a_reader():
    doc = _base()
    _restrict(doc, {"principal": "group:contractors", "columns": ["branch"], "access": "deny"})
    doc["exposes"][1]["policy"]["authz"]["writers"] = ["group:contractors"]
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


@pytest.mark.parametrize(
    "denied, reader",
    [
        ("user:bob@library.test", "domain:library.test"),
        ("domain:library.test", "user:bob@library.test"),
    ],
)
def test_a_domain_and_an_address_in_it_overlap(denied, reader):
    doc = _base()
    _restrict(doc, {"principal": denied, "columns": ["branch"], "access": "deny"})
    _grant(doc, reader, ["read"])
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


def test_an_allowed_domain_covers_an_address_in_it():
    doc = _base()
    doc["exposes"][1]["policy"]["authz"]["readers"] = ["user:ann@library.test"]
    _restrict(
        doc, {"principal": "domain:library.test", "columns": ["membership"], "access": "allow"}
    )
    assert lint_contract(doc) == []


def test_a_principal_map_that_cannot_be_read_refuses_every_restricted_column():
    doc = _base()
    _restrict(doc, {"principal": "group:contractors", "columns": ["branch"], "access": "deny"})
    doc["exposes"][1]["binding"]["principals"] = "group:everyone"
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


@pytest.mark.parametrize("sensitivity", ["tokenized", "pseudonymized", "encrypted"])
def test_a_stand_in_for_an_identifier_is_never_a_category(sensitivity):
    doc = _base()
    _source(doc)["contract"]["schema"][2]["sensitivity"] = sensitivity
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/domain"]


# -- second review round ---------------------------------------------------------------------


def test_the_rules_that_need_no_source_run_with_a_wrong_source():
    doc = _base()
    _profile(doc)["source"] = "missing"
    _profile(doc)["window"] = {"mode": "snapshot"}
    _profile(doc)["announce"] = "summary"
    assert set(_pointers(doc)) == {
        "/exposes/1/profile/source",
        "/exposes/1/profile/window/mode",
        "/exposes/1/profile/announce",
    }


@pytest.mark.parametrize(
    "edges, resolution, ok",
    [
        (["0", "1" + "0" * 40], "0.01", True),
        (["0", "25"], "0." + "0" * 40 + "1", True),
        (["0", "25." + "0" * 40 + "1"], "0.01", False),
    ],
)
def test_long_edges_are_judged_exactly(edges, resolution, ok):
    doc = _base()
    _profile(doc)["columns"][0].update(edges=edges, resolution=resolution)
    assert (_pointers(doc) == []) is ok, _errors(doc)


@pytest.mark.parametrize("slo", ["PT", "P1DT"])
def test_a_freshness_this_rule_cannot_read_is_refused(slo):
    doc = _base()
    doc["exposes"][1]["qos"]["freshnessSLO"] = slo
    assert _pointers(doc) == ["/exposes/1/qos/freshnessSLO"]


@pytest.mark.parametrize(
    "edges, ok",
    [
        (["PT0S", "P29D", "P1M"], False),
        (["PT0S", "P1M", "P29D"], False),
        (["PT0S", "P27D", "P1M"], True),
        (["PT0S", "P1M", "P32D"], True),
    ],
)
def test_month_dwell_edges_increase_whatever_the_month(edges, ok):
    doc = _base()
    _profile(doc)["sequence"]["dwellEdges"] = edges
    _profile(doc)["window"]["length"] = "P2M"
    doc["exposes"][1]["qos"]["freshnessSLO"] = "P70D"
    assert (_pointers(doc) == []) is ok, _errors(doc)


def test_a_grant_with_no_resources_reaches_no_profile():
    doc = _base()
    _restrict(doc, {"principal": "group:contractors", "columns": ["branch"], "access": "deny"})
    doc["accessPolicy"] = {
        "grants": [{"principal": "group:contractors", "permissions": ["read"], "resources": []}]
    }
    assert lint_contract(doc) == []


def test_a_restricted_column_needs_the_profile_readers_named():
    doc = _base()
    _restrict(doc, {"principal": "group:contractors", "columns": ["branch"], "access": "deny"})
    del doc["exposes"][1]["policy"]
    assert _pointers(doc) == ["/exposes/1/profile/columns/2/name"]


@pytest.mark.parametrize(
    "where, value",
    [
        (("mcp",), {}),
        (("policy", "privacy"), {}),
        (("policy", "authz", "columnRestrictions"), []),
        (("policy", "authz", "rowFilters"), []),
    ],
)
def test_what_reads_a_profile_as_rows_is_refused(where, value):
    doc = _base()
    node = doc["exposes"][1]
    for key in where[:-1]:
        node = node.setdefault(key, {})
    node[where[-1]] = value
    assert _pointers(doc) == ["/exposes/1/" + "/".join(where)]
