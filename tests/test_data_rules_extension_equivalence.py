# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The same product with its data rules in FLUID 0.7.7 and in the extension of 0.8.0 gets the
same steps of a plan, the same dbt tests, the same OpenTofu and the same verdict of
``fluid test``, on rows that keep the rules and on rows that break them."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import pytest

from fluid_build import _forge_extensions as ext
from fluid_build.cli import main
from tests.data_rules_product import RULES, new_product, old_product, write_product

pytest.importorskip("duckdb")

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

FORMS: Dict[str, Callable[[], Dict[str, Any]]] = {"old": old_product, "new": new_product}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    return tmp_path


def _in_each(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: str,
    result: Callable[[Path], Any],
    *,
    change: Callable[[Dict[str, Any]], None] = lambda product: None,
    rows: str = "good",
) -> Dict[str, Tuple[int, Any]]:
    """The exit code of ``fluid <argv>`` and what ``result`` reads after it, for each form, each
    in a folder of the same name so that paths read alike."""
    found = {}
    for form, product in FORMS.items():
        folder = home / form / "shop"
        made = product()
        change(made)
        write_product(folder, made, rows)
        monkeypatch.chdir(folder)
        code = main(argv.split())
        found[form] = (code, result(folder))
    return found


def _alike(value: Any, folder: Path) -> Any:
    """``value`` without what names the version or the folder."""
    text = json.dumps(value, sort_keys=True, default=str)
    text = text.replace(str(folder), "<folder>").replace(str(folder.resolve()), "<folder>")
    return json.loads(text.replace("0.8.0-preview.1", "0.7.7"))


def _in_snowflake(product: Dict[str, Any]) -> None:
    for expose in product["exposes"]:
        expose["binding"] = {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {
                "database": "GARDEN",
                "schema": "SHOP",
                "table": expose["exposeId"].upper(),
            },
        }


def _in_aws(product: Dict[str, Any]) -> None:
    for expose in product["exposes"]:
        expose["binding"] = {
            "platform": "aws",
            "format": "parquet",
            "location": {
                "region": "eu-central-1",
                "database": "garden_shop",
                "table": expose["exposeId"],
                "bucket": "garden-shop-example",
                "path": f"{expose['exposeId']}/",
            },
        }


def _as_0_7_7_had_it(node: Any) -> Any:
    """``node`` of a step with each part of the extension at its place of 0.7.7: a step repeats
    the contract, or columns of it, as the plan holds them: as written."""
    if isinstance(node, list):
        return [_as_0_7_7_had_it(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = dict(ext.for_engines(node) if "fluidVersion" in node else node)
    extensions = dict(node.get("extensions") or {})
    held = extensions.pop(RULES, {})
    node.update({k: v for k, v in held.items() if k in ("identifierFormat", "sharedAttribute")})
    if "extensions" in node:
        node["extensions"] = extensions
        if not extensions:
            del node["extensions"]
    return {key: _as_0_7_7_had_it(value) for key, value in node.items()}


@pytest.mark.parametrize("cloud", [None, _in_snowflake, _in_aws], ids=["local", "snow", "aws"])
def test_the_same_steps_of_a_plan(home: Path, monkeypatch: pytest.MonkeyPatch, cloud: Any) -> None:
    def steps(folder: Path) -> Any:
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        assert ext.READ_MARK not in json.dumps(plan)
        return _alike(_as_0_7_7_had_it(plan["actions"]), folder)

    argv = "plan contract.fluid.yaml --out plan.json"
    change = cloud or (lambda product: None)
    found = _in_each(home, monkeypatch, argv, steps, change=change)

    assert found["new"] == found["old"]
    assert found["old"][0] == 0 and found["old"][1]


def test_the_same_dbt_tests(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def written(folder: Path) -> Dict[str, str]:
        return {
            str(path.relative_to(folder)): path.read_text(encoding="utf-8")
            for path in sorted(folder.rglob("*"))
            if path.suffix in (".yml", ".sql")
        }

    argv = "generate dbt-tests contract.fluid.yaml --out schema.yml --macros-dir macros"
    found = _in_each(home, monkeypatch, argv, written)

    assert found["new"] == found["old"]
    assert "total_adds_up" in found["old"][1]["schema.yml"]
    assert "amount_positive" in found["old"][1]["schema.yml"]


@pytest.mark.parametrize("cloud", [_in_snowflake, _in_aws], ids=["snowflake", "aws"])
def test_the_same_opentofu(
    home: Path, monkeypatch: pytest.MonkeyPatch, cloud: Callable[[Dict[str, Any]], None]
) -> None:
    def module(folder: Path) -> Any:
        files = sorted((folder / "tofu").rglob("*.tf.json"))
        texts = "\n".join(path.read_text(encoding="utf-8") for path in files)
        # The copy of the contract beside a table keeps no extension's content, so it
        # differs, and nothing else does.
        texts = re.sub(r'"fluid_contract": "(?:[^"\\]|\\.)*"', '"fluid_contract": ""', texts)
        texts = re.sub(r'"comment": "FLUID product: (?:[^"\\]|\\.)*"', '"comment": ""', texts)
        return _alike(texts, folder)

    argv = "generate iac contract.fluid.yaml --out tofu"
    found = _in_each(home, monkeypatch, argv, module, change=cloud)

    assert found["new"] == found["old"]
    assert found["old"][0] == 0 and "resource" in found["old"][1]


@pytest.mark.parametrize("rows, code", [("good", 0), ("bad", 1)])
def test_the_same_verdict_of_fluid_test(
    home: Path, monkeypatch: pytest.MonkeyPatch, rows: str, code: int
) -> None:
    def verdict(folder: Path) -> Any:
        report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        return (
            report.get("is_valid"),
            sorted(
                (issue.get("severity"), issue.get("message")) for issue in report.get("issues", [])
            ),
        )

    argv = "test contract.fluid.yaml --output json --output-file report.json"
    found = _in_each(home, monkeypatch, argv, verdict, rows=rows)

    assert found["new"] == found["old"]
    assert found["old"][0] == code
    said = json.dumps(found["old"][1])
    assert ("total_adds_up" in said and "amount_positive" in said) is (rows == "bad")
