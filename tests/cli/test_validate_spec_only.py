# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate --spec-only``: the rules of the FLUID specification and no other.

A contract that FLUID allows and a rule of forge-cli refuses passes with the option. A
contract the schema refuses is refused with it, whatever stands beside the file or in the
environment.
"""

from __future__ import annotations

import copy
import json
import socket
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml
from jsonschema import Draft202012Validator

from fluid_build.cli import main
from fluid_build.schema_manager import FluidSchemaManager


def _contract(binding: Dict[str, Any], version: str = "0.7.6", **top: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.orders",
        "name": "Garden shop orders",
        "metadata": {"owner": {"team": "shop"}},
        **top,
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": [{"name": "order_id", "type": "string"}]},
            }
        ],
    }


_BIGQUERY = {
    "platform": "gcp",
    "format": "bigquery_table",
    "location": {"project": "shop", "dataset": "sales", "table": "orders"},
}

#: Right by FLUID, refused by a rule of forge-cli: about a region, a variable and a key.
_RIGHT: Dict[str, Dict[str, Any]] = {
    "a strict sovereignty policy and a binding with no region": _contract(
        _BIGQUERY, sovereignty={"jurisdiction": "EU", "enforcementMode": "strict"}
    ),
    "a Databricks table and no SQL warehouse in the environment": _contract(
        {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"catalog": "shop", "schema": "sales", "table": "orders"},
        }
    ),
    "a KMS key in another location than the dataset": _contract(
        {
            **_BIGQUERY,
            "encryption": {"kms": "projects/shop/locations/europe-west1/keyRings/a/cryptoKeys/b"},
        }
    ),
}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder of the contract, with HOME outside it and no warehouse in the environment."""
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("DATABRICKS_WAREHOUSE_ID", "DATABRICKS_HOST", "FLUID_REF_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(work)
    return work


def _write(folder: Path, document: Any, name: str = "contract.fluid.yaml") -> str:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return str(path)


def _verdict(capsys: pytest.CaptureFixture[str], *argv: str) -> Dict[str, Any]:
    capsys.readouterr()
    code = main(["validate", *argv, "--format", "json"])
    document = json.loads(capsys.readouterr().out)
    document.pop("validation_time", None)
    return {"code": code, **document}


class TestRulesOfForge:
    @pytest.mark.parametrize("case", _RIGHT)
    def test_red_without_the_option_and_green_with_it(
        self, folder: Path, capsys: pytest.CaptureFixture[str], case: str
    ) -> None:
        path = _write(folder, _RIGHT[case])

        assert main(["validate", path]) == 1
        verdict = _verdict(capsys, path, "--spec-only")

        assert (verdict["code"], verdict["errors"], verdict["warnings"]) == (0, [], [])

    def test_the_text_says_what_was_checked(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = _write(folder, _contract(_BIGQUERY))

        assert main(["validate", path, "--spec-only"]) == 0

        lines = capsys.readouterr().out.splitlines()
        assert [line for line in lines if "only the rules of FLUID checked" in line] == [
            "✅ Valid FLUID contract, only the rules of FLUID checked (schema v0.7.6)"
        ]

    def test_quiet_prints_nothing_for_a_right_contract(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = _write(folder, _contract(_BIGQUERY))

        assert main(["validate", path, "--spec-only", "--quiet"]) == 0
        assert capsys.readouterr().out == ""

    def test_nothing_beside_the_file_or_in_the_environment_changes_the_result(
        self, folder: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paths = {
            case: _write(folder, document, f"{number}/contract.fluid.yaml")
            for number, (case, document) in enumerate(_RIGHT.items())
        }
        before = {case: _verdict(capsys, path, "--spec-only") for case, path in paths.items()}

        for path in paths.values():
            beside = Path(path).parent
            (beside / "dbt_project.yml").write_text("name: [broken\n", encoding="utf-8")
            (beside / ".env").write_text("DATABRICKS_WAREHOUSE_ID=x\n", encoding="utf-8")
            (beside / "profiles.yml").write_text("{", encoding="utf-8")
        for name in ("DATABRICKS_WAREHOUSE_ID", "AWS_REGION", "GOOGLE_CLOUD_PROJECT"):
            monkeypatch.setenv(name, "us-east-1")

        for case, path in paths.items():
            assert _verdict(capsys, path, "--spec-only") == before[case]
            assert _verdict(capsys, path, "--spec-only", "--strict") == before[case]


def _paths(node: Any, at: tuple = ()) -> Iterator[tuple]:
    items = node.items() if isinstance(node, dict) else enumerate(node)
    for key, value in items:
        yield (*at, key)
        if isinstance(value, (dict, list)):
            yield from _paths(value, (*at, key))


def _changed(document: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """``document`` with one thing wrong or unusual: each key gone, each value of another type."""
    for path in _paths(document):
        for new in (None, 5, "no such value", [], {"unknownKey": 1}, ...):
            changed = copy.deepcopy(document)
            parent: Any = changed
            for key in path[:-1]:
                parent = parent[key]
            if new is ...:
                del parent[path[-1]]
            else:
                parent[path[-1]] = new
            yield changed


class TestTheSchemaDecides:
    @pytest.mark.parametrize("version", ["0.7.5", "0.7.6", "0.7.7"])
    def test_every_generated_contract_gets_the_answer_of_its_schema(
        self, folder: Path, capsys: pytest.CaptureFixture[str], version: str
    ) -> None:
        schema = Draft202012Validator(FluidSchemaManager().get_schema(version, offline_only=True))
        answers: List[bool] = []
        for number, base in enumerate(_RIGHT.values()):
            for document in _changed({**base, "fluidVersion": version}):
                if document.get("fluidVersion") != version:
                    continue
                path = _write(folder, document, f"{number}.fluid.yaml")
                right = schema.is_valid(document)
                assert main(["validate", path, "--spec-only", "-q"]) == (
                    0 if right else 1
                ), document
                answers.append(right)
        capsys.readouterr()

        assert answers.count(True) > 20 and answers.count(False) > 100

    def test_a_value_only_forge_reads_as_another_is_refused(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = _write(folder, _contract({**_BIGQUERY, "format": "bigquery-table"}))

        assert main(["validate", path]) == 0
        verdict = _verdict(capsys, path, "--spec-only")

        assert verdict["code"] == 1
        assert "bigquery-table" in verdict["errors"][0]


class TestVersions:
    @pytest.mark.parametrize("version", ["0.9.9", "0.7", "0.8.0-preview.1", "next"])
    def test_an_unknown_version_gets_the_words_of_plan_and_no_download(
        self,
        folder: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        version: str,
    ) -> None:
        def refuse(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("a connection was opened")

        monkeypatch.setattr(socket.socket, "connect", refuse)
        monkeypatch.setattr(socket, "getaddrinfo", refuse)
        monkeypatch.setattr(FluidSchemaManager, "_fetch_schema", refuse)
        path = _write(folder, _contract(_BIGQUERY, version))

        assert main(["validate", path, "--spec-only"]) == 1

        text = " ".join(capsys.readouterr().out.split())
        assert f"The contract says fluidVersion '{version}', which this" in text
        assert "does not know" in text

    @pytest.mark.parametrize(
        ("version", "said"),
        [("0.5.7", "no longer supported"), ("0.3.0", "Schema not available for version 0.3.0")],
    )
    def test_an_old_version_is_refused(
        self, folder: Path, capsys: pytest.CaptureFixture[str], version: str, said: str
    ) -> None:
        path = _write(folder, _contract(_BIGQUERY, version))

        assert main(["validate", path, "--spec-only"]) == 1
        assert said in " ".join(capsys.readouterr().out.split())

    def test_no_version_is_refused(self, folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
        document = _contract(_BIGQUERY)
        del document["fluidVersion"]

        verdict = _verdict(capsys, _write(folder, document), "--spec-only")

        assert verdict["code"] == 1
        assert verdict["errors"] == ["No fluidVersion specified in contract"]

    def test_a_version_outside_the_bounds_ends_with_1(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = _write(folder, _contract(_BIGQUERY))

        assert main(["validate", path, "--spec-only", "--min-version", ">=0.7.7"]) == 1


class TestWithOtherOptions:
    def test_a_workspace_checks_each_product_the_same_way(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (folder / "fluid.workspace.yaml").write_text("name: library\n", encoding="utf-8")
        for number, document in enumerate(_RIGHT.values()):
            _write(folder, document, f"p{number}/contract.fluid.yaml")

        assert main(["validate"]) == 1
        capsys.readouterr()
        assert main(["validate", "--spec-only", "--strict"]) == 0

        text = capsys.readouterr().out
        assert "Only the rules of FLUID are checked." in text
        assert "All 3 products valid." in text

    def test_report_sarif_and_diagnostics_hold_the_same_result(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = _write(folder, _RIGHT["a KMS key in another location than the dataset"])
        report = folder / "report.json"

        assert main(["validate", path, "--spec-only", "--report", str(report)]) == 0
        assert json.loads(report.read_text(encoding="utf-8"))["status"] == "pass"
        capsys.readouterr()
        assert main(["validate", path, "--spec-only", "--format", "sarif"]) == 0
        assert json.loads(capsys.readouterr().out)["runs"][0]["results"] == []
        assert main(["validate", path, "--spec-only", "--diagnostics"]) == 0

    def test_a_fragment_is_checked_and_says_so(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = _write(folder, _contract(_BIGQUERY)["exposes"][0], "orders.yaml")
        argv = ["validate", "--fragment", "expose", path, "--spec-only"]

        assert main([*argv, "--schema-version", "0.7.6"]) == 0
        assert "only the rules of FLUID checked" in capsys.readouterr().out
        assert main([*argv, "--schema-version", "0.9.9"]) == 1
        assert "does not know" in " ".join(capsys.readouterr().out.split())

    def test_a_bundle_is_refused_in_one_sentence(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bundle = folder / "orders.tgz"
        bundle.write_bytes(b"")

        assert main(["validate", str(bundle), "--spec-only"]) == 1
        text = " ".join(capsys.readouterr().out.split())
        assert "--spec-only checks a contract file, not a .tgz bundle" in text
