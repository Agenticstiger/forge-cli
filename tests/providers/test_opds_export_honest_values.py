# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Open Data Product Specification export states no promise the contract does not make.

A build schedule is a plan and ``freshnessSLO`` limits the time since the last write, so neither
is an ``updateFrequency`` service level. The declared objective of a contract with one output
stays in ``SLA.freshness``. A quality target that ODPS cannot hold exactly is left
out, not rounded. A service level and a quality target name the output they are about. What is
left out is named on stderr.
"""

from __future__ import annotations

import copy
import json
import logging
from argparse import Namespace
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import export_odps, generate_standard, odps
from fluid_build.providers.opds.opds import OdpsProvider

pytestmark = pytest.mark.unit

INTEROP = Path(__file__).resolve().parents[1] / "fixtures" / "odps_interop"
LOG = logging.getLogger(__name__)


def _contract(**qos: Any) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "data/loans.parquet"},
        },
        "contract": {
            "schema": [
                {"name": "loan_id", "type": "string", "required": True},
                {"name": "branch_id", "type": "string"},
            ]
        },
    }
    if qos:
        expose["qos"] = qos
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "sample.loans",
        "name": "Sample loans",
        "metadata": {"owner": {"team": "library-team"}},
        "exposes": [expose],
    }


def _scheduled(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["builds"] = [
        {
            "id": "load",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1"},
            "execution": {"trigger": {"type": "schedule", "schedule": "0 4 * * *"}},
            "outputs": ["loans"],
        }
    ]
    return contract


def _rules(*rules: Dict[str, Any]) -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0]["contract"]["dq"] = {
        "rules": [
            {"id": f"r{n}", "severity": "error", "selector": "loan_id", **rule}
            for n, rule in enumerate(rules)
        ]
    }
    return contract


def _render(contract: Dict[str, Any], version: str = "4.1") -> Dict[str, Any]:
    return OdpsProvider(version=version).render(copy.deepcopy(contract))


def _product(contract: Dict[str, Any], version: str = "4.1") -> Dict[str, Any]:
    return _render(contract, version)["artifacts"]["product"]


def _left_out(contract: Dict[str, Any], version: str = "4.1") -> Dict[str, str]:
    rendered = _render(contract, version)
    return {entry["from"]: entry["why"] for entry in rendered.get("left_out", [])}


def _quality(contract: Dict[str, Any], name: str = "default") -> List[Dict[str, Any]]:
    block = _product(contract).get("dataQuality")
    return block["declarative"][name]["dimensions"] if block else []


# ── a schedule and a freshness objective are no service level ─────────────


def test_a_build_schedule_is_no_service_level() -> None:
    contract = _scheduled(_contract())
    assert "SLA" not in _product(contract)
    assert "/builds/0/execution/trigger" in _left_out(contract)


def _two_outputs(**qos: Any) -> Dict[str, Any]:
    contract = _contract(**qos)
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "renewals"
    contract["exposes"].append(second)
    return contract


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_one_output_keeps_the_declared_freshness_objective(version: str) -> None:
    contract = _scheduled(_contract(availability="99.5%", freshnessSLO="PT26H"))
    sla = _product(contract, version)["SLA"]
    assert sla["availability"] == {"target": "99.5%"}
    assert sla["freshness"] == {"slo": "PT26H", "format": "ISO8601", "maxAgeHours": 26}
    left_out = _left_out(contract, version)
    assert "/exposes/0/qos/freshnessSLO" not in left_out
    assert "/builds/0/execution/trigger" in left_out


@pytest.mark.parametrize(
    ("slo", "freshness"),
    [
        ("P1D", {"slo": "P1D", "format": "ISO8601", "maxAgeHours": 24}),
        ("PT90M", {"slo": "PT90M", "format": "ISO8601"}),
        ("26 hours", {"slo": "26 hours"}),
        (24, {"slo": 24}),
    ],
)
def test_max_age_hours_is_written_only_for_whole_hours(slo: Any, freshness: Dict[str, Any]) -> None:
    contract = _scheduled(_contract(freshnessSLO=slo))
    assert _product(contract)["SLA"]["freshness"] == freshness


def test_an_availability_that_is_no_percentage_is_still_the_target() -> None:
    contract = _contract(availability="high")
    assert _product(contract)["SLA"] == {"availability": {"target": "high"}}
    assert "/exposes/0/qos/availability" not in _left_out(contract)


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_several_outputs_state_no_service_level_for_the_product(version: str) -> None:
    contract = _two_outputs(availability="99.5%", freshnessSLO="PT26H")
    sla = _product(contract, version)["SLA"]
    assert set(sla) == {"declarative"}
    left_out = _left_out(contract, version)
    for index in (0, 1):
        assert "several outputs" in left_out[f"/exposes/{index}/qos/freshnessSLO"]


def test_one_outputs_objective_is_no_update_frequency() -> None:
    contract = _scheduled(_contract(availability="99.5%", freshnessSLO="PT26H"))
    declarative = _product(contract)["SLA"]["declarative"]
    assert [d["dimension"] for d in declarative["default"]["dimensions"]] == ["uptime"]
    assert "updateFrequency" not in json.dumps(_product(contract)["SLA"])


def test_a_max_age_of_metadata_sla_is_no_update_frequency() -> None:
    contract = _contract()
    contract["metadata"]["sla"] = {"freshness": {"maxAgeHours": 6}}
    assert "updateFrequency" not in json.dumps(_product(contract).get("SLA", {}))


# ── a service level names its output ──────────────────────────────────────


def test_each_output_has_its_own_service_levels() -> None:
    contract = _contract(availability="99.5%")
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "renewals"
    second["qos"] = {"availability": "97%"}
    contract["exposes"].append(second)
    declarative = _product(contract)["SLA"]["declarative"]
    assert declarative["default"]["description"] == {"en": "Service levels of the output loans."}
    assert declarative["renewals"]["description"] == {
        "en": "Service levels of the output renewals."
    }
    assert declarative["renewals"]["dimensions"][0]["objective"] == 97
    assert declarative["renewals"]["dimensions"][0]["description"].startswith("Output renewals.")


@pytest.mark.parametrize(
    ("declared", "written"),
    [
        ("99%", 99),
        ("99.0%", 99),
        ("99.5%", "99.5"),
        ("99.99999999999999999%", "99.99999999999999999"),
    ],
)
def test_an_availability_is_never_rounded(declared: str, written: Any) -> None:
    sla = _product(_contract(availability=declared))["SLA"]
    assert sla["declarative"]["default"]["dimensions"][0]["objective"] == written


# ── a quality target is exact, or it is not written ───────────────────────


@pytest.mark.parametrize("threshold", [0.995, 0.999999, 0.9999999999999999, 95, -0.5])
def test_a_target_odps_cannot_hold_is_left_out(threshold: float) -> None:
    contract = _rules({"type": "completeness", "threshold": threshold})
    assert _quality(contract) == []
    assert "/exposes/0/contract/dq/rules/0" in _left_out(contract)


@pytest.mark.parametrize(("threshold", "objective"), [(0.07, 7), (0.95, 95), (1, 100), (0, 0)])
def test_a_whole_percentage_is_written(threshold: float, objective: int) -> None:
    contract = _rules({"type": "completeness", "threshold": threshold})
    assert [d["objective"] for d in _quality(contract)] == [objective]


@pytest.mark.parametrize("rule_type", ["completeness", "uniqueness"])
def test_without_a_threshold_completeness_and_uniqueness_ask_for_all_rows(rule_type: str) -> None:
    assert [d["objective"] for d in _quality(_rules({"type": rule_type}))] == [100]


@pytest.mark.parametrize(
    "rule",
    [
        {"type": "valid_values"},
        {"type": "accuracy"},
        {"type": "accuracy", "threshold": 1},
        {"type": "validity"},
        {"type": "freshness", "window": "P1D"},
        {"type": "schema"},
        {"type": "anomaly_detection", "threshold": 1},
    ],
)
def test_any_other_rule_states_no_objective_of_its_own(rule: Dict[str, Any]) -> None:
    contract = _rules(rule)
    assert "dataQuality" not in _product(contract)
    assert "/exposes/0/contract/dq/rules/0" in _left_out(contract)


def test_a_rule_without_a_type_is_no_validity_target() -> None:
    contract = _rules({})
    assert "dataQuality" not in _product(contract)


@pytest.mark.parametrize("operator", ["<=", "<", ">", "!="])
def test_an_operator_that_is_no_target_is_left_out(operator: str) -> None:
    contract = _rules({"type": "completeness", "threshold": 0.9, "operator": operator})
    assert _quality(contract) == []
    assert operator in _left_out(contract)["/exposes/0/contract/dq/rules/0"]


@pytest.mark.parametrize(
    ("operator", "threshold", "written"), [("==", 1.0, True), ("==", 0.9, False)]
)
def test_equal_is_a_target_only_for_all_rows(
    operator: str, threshold: float, written: bool
) -> None:
    contract = _rules({"type": "completeness", "threshold": threshold, "operator": operator})
    assert bool(_quality(contract)) is written


def test_a_quality_target_names_output_column_and_operator() -> None:
    contract = _rules({"type": "completeness", "threshold": 0.95, "description": "Known loans."})
    block = _product(contract)["dataQuality"]["declarative"]["default"]
    assert block["description"] == {
        "en": "Quality targets of the output loans. Targets, not measurements."
    }
    assert block["dimensions"][0]["description"] == (
        "Output loans, column loan_id. Share of rows in which the column has a value. Known loans."
    )


@pytest.mark.parametrize("selector", ["loan_id IS NOT NULL", "missing", "*", "", None])
def test_a_rule_that_names_no_column_is_left_out(selector: Any) -> None:
    contract = _rules({"type": "completeness", "selector": selector})
    assert _quality(contract) == []
    assert "/exposes/0/contract/dq/rules/0" in _left_out(contract)


def test_each_column_of_a_completeness_rule_has_its_entry() -> None:
    contract = _rules({"type": "completeness", "selector": "loan_id, branch_id"})
    texts = [d["description"] for d in _quality(contract)]
    assert len(texts) == 2
    assert "column loan_id." in texts[0]
    assert "column branch_id." in texts[1]


def test_a_composite_uniqueness_key_is_one_entry() -> None:
    contract = _rules({"type": "uniqueness", "selector": "loan_id, branch_id"})
    (entry,) = _quality(contract)
    assert "columns loan_id, branch_id together." in entry["description"]


def test_each_output_has_its_own_quality_targets() -> None:
    contract = _rules({"type": "completeness"})
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "renewals"
    contract["exposes"].append(second)
    declarative = _product(contract)["dataQuality"]["declarative"]
    assert list(declarative) == ["default", "renewals"]
    assert declarative["renewals"]["dimensions"][0]["description"].startswith("Output renewals,")


# ── the export says what it left out ──────────────────────────────────────


def _write_contract(tmp_path: Path) -> Path:
    contract = _scheduled(_two_outputs(freshnessSLO="PT24H"))
    contract["exposes"][0]["contract"]["dq"] = {
        "rules": [
            {
                "id": "r",
                "type": "completeness",
                "selector": "loan_id",
                "threshold": 0.995,
                "severity": "warn",
            }
        ]
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return path


def _assert_named_on_stderr(err: str) -> None:
    assert "Left out of the Open Data Product Specification v4.1 document" in err
    assert "/exposes/0/qos/freshnessSLO" in err
    assert "/builds/0/execution/trigger" in err
    assert "99.5 percent" in err


def test_generate_standard_names_what_it_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "odps.json"
    assert (
        generate_standard._export_odps_v4_1(str(_write_contract(tmp_path)), None, str(out), LOG)
        == 0
    )
    _assert_named_on_stderr(capsys.readouterr().err)


def test_odps_export_names_what_it_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = yaml.safe_load(_write_contract(tmp_path).read_text(encoding="utf-8"))
    args = Namespace(out=str(tmp_path / "odps.json"), pretty=True)
    assert odps._export_odps_v4_1(args, contract, LOG) == 0
    _assert_named_on_stderr(capsys.readouterr().err)


def test_export_opds_names_what_it_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    args = Namespace(contract=str(_write_contract(tmp_path)), env=None, out="odps.json")
    assert export_odps.run(args, LOG) == 0
    _assert_named_on_stderr(capsys.readouterr().err)


def test_nothing_is_said_when_nothing_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(availability="99%")), encoding="utf-8")
    out = tmp_path / "odps.json"
    assert generate_standard._export_odps_v4_1(str(path), None, str(out), LOG) == 0
    assert "Left out" not in capsys.readouterr().err


# ── the example of the specification repository ──────────────────────────


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_the_example_states_and_leaves_out_what_the_agreed_mapping_does(version: str) -> None:
    contract = yaml.safe_load((INTEROP / "bike-trips.fluid.yaml").read_text(encoding="utf-8"))
    expected = yaml.safe_load((INTEROP / "bike-trips.odps.yaml").read_text(encoding="utf-8"))
    rendered = OdpsProvider(version=version).render(contract)
    product = rendered["artifacts"]["product"]

    assert product["SLA"] == expected["product"]["SLA"]

    assert product["dataQuality"] == expected["product"]["dataQuality"]

    left_out = {entry["from"] for entry in rendered["left_out"]}
    assert left_out == {
        "/exposes/0/qos/freshnessSLO",
        "/exposes/0/contract/dq/rules/2",
        "/builds/0/execution/trigger",
        "/builds/1/execution/trigger",
    }


# ── nothing is lost without a word ────────────────────────────────────────


@pytest.mark.parametrize("name", ["user_credentials", "api_key", "auth_events", "token_usage"])
@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_an_output_named_like_a_secret_keeps_its_statements(name: str, version: str) -> None:
    contract = _rules({"type": "completeness"})
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = name
    second["qos"] = {"availability": "95%"}
    contract["exposes"].append(second)
    product = _product(contract, version)
    (level,) = product["SLA"]["declarative"].values()
    assert level["description"] == {"en": f"Service levels of the output {name}."}
    assert len(product["dataQuality"]["declarative"]) == 2
    assert len(product["dataAccess"]) == 2
    assert set(product["SLA"]["declarative"]) <= set(product["dataAccess"])


def test_a_rule_description_with_a_secret_leaves_the_target_named() -> None:
    contract = _rules(
        {"type": "completeness", "description": "Rotate the key: password=hunter2abc daily"}
    )
    (entry,) = _quality(contract)
    assert entry["description"].startswith("Output loans, column loan_id.")
    assert "hunter2abc" not in json.dumps(_render(contract))
    assert "/exposes/0/contract/dq/rules/0/description" in _left_out(contract)


@pytest.mark.parametrize("name", ["default", "product"])
def test_a_definition_of_metadata_sla_does_not_replace_an_output(name: str) -> None:
    contract = _contract(availability="99%")
    theirs = {"dimensions": [{"dimension": "latency", "objective": 5, "unit": "seconds"}]}
    contract["metadata"]["sla"] = {"declarative": {name: theirs}}
    declarative = _product(contract)["SLA"]["declarative"]
    assert declarative["default"]["dimensions"][0]["dimension"] == "uptime"
    assert theirs in declarative.values()


@pytest.mark.parametrize(
    ("change", "source"),
    [
        ({"contract": {"quality": [{"rule": "r"}]}}, "/exposes/0/contract/quality"),
        (
            {"contract": {"quality": {"rules": [{"type": "completeness"}]}}},
            "/exposes/0/contract/quality/rules",
        ),
        ({"contract": {"invariants": [{"id": "i"}]}}, "/exposes/0/contract/invariants"),
        ({"contract": {"dq": {"rules": {"a": 1}}}}, "/exposes/0/contract/dq"),
        ({"contract": {"dq": [1]}}, "/exposes/0/contract/dq"),
        ({"qos": "99.9%"}, "/exposes/0/qos"),
    ],
)
def test_what_is_not_read_is_named(change: Dict[str, Any], source: str) -> None:
    contract = _rules({"type": "completeness"})
    expose = contract["exposes"][0]
    for key, value in change.items():
        if key == "contract":
            expose["contract"].update(value)
        else:
            expose[key] = value
    assert source in _left_out(contract)


@pytest.mark.parametrize(
    ("sla", "source"),
    [
        ("99.9% uptime", "/metadata/sla"),
        ({"declarative": [1]}, "/metadata/sla/declarative"),
    ],
)
def test_a_metadata_sla_that_is_not_read_is_named(sla: Any, source: str) -> None:
    contract = _contract(availability="99%")
    contract["metadata"]["sla"] = sla
    assert source in _left_out(contract)
    assert _product(contract)["SLA"]["declarative"]["default"]["dimensions"]


def test_a_window_on_a_quality_rule_is_named() -> None:
    contract = _rules({"type": "completeness", "threshold": 0.99, "window": "P1D"})
    assert [d["objective"] for d in _quality(contract)] == [99]
    assert "/exposes/0/contract/dq/rules/0/window" in _left_out(contract)


def test_contract_text_cannot_add_lines_to_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _rules({"type": "completeness", "operator": "<=\n✓ Wrote 1 doc\u202e"})
    contract["id"] = "a\n✓ Wrote"
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    generate_standard.print_left_out(_render(contract), "specification")
    generate_standard.print_left_out(
        {"left_out": [{"from": "/a", "why": "x\n✓ Wrote 1 doc\u202e"}]}, "specification"
    )
    lines = capsys.readouterr().err.splitlines()
    assert all(line.startswith(("⚠ Left out", "⚠ Written", "  - ")) for line in lines), lines
    assert "\u202e" not in "".join(lines)


# ── no date nobody stated ─────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["4.1", "4.2"])
@pytest.mark.parametrize("held", [None, {"a": 1}, [2024], 2024, True, ""])
def test_a_date_the_contract_does_not_state_is_not_written(version: str, held: Any) -> None:
    contract = _contract()
    if held is not None:
        contract["metadata"].update(created_at=held, updated_at=held)
    details = _product(contract, version)["details"]["en"]
    assert not {"created", "updated"} & set(details)


# ── the status is what the contract says ──────────────────────────────────


def _status(contract: Dict[str, Any], version: str) -> str:
    (details,) = _product(contract, version)["details"].values()
    return details["status"]


def _defaulted(contract: Dict[str, Any], version: str = "4.2") -> Dict[str, str]:
    rendered = OdpsProvider(version=version).render(contract)
    return {entry["field"]: entry["value"] for entry in rendered.get("defaulted", [])}


@pytest.mark.parametrize(
    ("state", "word", "status", "by_default"),
    [
        ("active", None, "production", False),
        ("deprecated", None, "sunset", False),
        ("retired", None, "retired", False),
        ("preview", None, "draft", True),
        ("preview", "active", "draft", True),
        ("active", "experimental", "production", False),
        (None, "active", "production", False),
        (None, "experimental", "draft", True),
        (None, "in review", "draft", True),
        (None, None, "draft", True),
    ],
)
@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_the_status_comes_from_the_lifecycle_state(
    state: Any, word: Any, status: str, by_default: bool, version: str
) -> None:
    contract = _contract()
    if state:
        contract["lifecycle"] = {"state": state}
    if word:
        contract["metadata"]["status"] = word
    assert _status(contract, version) == status
    assert ("status" in _defaulted(contract, version)) is by_default


# ── a required value the contract does not state is named ─────────────────


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_required_values_nobody_stated_are_named(version: str) -> None:
    assert _defaulted(_contract(), version) == {
        "visibility": "private",
        "status": "draft",
        "type": "dataset",
    }


def test_a_stated_visibility_and_state_are_not_named() -> None:
    contract = _contract()
    contract["metadata"]["visibility"] = "public"
    contract["lifecycle"] = {"state": "active"}
    assert set(_defaulted(contract)) == {"type"}


def test_the_export_names_the_defaults_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract()), encoding="utf-8")
    out = tmp_path / "odps.json"
    assert generate_standard._export_odps_v4_1(str(path), None, str(out), LOG) == 0
    err = capsys.readouterr().err
    for line in ("visibility: private", "status: draft", "type: dataset"):
        assert line in err


# ── the format says how an output is read ─────────────────────────────────


def _bound(fmt: str, location: Dict[str, Any], platform: str = "other") -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0]["binding"] = {
        "platform": platform,
        "format": fmt,
        "location": location,
    }
    return contract


@pytest.mark.parametrize(
    ("fmt", "location", "port", "url"),
    [
        (
            "http_api",
            {"baseUrl": "https://api.example.org/v1"},
            "API",
            "https://api.example.org/v1",
        ),
        ("http_api", {}, "API", None),
        ("grpc_api", {"endpoint": "api.example.org:443"}, "gRPC", None),
        ("grpc_api", {"baseUrl": "https://api.example.org"}, "gRPC", "https://api.example.org"),
        ("redshift_serverless", {"workgroup": "w", "database": "d"}, "SQL", None),
        ("redshift_external_schema", {"schema": "s"}, "SQL", None),
    ],
)
@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_the_format_names_the_port_type(
    fmt: str, location: Dict[str, Any], port: str, url: Any, version: str
) -> None:
    item = _product(_bound(fmt, location), version)["dataAccess"]["default"]
    assert item["outputPortType"] == port
    assert item.get("accessURL") == url


# ── an output without a data access profile is named ──────────────────────


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_an_output_without_a_binding_is_named(version: str) -> None:
    contract = _contract()
    contract["exposes"].append({"exposeId": "unbound", "kind": "table"})
    rendered = OdpsProvider(version=version).render(contract)
    assert "/exposes/1" in {entry["from"] for entry in rendered["left_out"]}


def test_an_output_without_a_port_type_is_named_from_4_2() -> None:
    contract = _bound("other", {})
    assert "/exposes/0" in _left_out(contract, "4.2")
    assert "/exposes/0" not in _left_out(contract, "4.1")


# ── a data access profile carries no filler ───────────────────────────────


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_a_data_access_profile_has_no_text_the_contract_does_not_give(version: str) -> None:
    item = _product(_contract(), version)["dataAccess"]["default"]
    assert item["name"] == {"en": "loans"}
    assert "description" not in item

    unnamed = _contract()
    del unnamed["exposes"][0]["exposeId"]
    assert "name" not in _product(unnamed, version)["dataAccess"]["default"]
