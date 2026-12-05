# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff`` reads a Databricks expose's live Unity Catalog table.

It had no Databricks inspector and reported every such expose as not checked. It now
reads the table ``fluid apply`` provisions (``databricks.managed_objects``) with GetTable,
with the credential apply uses and the live check's timeout, and compares its columns
like every other target. The workspace is the stand-in in ``tests/iac/_fake_databricks.py``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from fluid_build.cli._common import CLIError

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

LOGGER = logging.getLogger("test_diff_live_databricks")
TABLE = "garden.beds.plantings"
# Built at runtime so no credential-shaped literal is committed.
TOKEN = "".join(["fake", "-", "garden", "-", "token"])
SCHEMA = [
    {"name": "planting_id", "type": "string", "required": True},
    {"name": "rows_sown", "type": "integer"},
    {"name": "weight", "type": "decimal(12,2)"},
]
LIVE = [
    ("planting_id", "string", False),
    ("rows_sown", "int", True),
    ("weight", "decimal(12,2)", True),
]


def _contract(schema: List[Dict[str, Any]] = SCHEMA) -> Dict[str, Any]:
    doc = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "preflight"
            / "databricks_table.fluid.yaml"
        ).read_text(encoding="utf-8")
    )
    doc["exposes"][0]["contract"]["schema"] = schema
    return doc


class _PlanOnlyProvider:
    def plan(self, contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [{"op": "ensure_table", "resource_type": "table", "resource_id": "plantings"}]


@pytest.fixture
def fake(tmp_path, monkeypatch) -> Iterator[Any]:
    pytest.importorskip("databricks.sdk")
    from fluid_build.cli import diff as diff_mod
    from tests.iac._fake_databricks import FakeDatabricks

    server = FakeDatabricks().start()
    for name in list(os.environ):
        if name.startswith(("DATABRICKS_", "FLUID_PROVIDER", "FLUID_PROJECT", "FLUID_REGION")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_HOST", server.endpoint)
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "garden-warehouse")
    monkeypatch.setattr(diff_mod, "build_provider", lambda *a, **k: _PlanOnlyProvider())
    monkeypatch.chdir(tmp_path)
    try:
        yield server
    finally:
        server.stop()


def _diff(tmp_path: Path, contract: Dict[str, Any]):
    from fluid_build.cli import build_parser

    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = build_parser().parse_args(["diff", str(path), "--out", "diff.json", "--exit-on-drift"])
    try:
        rc, event = args.func(args, LOGGER), None
    except CLIError as exc:
        rc, event = exc.exit_code, exc.event
    report = json.loads((tmp_path / "diff.json").read_text(encoding="utf-8"))
    return rc, event, report["live"]["exposes"][0], report


def test_a_table_matching_the_contract_is_no_drift(fake, tmp_path) -> None:
    fake.create_table(TABLE, LIVE)
    rc, event, expose, _ = _diff(tmp_path, _contract())
    assert (rc, event) == (0, None), expose
    assert expose["status"] == "match"
    assert expose["target"] == f"databricks:{TABLE}"


def test_a_column_added_outside_the_contract_is_drift(fake, tmp_path) -> None:
    fake.create_table(TABLE, LIVE + [("added_by_hand", "string", True)])
    rc, _event, expose, _ = _diff(tmp_path, _contract())
    assert rc != 0
    assert expose["status"] != "match"
    assert "added_by_hand" in json.dumps(expose)


def test_a_changed_type_is_drift(fake, tmp_path) -> None:
    fake.create_table(TABLE, [LIVE[0], ("rows_sown", "string", True), LIVE[2]])
    rc, _event, expose, _ = _diff(tmp_path, _contract())
    assert rc != 0 and expose["status"] != "match"
    assert "rows_sown" in json.dumps(expose)


def test_a_table_not_created_yet_is_absent_not_drift(fake, tmp_path) -> None:
    rc, event, expose, _ = _diff(tmp_path, _contract())
    assert expose["status"] == "absent"
    assert "apply will create it" in expose["detail"]
    assert (rc, event) == (0, None)


def test_a_refused_credential_is_an_error_without_the_token(fake, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABRICKS_AUTH_TYPE", "oauth-m2m")
    rc, event, expose, report = _diff(tmp_path, _contract())
    assert expose["status"] == "error"
    assert TOKEN not in json.dumps(report)
    assert rc != 0


def test_without_the_sdk_the_error_names_the_extra(fake, tmp_path, monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "databricks.sdk", None)
    _rc, _event, expose, _ = _diff(tmp_path, _contract())
    assert expose["status"] == "error"
    assert "install the 'databricks' extra" in expose["detail"]


def test_an_expose_apply_refuses_is_an_error_that_points_to_validate(fake, tmp_path) -> None:
    # Precision 40 is past what Unity Catalog takes, so the emitter refuses the column and
    # provisions no table for the expose.
    schema = [*SCHEMA[:2], {"name": "weight", "type": "decimal(40,2)"}]
    fake.create_table(TABLE, LIVE)
    rc, _event, expose, _ = _diff(tmp_path, _contract(schema))
    assert expose["status"] == "error"
    assert "fluid validate" in expose["detail"]
    assert rc != 0


def test_an_expose_without_an_expose_id_is_found_by_its_position(fake, tmp_path) -> None:
    # The emitter names such an expose by its index, so diff must look it up the same way.
    contract = _contract()
    del contract["exposes"][0]["exposeId"]
    fake.create_table(TABLE, LIVE)
    rc, event, expose, _ = _diff(tmp_path, contract)
    assert expose["status"] == "match", expose
    assert (rc, event) == (0, None)


def test_a_read_that_fails_names_the_error_code_not_the_message(
    fake, tmp_path, monkeypatch
) -> None:
    from databricks.sdk.errors import PermissionDenied

    from fluid_build.iac.providers import databricks_enforce

    def denied(client, name):
        raise PermissionDenied(
            "user gardener@example.test may not read the table", error_code="PERMISSION_DENIED"
        )

    monkeypatch.setattr(databricks_enforce, "read_table", denied)
    rc, _event, expose, report = _diff(tmp_path, _contract())
    assert expose["status"] == "error"
    assert "PERMISSION_DENIED" in expose["detail"]
    assert "gardener@example.test" not in json.dumps(report)
    assert rc != 0


def test_a_read_that_fails_with_a_token_shaped_error_code_names_the_class_only(
    fake, tmp_path, monkeypatch
) -> None:
    from databricks.sdk.errors import PermissionDenied

    from fluid_build.iac.providers import databricks_enforce

    # An error code is repeated only as upper-case words joined by underscores, here as in
    # fluid doctor: a server can put any text in it. Built at runtime so no credential-shaped
    # literal is committed.
    shaped = "".join(["dapi", "0123456789", "abcdef", "0123456789", "abcdef"])

    def denied(client, name):
        raise PermissionDenied("the table is not readable", error_code=shaped)

    monkeypatch.setattr(databricks_enforce, "read_table", denied)
    rc, _event, expose, report = _diff(tmp_path, _contract())
    assert expose["status"] == "error"
    assert "PermissionDenied" in expose["detail"]
    assert shaped not in json.dumps(report)
    assert rc != 0


def test_a_refused_contract_names_the_kind_and_never_the_message(tmp_path) -> None:
    # The emitter's message repeats values resolved from the environment, so a refusal
    # at plan time is named by its kind only, with fluid validate for the reason.
    secret = "".join(["zz", "-", "garden", "-", "value", "-", "42"])
    schema = [*SCHEMA[:2], {"name": "weight", "type": "{{ env.GARDEN_WEIGHT_TYPE }}"}]
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(schema), sort_keys=False), encoding="utf-8")
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("DATABRICKS_", "FLUID_PROVIDER", "FLUID_PROJECT", "FLUID_REGION"))
    }
    env.update(
        {
            "NO_COLOR": "1",
            "HOME": str(tmp_path),
            "DATABRICKS_HOST": "https://garden.cloud.databricks.com",
            "DATABRICKS_TOKEN": TOKEN,
            "DATABRICKS_WAREHOUSE_ID": "garden-warehouse",
            "GARDEN_WEIGHT_TYPE": f"decimal(40,2) {secret}",
        }
    )
    result = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "diff", str(path), "--out", "diff.json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert secret not in out
    assert TOKEN not in out
    assert "databricks-column-type" in out
    assert "fluid validate" in out
