# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the other commands do with a ``kind: data_profile`` expose: it has no schema, so
nothing may need one, and no command may write its declaration as a table."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli._common import CLIError
from fluid_build.cli.contract_validation import ContractValidator, ValidationReport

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


def _write(tmp_path: Path, doc: Dict[str, Any]) -> Path:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_fluid_test_needs_no_schema_on_a_profile():
    validator = ContractValidator.__new__(ContractValidator)
    validator.provider_name = "local"
    validator.check_data = False
    validator.report = ValidationReport(
        contract_path="c.yaml",
        contract_id="library.circulation.loans",
        contract_version="1.0.0",
        validation_time=datetime.now(),
        duration=0,
    )
    exposes = _base()["exposes"]
    validator._validate_single_expose(exposes[1], 1)
    assert [i.message for i in validator.report.issues if i.severity == "error"] == []
    table = dict(exposes[0])
    del table["contract"]
    validator._validate_single_expose(table, 0)
    errors = [i.message for i in validator.report.issues if i.severity == "error"]
    assert errors == ["Missing required field 'schema' in exposed data product"]


def test_product_add_refuses_to_write_a_profile_stub(tmp_path):
    from fluid_build.cli import product_add

    path = _write(tmp_path, _base())
    before = path.read_text(encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path),
        what="exposure",
        id="loans_profile_2",
        type="data_profile",
        platform=None,
        location=None,
        description=None,
    )
    with pytest.raises(CLIError) as raised:
        product_add._add_exposure(_base(), args)
    assert raised.value.event == "product_add_data_profile"
    assert path.read_text(encoding="utf-8") == before


def test_the_odcs_contract_of_a_profile_has_no_columns(tmp_path):
    from fluid_build.cli import main

    out = tmp_path / "odcs"
    out.mkdir()
    path = _write(tmp_path, _base())
    assert main(["generate", "standard", str(path), "--format", "odcs", "--out", str(out)]) == 0
    docs = {
        doc["id"]: doc
        for file in sorted(out.iterdir())
        for doc in yaml.safe_load_all(file.read_text(encoding="utf-8"))
    }
    profile = docs["library.circulation.loans.loans_profile"]
    assert profile.get("schema") in (None, [])
    assert docs["library.circulation.loans.loans"]["schema"]


def test_the_odps_port_of_a_profile_is_a_json_file_and_has_no_fields(tmp_path):
    from fluid_build.cli import main

    out = tmp_path / "odps.json"
    path = _write(tmp_path, _base())
    assert (
        main(["generate", "standard", str(path), "--format", "odps-v4.1", "--out", str(out)]) == 0
    )
    access = json.loads(out.read_text(encoding="utf-8"))["product"]["dataAccess"]
    port = access["loans_profile"]
    assert port["outputPortType"] == "file"
    assert port["format"] == "JSON"
    assert "schema" not in port


@pytest.mark.parametrize(
    "platform, source, profile, store, table",
    [
        (
            "aws",
            {
                "format": "iceberg",
                "location": {
                    "database": "circulation",
                    "table": "loans",
                    "bucket": "library-lake",
                    "region": "eu-west-1",
                },
            },
            {"format": "json", "location": {"bucket": "library-profiles", "path": "loans/"}},
            ("aws_s3_bucket", "library-profiles", "bucket"),
            "aws_glue_catalog_table",
        ),
        (
            "gcp",
            {
                "format": "bigquery_table",
                "location": {
                    "project": "library-project",
                    "dataset": "circulation",
                    "table": "loans",
                    "region": "europe-west1",
                },
            },
            {
                "format": "json",
                "location": {
                    "bucket": "library-profiles",
                    "path": "loans/",
                    "project": "library-project",
                    "region": "europe-west1",
                },
            },
            ("google_storage_bucket", "library-profiles", "name"),
            "google_bigquery_table",
        ),
    ],
)
def test_the_iac_stores_a_profile_like_a_file_and_creates_no_table(
    tmp_path, platform, source, profile, store, table
):
    from fluid_build.cli import main

    doc = _base()
    doc["exposes"][0]["binding"] = {"platform": platform, **source}
    doc["exposes"][1]["binding"] = {"platform": platform, **profile}
    path = _write(tmp_path, doc)
    out = tmp_path / "iac"
    assert main(["generate", "iac", str(path), "--out", str(out)]) == 0
    resources = json.loads((out / "main.tf.json").read_text(encoding="utf-8"))["resource"]
    kind, name, key = store
    assert name in [r[key] for r in resources[kind].values()]
    assert len(resources[table]) == 1, "only the source is a table"


#: A profile bound where a provider would make it a table, per platform.
_TABLE_SHAPED = {
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "LIBRARY", "schema": "CIRCULATION", "table": "LOANS_PROFILE"},
    },
    "local": {
        "platform": "local",
        "format": "parquet",
        "location": {"path": "data/profiles/loans.parquet"},
    },
    "aws": {
        "platform": "aws",
        "format": "iceberg",
        "location": {"database": "circulation", "table": "loans_profile", "bucket": "lib-lake"},
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "library-project", "dataset": "circ", "table": "loans_profile"},
    },
    "databricks": {
        "platform": "databricks",
        "format": "json",
        "location": {"catalog": "library", "schema": "circ", "table": "loans_profile"},
    },
}


def _table_shaped(platform: str) -> Dict[str, Any]:
    doc = _base()
    doc["exposes"][1]["binding"] = _TABLE_SHAPED[platform]
    return doc


@pytest.mark.parametrize("platform", sorted(_TABLE_SHAPED))
def test_validate_refuses_a_profile_bound_as_a_table(platform):
    from fluid_build.data_profile import lint_contract

    doc = _table_shaped(platform)
    pointers = [f.pointer for f in lint_contract(doc) if f.severity == "error"]
    field = "platform" if platform in ("databricks", "snowflake") else "format"
    assert f"/exposes/1/binding/{field}" in pointers


@pytest.mark.parametrize("platform", sorted(_TABLE_SHAPED))
@pytest.mark.parametrize("command", ["plan", "apply", "diff", "generate-iac"])
def test_no_command_plans_a_profile_as_a_table(tmp_path, capsys, monkeypatch, platform, command):
    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path, _table_shaped(platform))
    argv = {
        "plan": ["plan", str(path), "--out", str(tmp_path / "plan.json")],
        "apply": ["apply", str(path), "--yes"],
        "diff": ["diff", str(path), "--no-live"],
        "generate-iac": ["generate", "iac", str(path), "--out", str(tmp_path / "iac")],
    }[command]
    rc = main(argv)
    captured = capsys.readouterr()
    text = " ".join((captured.out + captured.err).split())
    assert rc == 1, text
    assert "ERR_DATA_PROFILE_BINDING_REFUSED" in text, text
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / "iac" / "main.tf.json").exists()
    assert not (tmp_path / "runtime" / "out").exists() or not any(
        (tmp_path / "runtime" / "out").glob("*.parquet")
    )


def test_a_json_profile_passes_the_gate(tmp_path, capsys, monkeypatch):
    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path, _base())
    assert main(["plan", str(path), "--out", str(tmp_path / "plan.json")]) == 0


def test_fluid_test_reports_a_profile_as_not_checked():
    validator = ContractValidator.__new__(ContractValidator)
    validator.provider_name = "local"
    validator.check_data = True
    validator.validation_provider = None
    validator.report = ValidationReport(
        contract_path="c.yaml",
        contract_id="library.circulation.loans",
        contract_version="1.0.0",
        validation_time=datetime.now(),
        duration=0,
    )
    validator._validate_single_expose(_base()["exposes"][1], 1)
    issues = [(i.severity, i.message) for i in validator.report.issues]
    assert [s for s, _ in issues] == ["info"]
    assert "Data profile not checked" in issues[0][1]


def test_product_add_refuses_a_dq_rule_on_a_profile():
    from fluid_build.cli import product_add

    args = argparse.Namespace(
        what="dq",
        id="q1",
        type="completeness",
        expose="loans_profile",
        description=None,
        location=None,
        platform=None,
    )
    doc = _base()
    with pytest.raises(CLIError) as raised:
        product_add._add_dq_check(doc, args)
    assert raised.value.event == "product_add_data_profile"
    assert "contract" not in doc["exposes"][1]


def _with_build(engine: str = "sql") -> Dict[str, Any]:
    doc = _base()
    doc["builds"] = [
        {
            "id": "load_loans",
            "pattern": "embedded-logic",
            "engine": engine,
            "properties": {
                "sql": "SELECT 'm1' AS member_id, 1.5 AS late_fee, 'b' AS branch, "
                "'x' AS membership, 'e' AS event_type, CURRENT_TIMESTAMP AS event_ts"
            },
            "outputs": ["loans"],
        }
    ]
    return doc


def test_the_local_planner_lands_nothing_for_a_profile():
    from fluid_build.providers.local.planner import plan_actions, validate_plan

    actions = plan_actions(_with_build())
    landed = [a for a in actions if a.get("op") == "materialize"]
    assert [a.get("resource_id") or a.get("payload", {}).get("expose_id") for a in landed] != []
    assert all("loans_profile" not in json.dumps(a) for a in landed)
    assert validate_plan(actions, report=False)[0] is True


@pytest.mark.parametrize("engine", ["dataform", "dbt"])
def test_no_transformation_engine_models_a_profile(tmp_path, engine):
    from fluid_build.cli import main

    doc = _with_build(engine)
    path = _write(tmp_path, doc)
    out = tmp_path / "out"
    main(["generate", "transformation", str(path), "--output", str(out)])
    written = [p for p in out.rglob("*") if p.is_file()]
    assert written, "the engine wrote its files"
    assert not any("loans_profile" in p.name for p in written)
    assert not any("loans_profile" in p.read_text(errors="replace") for p in written)


def test_policy_check_asks_no_dq_rule_of_a_profile():
    from fluid_build.policy.schema_engine import SchemaBasedPolicyEngine

    result = SchemaBasedPolicyEngine(_base()).enforce_all()
    profile = [v for v in result.violations if v.expose_id == "loans_profile"]
    assert not any("freshness" in v.message for v in profile)


# -- the judge's round: what still made a table or landed rows --------------------------------


@pytest.mark.parametrize(
    "binding, pointer",
    [
        (
            {
                "platform": "aws",
                "format": "json",
                "location": {"bucket": "b", "path": "p/", "database": "lib", "table": "t"},
            },
            "/exposes/1/binding/location/database",
        ),
        (
            {
                "platform": "gcp",
                "format": "json",
                "location": {"project": "p", "dataset": "circ", "table": "t"},
            },
            "/exposes/1/binding/location/dataset",
        ),
        (
            {"platform": "local", "format": "json", "location": {"path": "p/", "table": "t"}},
            "/exposes/1/binding/location/table",
        ),
        (
            {
                "platform": "aws",
                "format": "json",
                "location": {"bucket": "b", "path": "p/"},
                "governance": {"lakeFormation": {"grants": []}},
            },
            "/exposes/1/binding/governance",
        ),
        (
            {"platform": "aws", "format": "json", "location": "s3://b/p/"},
            "/exposes/1/binding/location",
        ),
    ],
)
def test_a_profile_binding_is_a_file_location_and_nothing_else(tmp_path, capsys, binding, pointer):
    from fluid_build.cli import main
    from fluid_build.data_profile import lint_contract

    doc = _base()
    doc["exposes"][1]["binding"] = binding
    assert pointer in [f.pointer for f in lint_contract(doc) if f.severity == "error"]
    path = _write(tmp_path, doc)
    rc = main(["generate", "iac", str(path), "--out", str(tmp_path / "iac")])
    assert rc == 1
    # What the schema refuses comes first: here a location in one string.
    schema = isinstance(binding["location"], str)
    code = "GENERATE_IAC_CONTRACT_INVALID" if schema else "DATA_PROFILE_BINDING_REFUSED"
    assert f"ERR_{code}" in " ".join(capsys.readouterr().out.split())
    assert not (tmp_path / "iac" / "main.tf.json").exists()


@pytest.mark.parametrize("staged", [False, True])
def test_no_build_writes_a_profile(tmp_path, capsys, monkeypatch, staged):
    from fluid_build.cli import main
    from fluid_build.data_profile import lint_contract

    doc = _with_build()
    if staged:
        doc["builds"][0].update(
            pattern="multi-stage",
            outputs=[],
            properties={
                "stages": [
                    {
                        "name": "land",
                        "pattern": "embedded-logic",
                        "properties": {"sql": "SELECT 1 AS x"},
                        "outputs": ["loans_profile"],
                    }
                ]
            },
        )
        pointer = "/builds/0/properties/stages/0/outputs/0"
    else:
        doc["builds"][0]["outputs"] = ["loans", "loans_profile"]
        pointer = "/builds/0/outputs/1"
    assert pointer in [f.pointer for f in lint_contract(doc) if f.severity == "error"]
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path, doc)
    rc = main(["apply", str(path), "--mode", "amend-and-build", "--yes"])
    text = " ".join(capsys.readouterr().out.split())
    assert rc == 1 and "ERR_DATA_PROFILE_BINDING_REFUSED" in text, text
    assert not (tmp_path / "data" / "profiles").exists()


def test_a_column_the_source_masks_is_not_profiled():
    from fluid_build.data_profile import lint_contract

    doc = _base()
    doc["exposes"][0]["policy"] = {
        "privacy": {"masking": [{"column": "branch", "strategy": "hash"}]}
    }
    errors = [f.pointer for f in lint_contract(doc) if f.severity == "error"]
    assert errors == ["/exposes/1/profile/columns/2/name"]


def _external_source(doc: Dict[str, Any]) -> Dict[str, Any]:
    source = doc["exposes"][0]
    source.update(kind="topic", producer={"kind": "external"})
    source["binding"] = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "loans"},
    }
    return doc


def test_a_build_without_outputs_is_refused_beside_a_profile(tmp_path, capsys, monkeypatch):
    from fluid_build.cli import main
    from fluid_build.data_profile import lint_contract

    doc = _external_source(_with_build())
    del doc["builds"][0]["outputs"]
    assert "/builds/0/outputs" in [f.pointer for f in lint_contract(doc) if f.severity == "error"]
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path, doc)
    rc = main(["apply", str(path), "--mode", "amend-and-build", "--yes"])
    text = " ".join(capsys.readouterr().out.split())
    assert rc == 1 and "ERR_DATA_PROFILE_BINDING_REFUSED" in text, text
    assert not (tmp_path / "data" / "profiles").exists()


def test_no_guess_lands_a_build_in_a_profile():
    from types import SimpleNamespace

    from fluid_build.build_runners._acquisition_common import landed_expose
    from fluid_build.util.contract import build_output_exposes

    doc = _external_source(_with_build())
    del doc["builds"][0]["outputs"]
    assert build_output_exposes(doc, doc["builds"][0]) == []
    ctx = SimpleNamespace(contract=doc, build_id="load_loans")
    assert landed_expose(ctx).get("kind") != "data_profile"
    doc["exposes"].reverse()
    ctx = SimpleNamespace(contract=doc, build_id="not_listed")
    assert landed_expose(ctx).get("kind") != "data_profile"


def test_fluid_test_reads_a_kind_of_any_shape():
    validator = ContractValidator.__new__(ContractValidator)
    validator.provider_name = "local"
    validator.check_data = False
    validator.report = ValidationReport(
        contract_path="c.yaml",
        contract_id="library.circulation.loans",
        contract_version="1.0.0",
        validation_time=datetime.now(),
        duration=0,
    )
    expose = dict(_base()["exposes"][0], kind=["table"])
    validator._validate_single_expose(expose, 0)
