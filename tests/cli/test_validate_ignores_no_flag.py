# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A flag ``fluid validate`` accepts does what it says, or is refused by name.

``--probe`` was never read. A run over a workspace dropped ``--schema-version``,
``--min-version``, ``--max-version``, ``--format json`` and ``--report``, and a single contract
dropped ``--report``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main

pytestmark = pytest.mark.unit


def _document(name: str, version: str = "0.7.6", **fields: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": f"library.{name}",
        "name": name,
        "description": f"The {name} of a public library.",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "exposes": [
            {
                "exposeId": name,
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": f"{name}.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
        **fields,
    }


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two valid products: ``books`` on 0.7.6 and ``loans`` on 0.7.5."""
    (tmp_path / "fluid.workspace.yaml").write_text("name: library\n", encoding="utf-8")
    for name, version in (("books", "0.7.6"), ("loans", "0.7.5")):
        _put(tmp_path, name, _document(name, version))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _put(root: Path, name: str, document: Dict[str, Any]) -> Path:
    path = root / name / "contract.fluid.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _flat(capsys: pytest.CaptureFixture[str]) -> str:
    out = capsys.readouterr()
    return " ".join((out.out + out.err).split())


# -- --probe -------------------------------------------------------------------------------


@pytest.mark.parametrize("named", [True, False], ids=["a contract", "a workspace"])
def test_probe_is_refused_and_names_what_checks_live(
    workspace: Path, capsys: pytest.CaptureFixture[str], named: bool
) -> None:
    contract = [str(workspace / "books" / "contract.fluid.yaml")] if named else []

    assert main(["validate", *contract, "--probe"]) == 1

    text = _flat(capsys)
    assert "validate_probe_unsupported" in text
    assert "never ran a probe" in text
    for command in (
        "fluid secrets check <contract> --resolve",
        "fluid doctor --contract <contract> --operation apply --live",
    ):
        assert command in text


def test_the_commands_the_refusal_names_exist() -> None:
    from fluid_build.cli import build_parser

    parser = build_parser()
    parser.parse_args(["secrets", "check", "contract.fluid.yaml", "--resolve"])
    parser.parse_args(
        ["doctor", "--contract", "contract.fluid.yaml", "--operation", "apply", "--live"]
    )


# -- a workspace -----------------------------------------------------------------------------


def test_a_workspace_of_valid_products_passes(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["validate"]) == 0
    assert "All 2 products valid." in _flat(capsys)


@pytest.mark.parametrize(
    "flags, said",
    [
        (["--min-version", ">=0.7.6"], "schema version 0.7.5 is not --min-version >=0.7.6"),
        (["--max-version", "<0.7.6"], "schema version 0.7.6 is not --max-version <0.7.6"),
    ],
)
def test_a_version_limit_holds_for_every_product(
    workspace: Path, capsys: pytest.CaptureFixture[str], flags: list, said: str
) -> None:
    assert main(["validate", *flags]) == 1

    text = _flat(capsys)
    assert said in text
    assert "Result: 1 passed, 1 failed" in text


def test_a_schema_version_is_the_one_every_product_is_checked_against(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["validate", "--schema-version", "0.7.6", "--format", "json"])

    products = json.loads(capsys.readouterr().out)["products"]
    assert {p["schema_version"] for p in products} == {"0.7.6"}


def test_json_holds_one_result_per_product_and_nothing_else_is_printed(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(workspace, "loans", {**_document("loans"), "name": 5})

    assert main(["validate", "--format", "json"]) == 1

    document = json.loads(capsys.readouterr().out)
    assert document["workspace"] == "library"
    assert document["valid"] is False
    assert [(p["name"], p["valid"]) for p in document["products"]] == [
        ("books", True),
        ("loans", False),
    ]
    assert document["products"][1]["issues"][0]["severity"] == "error"


def test_a_contract_that_cannot_be_loaded_is_a_result_too(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (workspace / "loans" / "contract.fluid.yaml").write_text("exposes: [", encoding="utf-8")

    assert main(["validate", "--format", "json"]) == 1

    loans = json.loads(capsys.readouterr().out)["products"][1]
    assert loans["valid"] is False
    assert loans["errors"][0].startswith("load error: ")


def test_the_report_of_a_workspace_holds_every_product(workspace: Path) -> None:
    _put(workspace, "loans", {**_document("loans"), "name": 5})

    assert main(["validate", "--report", "out/report.json"]) == 1

    report = json.loads((workspace / "out" / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "fail"
    assert report["summary"]["error"] >= 1
    assert [p["name"] for p in report["products"]] == ["books", "loans"]
    assert {issue["product"] for issue in report["issues"]} == {"loans"}
    assert len(report["issues"]) == report["summary"]["total"]


def test_a_product_of_an_old_version_is_told_to_upgrade(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(workspace, "loans", _document("loans", "0.5.7"))

    assert main(["validate"]) == 1

    assert "upgrade the contract to fluidVersion 0.7.x" in _flat(capsys)


def test_quiet_prints_the_products_that_fail_and_nothing_else(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["validate", "--quiet"]) == 0
    text = _flat(capsys)
    assert not [said for said in ("books", "loans", "Validating", "products valid") if said in text]

    _put(workspace, "loans", {**_document("loans"), "name": 5})

    assert main(["validate", "--quiet"]) == 1
    text = _flat(capsys)
    assert "loans" in text and "books" not in text


def test_show_schema_asks_for_one_contract(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["validate", "--show-schema"]) == 1

    assert "run fluid validate <contract.fluid.yaml> --show-schema" in _flat(capsys)


# -- --report of one contract ----------------------------------------------------------------


@pytest.mark.parametrize("output", ["text", "json"])
@pytest.mark.parametrize("name, status", [("books", "pass"), (5, "fail")])
def test_the_report_of_a_contract_is_written_whatever_is_printed(
    workspace: Path, capsys: pytest.CaptureFixture[str], output: str, name: Any, status: str
) -> None:
    path = _put(workspace, "books", {**_document("books"), "name": name})

    code = main(["validate", str(path), "--report", "report.json", "--format", output])

    assert code == (0 if status == "pass" else 1)
    report = json.loads((workspace / "report.json").read_text(encoding="utf-8"))
    assert report["input"].endswith("books/contract.fluid.yaml")
    assert (report["strict"], report["status"]) == (False, status)
    assert report["summary"]["error"] == len(report["errors"])
    assert report["valid"] is (status == "pass")
    if output == "json":
        assert json.loads(capsys.readouterr().out)["errors"] == report["errors"]


@pytest.mark.parametrize("report", ["books", "loans"], ids=["the contract", "another contract"])
@pytest.mark.parametrize("text", [None, "exposes: ["], ids=["valid", "cannot be loaded"])
def test_a_report_never_replaces_a_contract(
    workspace: Path, capsys: pytest.CaptureFixture[str], report: str, text: Any
) -> None:
    path = workspace / "books" / "contract.fluid.yaml"
    target = workspace / report / "contract.fluid.yaml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    before = target.read_bytes()

    assert main(["validate", str(path), "--report", str(target)]) == 1

    assert target.read_bytes() == before
    assert "is a contract, and the report would replace it" in _flat(capsys)


@pytest.mark.parametrize(
    "text, flags",
    [("exposes: [", []), (None, ["--min-version", ">=0.7.6"])],
    ids=["cannot be loaded", "refused version"],
)
def test_a_run_that_stops_replaces_an_earlier_report(
    workspace: Path, text: Any, flags: list
) -> None:
    path = workspace / "loans" / "contract.fluid.yaml"
    assert main(["validate", str(path), "--report", "report.json"]) == 0
    if text is not None:
        path.write_text(text, encoding="utf-8")

    assert main(["validate", str(path), "--report", "report.json", *flags]) != 0

    report = json.loads((workspace / "report.json").read_text(encoding="utf-8"))
    assert (report["status"], report["valid"], report["summary"]["error"]) == ("fail", False, 1)
    assert len(report["issues"]) == 1
