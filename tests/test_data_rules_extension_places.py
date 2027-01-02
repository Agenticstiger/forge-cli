# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Who reads the rules about data of a 0.8 contract without a command in between, such as a program
that uses Forge as a library, and the place that a message names: where the author wrote the rule.
"""

from __future__ import annotations

import copy
import json
import logging
import tarfile
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from fluid_build import _forge_extensions as ext
from fluid_build import api
from fluid_build._contract_loader import load_contract_with_overlay
from fluid_build.cli import main
from fluid_build.data_rules import lint_contract
from fluid_build.fluid_sql import compile_rules, judge_rules
from fluid_build.forge.core.plan_digest import compute_contract_digest
from fluid_build.schema_manager import FluidSchemaManager
from tests.data_rules_product import PREVIEW, RULES, new_product, old_product, write_product

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

LOG = logging.getLogger(__name__)
_HERE = f"/exposes/1/extensions/{RULES}"


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    return tmp_path / "work"


def _rules(product: Dict[str, Any]) -> Dict[str, Any]:
    return product["exposes"][1]["extensions"][RULES]


class TestALibraryCall:
    """Each takes the contract as ``load_contract`` gives it: the written one."""

    def test_every_rule_is_compiled(self) -> None:
        old, new = compile_rules(old_product()), compile_rules(new_product())

        assert [(r.id, r.kind, r.status) for r in new] == [(r.id, r.kind, r.status) for r in old]
        assert {"amount_positive", "total_adds_up"} <= {r.id for r in new}

    def test_a_rule_says_where_it_stands(self) -> None:
        paths = {rule.id: rule.path for rule in compile_rules(new_product())}

        assert paths["amount_positive"] == ("exposes", 1, "extensions", RULES, "invariants", 0)
        assert paths["total_adds_up"] == ("exposes", 1, "extensions", RULES, "conditions", 0)

    def test_the_form_for_the_engines_gives_the_same_rules(self) -> None:
        read = api.expand_extensions(new_product())

        assert [r.id for r in compile_rules(read)] == [r.id for r in compile_rules(new_product())]
        assert {r.path[2] for r in compile_rules(read) if r.id == "amount_positive"} == {"contract"}

    def test_a_broken_rule_is_judged_broken(self) -> None:
        duckdb = pytest.importorskip("duckdb")
        found = {}
        for form in (old_product, new_product):
            con = duckdb.connect()
            con.execute("CREATE TABLE stores AS SELECT 'S1' store_id, 'north' area")
            con.execute(
                "CREATE TABLE sales AS SELECT 'other' sale_id, 'S1' store_id, 'south' area, "
                "-1 amount, 2 tax, 7 total"
            )
            con.execute(
                "CREATE TABLE members AS SELECT 'M1' member_id, DATE '2026-01-01' valid_from, "
                "DATE '9999-12-31' valid_to, 'MARKERlifecycle' status, DATE '2026-01-01' joined"
            )
            found[form] = judge_rules(con, form(), dialect="duckdb")
            con.close()

        assert found[new_product] == found[old_product]
        assert found[new_product]["amount_positive"]["holds"] is False
        assert found[new_product]["total_adds_up"]["holds"] is False

    def test_the_lint_reads_them_and_names_the_place(self) -> None:
        product = new_product()
        _rules(product)["invariants"][0]["check"] = "no_such > 0"

        (found,) = [each for each in lint_contract(product) if each.severity == "error"]

        assert found.pointer == f"{_HERE}/invariants/0/check"
        assert f"extensions.{RULES}.invariants" in found.label
        assert "contract.invariants" not in found.display

    def test_what_cannot_be_read_is_refused_and_not_passed_over(self) -> None:
        product = new_product()
        _rules(product)["minChildren"] = {"shop": 1}

        for read in (compile_rules, lint_contract):
            with pytest.raises(api.ExtensionNotRead):
                read(product)


class TestAMarkThatSomebodyWrote:
    """The form for the engines holds a mark that says how to take a part out again. One in a
    file is no mark, so it hides nothing."""

    MARK = json.loads(json.dumps({"at": "exposes/*", "made": [], "put": {}, "by": ext._BY_FORGE}))

    def _product(self, check: str = "amount > 0") -> Dict[str, Any]:
        product = new_product()
        _rules(product)[ext.READ_MARK] = copy.deepcopy(self.MARK)
        _rules(product)["invariants"][0]["check"] = check
        return product

    def test_validate_refuses_the_file_and_its_bundle(self, work: Path) -> None:
        write_product(work, self._product())
        bundle = ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]
        assert main(bundle) != 0 and not Path("b.tgz").exists()
        # One that a version before this check wrote.
        with patch("fluid_build._contract_loader.contract_for_engines", lambda c, **_: c):
            assert main(bundle) == 0

        for source in ("contract.fluid.yaml", "b.tgz"):
            assert main(["validate", source, "--offline", "--report", "r.json"]) == 1
            issues = json.loads(Path("r.json").read_text(encoding="utf-8"))["issues"]
            assert f"{_HERE}/{ext.READ_MARK}" in {issue["pointer"] for issue in issues}

    def test_diff_does_not_compare_it(self, work: Path) -> None:
        write_product(work, self._product())
        Path("old.yaml").write_text(Path("contract.fluid.yaml").read_text("utf-8"), "utf-8")
        write_product(work, self._product("amount > 5"))

        argv = ["diff", "contract.fluid.yaml", "--baseline", "old.yaml", "--fail-on-breaking"]
        assert main(argv) == 2

    def test_a_digest_holds_what_stands_beside_it(self) -> None:
        def digest(check: str) -> str:
            product = self._product()
            product["exposes"][1]["contract"]["invariants"] = [{"id": "a", "check": check}]
            return compute_contract_digest(product)

        assert digest("amount > 1") != digest("amount > 2")

    def test_an_older_contract_keeps_what_looks_like_one(self) -> None:
        held = {"identifierFormat": 1, ext.READ_MARK: {**self.MARK, "at": "column"}}
        build = {"vars": {"extensions": {RULES: held}, "identifierFormat": "mine"}}
        contract = {"fluidVersion": "0.7.7", "builds": [{"id": "b", "properties": build}]}

        assert ext.as_written(contract) is contract


class TestANameThatForgeDoesNotRead:
    NAME = "io.github.agenticstiger.forge.data-rule"

    def _product(self) -> Dict[str, Any]:
        product = new_product()
        held = product["exposes"][1]["extensions"]
        held[self.NAME] = held.pop(RULES)
        return product

    def test_validate_warns_at_its_place(self, work: Path) -> None:
        write_product(work, self._product())

        assert main(["validate", "contract.fluid.yaml", "--offline", "--report", "r.json"]) == 0

        issues = json.loads(Path("r.json").read_text(encoding="utf-8"))["issues"]
        (found,) = [i for i in issues if i["pointer"] == f"/exposes/1/extensions/{self.NAME}"]
        assert found["severity"] == "warning" and found["code"] == "ERR_CONTRACT_EXTENSION_UNREAD"
        assert f"Did you mean {RULES}?" in found["message"]

    def test_a_command_that_acts_says_it(
        self, work: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("fluid_build.loader._NOTED_OVERLAY_MERGE_WARNINGS", set())
        path = write_product(work, self._product())

        with caplog.at_level(logging.WARNING):
            load_contract_with_overlay(str(path), None, LOG)
            load_contract_with_overlay(str(path), None, LOG)

        said = [r.getMessage() for r in caplog.records if "no extension of this name" in r.message]
        assert len(said) == 1 and said[0].startswith(f"/exposes/1/extensions/{self.NAME}: ")

    def test_a_login_in_a_name_is_masked(self, work: Path) -> None:
        secret = "Zq7wvNk3pLm9"  # pragma: allowlist secret
        product = new_product()
        _rules(product)[f"postgresql://shop:{secret}@db.example.org/sales"] = 1
        path = write_product(work, product)

        with pytest.raises(Exception) as caught:
            load_contract_with_overlay(str(path), None, LOG)

        assert "has no such member here" in str(caught.value)
        assert secret not in str(caught.value) + json.dumps(caught.value.context)  # type: ignore[attr-defined]


def test_the_check_before_serving_reads_the_extension() -> None:
    product = new_product()
    assert FluidSchemaManager().validate_contract(product, offline_only=True, served_only=True)
    _rules(product)["invariants"] = "x"

    result = FluidSchemaManager().validate_contract(product, offline_only=True, served_only=True)

    assert not result.is_valid and any(f"{_HERE}/invariants" in said for said in result.errors)


class TestAMessageNamesThePlaceInTheFile:
    """One condition stands before the rule of the core, so the engines count one more."""

    def _product(self) -> Dict[str, Any]:
        product = new_product()
        _rules(product)["conditionPositions"] = [0]
        return product

    def _rule_of_the_core(self, product: Dict[str, Any], **members: Any) -> None:
        product["exposes"][1]["contract"]["dq"]["rules"][0].update(members)

    def test_what_dbt_glue_cannot_send(self) -> None:
        from fluid_build.engines.dbt._glue_text import glue_text_fields

        product = self._product()
        self._rule_of_the_core(product, type="valid_values", values=["it's"])
        _rules(product)["conditions"][0]["selector"] = "it's"

        found = glue_text_fields({}, ext.for_engines(product))

        assert found == [
            f"exposes[1].extensions.{RULES}.conditions[0].selector",
            "exposes[1].contract.dq.rules[0] valid values",
        ]

    def test_a_rule_that_databricks_monitors(self) -> None:
        from fluid_build.iac.providers.databricks_quality import monitoring_request

        product = self._product()
        self._rule_of_the_core(product, type="completeness")

        asked = monitoring_request(ext.for_engines(product)["exposes"][1])

        assert asked == ("contract.dq.rules[0] (completeness)",)

    def test_a_rule_of_a_managed_stream(self) -> None:
        from fluid_build.streaming.rules import declared_by

        expose = ext.for_engines(self._product())["exposes"][1]

        places = [rule.path for rule in declared_by(expose, 1, None, "load").rules]

        assert places[:2] == [
            f"exposes[1].extensions.{RULES}.conditions[0]",
            "exposes[1].contract.dq.rules[0]",
        ]

    def test_the_report_of_fluid_test(self, work: Path) -> None:
        pytest.importorskip("duckdb")
        found: List[List[str]] = []
        for product in (self._product(), old_product()):
            write_product(work, product, "bad")
            argv = ["test", "contract.fluid.yaml", "--output", "json", "--output-file", "r.json"]
            assert main(argv) == 1
            issues = json.loads(Path("r.json").read_text(encoding="utf-8"))["issues"]
            found.append([issue["path"] for issue in issues if issue["category"] == "quality"])

        new, old = found
        assert f"extensions.{RULES}.invariants.amount_positive" in new
        assert f"extensions.{RULES}.conditions.total_adds_up" in new
        assert f"contract.schema[0].extensions.{RULES}.identifierFormat" in new
        assert [place for place in new if "contract.invariants" in place] == []
        assert "contract.invariants.amount_positive" in old
        assert "contract.dq.rules.total_adds_up" in old


def test_the_bundle_of_a_product_holds_no_mark(work: Path) -> None:
    write_product(work, new_product())
    assert main(["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]) == 0

    with tarfile.open("b.tgz") as bundle:
        texts = [bundle.extractfile(m).read() for m in bundle.getmembers() if m.isfile()]  # type: ignore[union-attr]

    assert PREVIEW.encode() in b"".join(texts)
    assert ext.READ_MARK.encode() not in b"".join(texts)
