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


def test_the_odps_port_of_a_profile_is_typed_and_has_no_fields(tmp_path):
    from fluid_build.cli import main

    out = tmp_path / "odps.json"
    path = _write(tmp_path, _base())
    assert (
        main(["generate", "standard", str(path), "--format", "odps-v4.1", "--out", str(out)]) == 0
    )
    ports = json.loads(out.read_text(encoding="utf-8"))["product"]["_legacy"]["outputPorts"]
    port = next(p for p in ports if p["id"] == "loans_profile")
    assert port["type"] == "data_profile"
    assert port["schema"]["fields"] == []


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
