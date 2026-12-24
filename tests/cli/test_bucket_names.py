# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``binding.location.bucket`` written as an address is refused, with the name to write.

``s3://lake`` became ``s3://s3://lake/...`` in every reader, and ``fluid validate`` called the
contract valid. Nothing here starts OpenTofu or reaches a cloud.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli._common import resolve_env_templates_in_contract
from fluid_build.iac.bucket_names import bucket_addresses
from fluid_build.providers.aws.util.warehouse import get_iceberg_warehouse
from fluid_build.util.env_templates import forget_filled_after

pytestmark = [pytest.mark.unit]

CODE = "ERR_CONTRACT_BUCKET_IS_AN_ADDRESS"
WHERE = "exposes[loans].binding.location.bucket"


def _contract(bucket: Any, platform: str = "aws", **location: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": platform,
                    "format": "parquet",
                    "location": {
                        "bucket": bucket,
                        "path": "loans/",
                        "database": "library",
                        "table": "loans",
                        "region": "eu-west-1",
                        **location,
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    }


def _only(contract: Dict[str, Any], **options: Any) -> Any:
    [found] = bucket_addresses(contract, **options)
    assert found.problem.startswith(WHERE)
    return found


class TestTheRule:
    @pytest.mark.parametrize(
        ("platform", "bucket", "name", "folder"),
        [
            ("aws", "s3://lake", "lake", None),
            ("aws", "S3A://lake/", "lake", None),
            ("aws", "s3://lake/raw/daily/", "lake", "raw/daily/"),
            ("aws", "lake/", "lake", None),
            ("aws", "lake/raw", "lake", "raw/"),
            ("aws", "  lake ", "lake", None),
            ("aws", "arn:aws:s3:::lake/raw", "lake", "raw/"),
            ("local", "s3://lake", "lake", None),
            ("databricks", "abfss://lake@account.dfs.core.windows.net", "lake", None),
            ("glue", "s3://lake", "lake", None),
            ("snowflake", "s3://lake", "lake", None),
            ("confluent", "s3://lake", "lake", None),
            ("gcp", "gs://lake", "lake", None),
            ("azure", "abfss://lake@account.dfs.core.windows.net/raw", "lake", "raw/"),
        ],
    )
    def test_the_name_and_the_folder_are_given(self, platform, bucket, name, folder):
        fix = _only(_contract(bucket, platform)).fix

        assert fix.startswith(f"Write bucket: {name}")
        assert ("location.path" in fix) is (folder is not None)
        assert folder is None or f"the folder {folder} " in fix

    @pytest.mark.parametrize(
        ("platform", "bucket"), [("snowflake", "gs://lake"), ("gcp", "s3://lake/raw")]
    )
    def test_no_name_is_given_for_a_bucket_of_another_store(self, platform, bucket):
        found = _only(_contract(bucket, platform))

        assert "location.warehouse" in found.fix and "bucket: lake" not in found.fix

    def test_a_table_without_a_path_keeps_its_own_folder(self):
        contract = _contract("lake/raw")
        del contract["exposes"][0]["binding"]["location"]["path"]
        location = contract["exposes"][0]["binding"]["location"]
        before = get_iceberg_warehouse(location, account_ref="1")

        assert _only(contract).fix == ("Write bucket: lake and location.path: raw/library/loans/")
        location.update(bucket="lake", path="raw/library/loans/")
        assert get_iceberg_warehouse(location, account_ref="1") == before

    @pytest.mark.parametrize(("platform", "scheme"), [("gcp", "gs"), ("snowflake", "s3")])
    @pytest.mark.parametrize("bucket", ["lake/", "lake/raw"])
    def test_an_iceberg_table_that_exists_can_stay(self, platform, scheme, bucket):
        contract = _contract(bucket, platform)
        contract["exposes"][0]["binding"]["format"] = "iceberg"

        address = f"{scheme}://{bucket}/loans"
        assert _only(contract).fix.endswith(f"location.warehouse: {address}")

    @pytest.mark.parametrize(
        ("platform", "form", "warehouse"),
        [("gcp", "parquet", None), ("aws", "iceberg", None), ("gcp", "iceberg", "gs://lake/x")],
    )
    def test_nothing_is_said_of_an_address_the_bucket_does_not_give(
        self, platform, form, warehouse
    ):
        contract = _contract("lake/", platform, **({"warehouse": warehouse} if warehouse else {}))
        contract["exposes"][0]["binding"]["format"] = form

        assert _only(contract).fix == "Write bucket: lake"

    @pytest.mark.parametrize("bucket", ["s3:lake", "lake\\raw", "s3://", "/"])
    def test_what_is_no_name_and_gives_none(self, bucket):
        assert "bucket:" not in _only(_contract(bucket)).fix

    @pytest.mark.parametrize("bucket", ["lake", "lake.example.org", "my_lake-1", "", None, 7])
    def test_a_name_and_no_bucket_pass(self, bucket):
        assert bucket_addresses(_contract(bucket)) == []

    @pytest.mark.parametrize(
        "secret",
        [
            "s3://id:hunter2@lake",  # pragma: allowlist secret
            "lake/?sig=hunter2",
        ],
    )
    def test_what_can_hold_a_key_is_not_repeated(self, secret):
        found = _only(_contract(secret))

        assert "hunter2" not in found.problem + found.fix

    @pytest.mark.parametrize(
        "shape", [{}, {"exposes": None}, {"exposes": [None, {"binding": "x"}, {"binding": {}}]}]
    )
    def test_a_contract_of_another_shape(self, shape):
        assert bucket_addresses(shape) == []


class TestAPlaceholder:
    WRITTEN = "{{ env.LAKE_BUCKET }}"

    @pytest.mark.parametrize("value", ["s3://hidden", "hidden/", "arn:aws:s3:::hidden"])
    def test_is_judged_by_its_value_which_is_not_repeated(self, monkeypatch, value):
        monkeypatch.setenv("LAKE_BUCKET", value)
        found = _only(_contract(self.WRITTEN))

        assert "LAKE_BUCKET" in found.fix and "hidden" not in found.problem + found.fix
        assert bucket_addresses(_contract(self.WRITTEN), fill_in=False) == []

    @pytest.mark.parametrize("value", [None, "", "lake", "lake\n", " lake "])
    def test_a_name_and_an_unset_variable_pass(self, monkeypatch, value: Optional[str]):
        monkeypatch.delenv("LAKE_BUCKET", raising=False)
        if value is not None:
            monkeypatch.setenv("LAKE_BUCKET", value)
        assert bucket_addresses(_contract(self.WRITTEN)) == []

    def test_a_rendered_contract_does_not_give_the_value_away(self, monkeypatch):
        monkeypatch.setenv("LAKE_BUCKET", "s3://hidden")
        with forget_filled_after():
            rendered = resolve_env_templates_in_contract(_contract(self.WRITTEN))
            assert rendered["exposes"][0]["binding"]["location"]["bucket"] == "s3://hidden"
            found = _only(rendered)

        assert "LAKE_BUCKET" in found.fix and "hidden" not in found.problem + found.fix

    @pytest.mark.parametrize("fill_in", [True, False])
    def test_what_is_written_around_it_counts(self, monkeypatch, fill_in):
        monkeypatch.setenv("LAKE_BUCKET", "hidden")
        found = _only(_contract("s3://{{ env.LAKE_BUCKET }}/raw"), fill_in=fill_in)

        assert 'bucket: "{{ env.LAKE_BUCKET }}", and put the folder raw/' in found.fix


def _run(argv: List[Any], capsys) -> Any:
    from fluid_build.cli import main

    code = main([str(arg) for arg in argv])
    shown = capsys.readouterr()
    return code, shown.out + shown.err


def _written(folder: Path, bucket: str) -> Path:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(bucket), sort_keys=False), encoding="utf-8")
    return path


class TestTheCommands:
    @pytest.fixture(autouse=True)
    def _here(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("LAKE_BUCKET", "s3://hidden")

    @pytest.mark.parametrize("bucket", ["s3://lake", "lake/"])
    def test_validate_reports_it_with_the_name(self, tmp_path, capsys, bucket):
        code, shown = _run(["validate", _written(tmp_path, bucket), "--format", "json"], capsys)
        report = json.loads(shown[shown.index("{") : shown.rindex("}") + 1])
        [issue] = [i for i in report["issues"] if "location.bucket" in json.dumps(i)]

        assert code == 1
        assert issue["code"] == CODE
        assert issue["pointer"] == "/exposes/0/binding/location/bucket"
        assert "Write bucket: lake." in issue["message"]

    def test_validate_leaves_a_placeholder_alone(self, tmp_path, capsys):
        contract = _written(tmp_path, "{{ env.LAKE_BUCKET }}")
        _code, shown = _run(["validate", contract, "--format", "json"], capsys)

        assert '"issues"' in shown and CODE not in shown

    @pytest.mark.parametrize("bucket", ["s3://lake", "{{ env.LAKE_BUCKET }}"])
    @pytest.mark.parametrize(
        "command",
        [
            ["plan", "--out", "plan.json"],
            ["generate", "iac", "--out", "module"],
            ["apply", "--yes", "--dry-run"],
        ],
    )
    def test_the_others_stop_and_write_nothing(self, tmp_path, capsys, command, bucket):
        verb = 2 if command[0] == "generate" else 1
        contract = _written(tmp_path, bucket)
        code, shown = _run([*command[:verb], contract, *command[verb:]], capsys)

        assert code == 1 and "bucket_is_an_address" in shown, shown
        assert "hidden" not in shown
        files = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()}
        assert files <= {contract.name, ".fluid/run-id.txt"}
