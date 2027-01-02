# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The data-rules extension of a FLUID 0.8.0 contract in every command: its rules run as the same
rules of a 0.7.7 contract do, each finding stands where the author wrote it, and what carries the
contract as written carries the extension."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build import api
from fluid_build._contract_loader import (
    CLIError,
    contract_for_engines,
    load_contract_with_overlay,
)
from fluid_build._error_catalog import is_catalogued
from fluid_build._extension_content import (
    expose_without_extensions,
    leave_out_of_actions,
    without_extensions,
)
from fluid_build._schema_versions import why_not_act
from fluid_build.cli import main
from fluid_build.forge.core.plan_digest import compute_contract_digest
from fluid_build.schema_manager import FluidSchemaManager, schema_validator
from tests.data_rules_product import (
    MARKS,
    PREVIEW,
    RULES,
    new_product,
    old_product,
    write_product,
)

pytestmark = pytest.mark.unit

LOG = logging.getLogger(__name__)
ROOT = Path(ext.__file__).parent
SCHEMA = ROOT / "schemas" / f"fluid-extension-{RULES}.json"
CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "extensions" / "data-rules-cases.json").read_text(
        encoding="utf-8"
    )
)["cases"]
_HERE = f"/exposes/1/extensions/{RULES}"
#: The cases whose rules name an entry that their contract does not have.
_NAMES_NOTHING = ("the life cycle of an entity", "children of a relationship")


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path / "work")
    for name in ("FLUID_PROVIDER", "DMM_API_URL"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "work"


def _sales_rules(product: Dict[str, Any]) -> Dict[str, Any]:
    return product["exposes"][1]["extensions"][RULES]


def _report(work: Path, product: Dict[str, Any], *flags: str) -> Tuple[int, Dict[str, Any]]:
    write_product(work, product)
    argv = ["validate", "contract.fluid.yaml", "--offline", "--report", "report.json", *flags]
    code = main(argv)
    return code, json.loads(Path("report.json").read_text(encoding="utf-8"))


def _issues(report: Dict[str, Any], severity: str = "error") -> List[Dict[str, Any]]:
    return [i for i in report.get("issues", []) if i["severity"] == severity]


# ── what may act, and what the loader gives ───────────────────────────────────


class TestWhatAnExtensionLetsAct:
    def test_a_required_extension_that_forge_reads_does_not_stop_a_command(self) -> None:
        assert why_not_act({**new_product(), "requiredExtensions": [RULES]}) is None

    def test_only_the_names_forge_does_not_read_are_refused(self) -> None:
        contract = {**new_product(), "requiredExtensions": [RULES, "com.example.costs"]}

        found = why_not_act(contract)

        assert found is not None and found[0] == "contract_required_extension_unknown"
        assert (
            "requiredExtensions 'com.example.costs', which this data-product-forge does not "
            f"know. It knows the extensions {', '.join(sorted(ext.names()))} and FLUID 0.7.1, "
        ) in found[1]
        assert f"'{RULES}'" not in found[1]

    def test_before_0_8_the_words_stay(self) -> None:
        found = why_not_act({**old_product(), "requiredExtensions": [RULES]})

        assert (
            found is not None
            and (
                f"requiredExtensions '{RULES}', and this data-product-forge does not know any "
                "required extension. It knows FLUID 0.7.1, "
            )
            in found[1]
        )

    def test_the_form_for_the_engines_may_act_too(self) -> None:
        assert why_not_act(ext.for_engines(new_product())) is None


class TestTheLoader:
    def test_a_command_that_acts_gets_the_form_for_the_engines(self, work: Path) -> None:
        path = str(write_product(work, new_product()))

        read = load_contract_with_overlay(path, None, LOG)
        written = load_contract_with_overlay(path, None, LOG, acts=False)

        assert read == ext.for_engines(new_product()) and read != new_product()
        assert written == new_product()

    @pytest.mark.parametrize(
        "content, at",
        [
            ({"invariant": []}, f"{_HERE}/invariant"),
            ({"minChildren": {"shop": 1}}, f"{_HERE}/minChildren/shop"),
            ({ext.READ_MARK: True, "invariants": []}, f"{_HERE}/{ext.READ_MARK}"),
            (
                {ext.READ_MARK: {"at": "exposes/*", "made": [], "put": {}, "by": ext._BY_FORGE}},
                f"{_HERE}/{ext.READ_MARK}",
            ),
        ],
        ids=["member", "name", "mark", "mark that looks read"],
    )
    def test_what_cannot_be_read_is_a_typed_refusal(
        self, work: Path, content: Dict[str, Any], at: str
    ) -> None:
        product = new_product()
        product["exposes"][1]["extensions"][RULES] = content
        path = str(write_product(work, product))

        with pytest.raises(CLIError) as caught:
            load_contract_with_overlay(path, None, LOG)

        assert caught.value.event == "contract_extension_not_read"
        assert caught.value.context["pointer"] == at
        assert str(caught.value).startswith(f"{at}: ")
        assert load_contract_with_overlay(path, None, LOG, acts=False) == product

    def test_a_stored_contract_is_checked_and_read_the_same_way(self) -> None:
        assert contract_for_engines(new_product()) == ext.for_engines(new_product())
        with pytest.raises(CLIError) as caught:
            contract_for_engines({**new_product(), "requiredExtensions": ["com.example.costs"]})
        assert caught.value.event == "contract_required_extension_unknown"

    def test_the_refusal_is_in_the_catalog(self) -> None:
        assert is_catalogued("contract_extension_not_read")


# ── what carries a contract, and what tells others about it ───────────────────


class TestAnEnvironment:
    """One changes where an output is, not the rules about its data, with ``--env`` and without."""

    @pytest.mark.parametrize(
        ("change", "place"),
        [
            ({"exposes": [{"exposeId": "sales", "extensions": {RULES: {}}}]}, "/exposes/0"),
            (
                {
                    "exposes": [
                        {
                            "exposeId": "sales",
                            "extensions": {RULES: {"conditions": []}, "com.example.costs": {}},
                        }
                    ]
                },
                "/exposes/0",
            ),
            ({"extensions": {RULES: {"invariants": []}}}, ""),
        ],
        ids=["an output", "a list of it", "the contract"],
    )
    def test_it_does_not_change_the_extension(
        self, work: Path, change: Dict[str, Any], place: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        product = {**new_product(), "environments": {"prod": change}}
        said = (
            f"/environments/prod{place}/extensions/{RULES}: an environment does not change this "
            "extension here. Change it in the contract, or in the overlay file of the environment."
        )

        code, report = _report(work, product)

        assert code == 1
        assert [issue["message"] for issue in _issues(report)] == [said]
        for command in (["validate"], ["plan", "--out", "plan.json"], ["test"]):
            assert main([command[0], "contract.fluid.yaml", "--env", "prod", *command[1:]]) == 1
        assert not Path("plan.json").exists()
        with pytest.raises(RuntimeError) as caught:
            load_contract_with_overlay("contract.fluid.yaml", "prod", LOG)
        assert str(caught.value).endswith(f"{said} Nothing was applied.")
        with pytest.raises(api.ContractLoadError) as refused:
            api.load_contract_from_dict(product, env="prod")
        assert said in str(refused.value)

    def test_it_may_change_the_extension_of_somebody_else(self, work: Path) -> None:
        theirs = {"com.example.costs": {"centre": "7"}}
        change = {"exposes": [{"exposeId": "sales", "extensions": theirs}]}
        path = write_product(work, {**new_product(), "environments": {"prod": change}})

        read = load_contract_with_overlay(str(path), "prod", LOG)

        assert ext.as_written(read)["exposes"][1]["extensions"] == {
            **new_product()["exposes"][1]["extensions"],
            **theirs,
        }

    def test_the_overlay_file_may_change_a_rule(self, work: Path) -> None:
        path = write_product(work, new_product())
        more = [{"id": "amount_small", "description": "small", "check": "amount < 100"}]
        overlay = {"exposes": [{"exposeId": "sales", "extensions": {RULES: {"invariants": more}}}]}
        (work / "contract.fluid.prod.yaml").write_text(yaml.safe_dump(overlay), "utf-8")

        read = load_contract_with_overlay(str(path), "prod", LOG)

        assert read["exposes"][1]["contract"]["invariants"] == more


class TestTheWrittenFormGoesOut:
    def test_the_digest_of_either_form_is_the_digest_of_the_written_one(self) -> None:
        read = ext.for_engines(new_product())

        assert compute_contract_digest(read) == compute_contract_digest(new_product())
        assert compute_contract_digest(old_product()) != compute_contract_digest(new_product())

    def test_nothing_of_an_extension_leaves_at_its_old_place(self) -> None:
        read = ext.for_engines(new_product())

        kept, left = without_extensions(read)
        shown = expose_without_extensions(read, read["exposes"][1])
        actions = leave_out_of_actions([{"params": {"expose": read["exposes"][1]}}], read, "It")

        assert kept == without_extensions(new_product())[0] and left
        for text in (json.dumps(kept), json.dumps(shown), json.dumps(actions)):
            assert [mark for mark in (*MARKS, ext.READ_MARK) if mark in text] == []

    def test_a_contract_without_the_extension_is_the_same_object(self) -> None:
        plain = {**new_product(), "exposes": old_product()["exposes"][:1]}
        plain["exposes"] = [{"exposeId": "a", "kind": "table"}]
        assert without_extensions(plain)[0] is plain


def _files(folder: Path) -> Iterator[Path]:
    return (path for path in sorted(folder.rglob("*")) if path.is_file())


class TestPlanAndApply:
    @pytest.mark.parametrize("source", ["contract.fluid.yaml", "bundle.tgz"])
    def test_plan_holds_the_contract_as_written_and_apply_takes_it(
        self, work: Path, source: str
    ) -> None:
        write_product(work, new_product())
        if source == "bundle.tgz":
            argv = ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", source]
            assert main(argv) == 0

        assert main(["plan", source, "--out", "plan.json", "--html", "plan.html"]) == 0
        plan = json.loads(Path("plan.json").read_text(encoding="utf-8"))
        assert plan["contract"] == new_product()

        argv = ["apply", "plan.json", "--yes"]
        if source == "bundle.tgz":
            argv += ["--bundle", source]
        assert main(argv) == 0

        for path in _files(work):
            assert ext.READ_MARK.encode() not in path.read_bytes(), path
        page = Path("plan.html").read_text(encoding="utf-8")
        assert [mark for mark in MARKS if mark in page] == []

    def test_plan_refuses_what_cannot_be_read(self, work: Path) -> None:
        product = new_product()
        _sales_rules(product)["minChildren"] = {"shop": 1}
        write_product(work, product)

        assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) != 0
        assert not Path("plan.json").exists()

    def test_the_gate_gives_a_schema_error_inside_the_extension(
        self, work: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        product = new_product()
        _sales_rules(product)["invariants"][0]["severity"] = "loud"
        write_product(work, product)

        assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) != 0
        out = capsys.readouterr()
        assert f"{_HERE}/invariants/0/severity" in out.out + out.err
        assert not Path("plan.json").exists()


# ── the extension's schema ─────────────────────────────────────────────────────


def _errors(contract: Dict[str, Any]) -> List[Any]:
    return list(schema_validator(json.loads(SCHEMA.read_text("utf-8"))).iter_errors(contract))


class TestTheSchema:
    def test_it_says_nothing_of_a_prototype(self) -> None:
        text = SCHEMA.read_text(encoding="utf-8")
        for words in ("prototype", "preview", "NEW in"):
            assert words not in text
        assert json.loads(text)["$schema"].endswith("2020-12/schema")

    @pytest.mark.parametrize("case", CASES, ids=[c["description"] for c in CASES])
    def test_each_case_comes_out_as_it_says(self, case: Dict[str, Any]) -> None:
        errors = _errors(case["contract"])

        assert (errors == []) is case["valid"], [e.message for e in errors]
        for wanted in case.get("errors", []):
            found = [
                e
                for e in errors
                if "".join(f"/{step}" for step in e.absolute_path) == wanted["pointer"]
                and e.validator == wanted["keyword"]
            ]
            assert found, [(list(e.absolute_path), e.validator) for e in errors]
            if "detail" in wanted:
                assert wanted["detail"] in found[0].message

    @pytest.mark.parametrize("case", CASES, ids=[c["description"] for c in CASES])
    def test_validate_contract_says_the_same(self, case: Dict[str, Any]) -> None:
        result = FluidSchemaManager().validate_contract(
            copy.deepcopy(case["contract"]), offline_only=True
        )

        if case["description"] in _NAMES_NOTHING:
            # Right by the schema, but the contract has no such entity or relationship: Forge
            # refuses a rule that has no place, and does not pass it over.
            (error,) = result.errors
            assert "no entry has this name" in error
            return
        assert result.is_valid is case["valid"], result.errors
        for wanted in case.get("errors", []):
            assert any(wanted["pointer"] in error for error in result.errors), result.errors

    def test_the_move_of_the_product_passes(self) -> None:
        assert _errors(new_product()) == []


# ── fluid validate ─────────────────────────────────────────────────────────────


class TestValidate:
    def test_the_product_is_valid(self, work: Path) -> None:
        code, report = _report(work, new_product())

        assert code == 0, report

    @pytest.mark.parametrize(
        "change, at",
        [
            (
                lambda rules: rules["invariants"][0].update(check="no_such > 0"),
                f"{_HERE}/invariants/0/check",
            ),
            (
                lambda rules: rules["conditions"][0].update(check="no_such > 0"),
                f"{_HERE}/conditions/0/check",
            ),
        ],
        ids=["invariant", "condition"],
    )
    def test_the_lint_finds_each_rule_where_it_is_written(
        self, work: Path, change: Any, at: str
    ) -> None:
        product = new_product()
        change(_sales_rules(product))

        code, report = _report(work, product)

        assert code == 1
        (issue,) = _issues(report)
        assert issue["pointer"] == at
        assert f"extensions.{RULES}." in issue["message"]
        assert ".contract.invariants" not in issue["message"]
        assert ".contract.dq.rules" not in issue["message"]

    def test_the_lint_of_a_column_and_of_a_life_cycle(self, work: Path) -> None:
        product = new_product()
        column = product["exposes"][1]["contract"]["schema"][0]
        column["extensions"][RULES]["identifierFormat"][0]["mask"] = "["
        life = product["exposes"][2]["extensions"][RULES]["lifecycle"]["member"]
        life["activation"] = "no_such"

        code, report = _report(work, product)

        assert code == 1
        pointers = [issue["pointer"] for issue in _issues(report)]
        assert any(
            p.startswith(f"/exposes/1/contract/schema/0/extensions/{RULES}/identifierFormat")
            for p in pointers
        ), pointers
        assert f"/exposes/2/extensions/{RULES}/lifecycle/member/activation" in pointers

    def test_an_extension_that_cannot_be_read_is_an_error_at_its_place(self, work: Path) -> None:
        product = new_product()
        _sales_rules(product)["minChildren"] = {"shop": 1}

        code, report = _report(work, product)

        assert code == 1
        (issue,) = _issues(report)
        assert issue["pointer"] == f"{_HERE}/minChildren/shop"
        assert issue["code"] == "ERR_CONTRACT_EXTENSION_NOT_READ"

    def test_spec_only_stays_with_the_core(self, work: Path) -> None:
        product = new_product()
        _sales_rules(product)["invariant"] = []

        code, _report_ = _report(work, product, "--spec-only")

        assert code == 0

    def test_a_bundle_is_checked_the_same_way(
        self, work: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        product = new_product()
        _sales_rules(product)["invariants"][0]["check"] = "no_such > 0"
        write_product(work, product)
        argv = ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]
        assert main(argv) == 0

        assert main(["validate", "b.tgz", "--offline", "--report", "report.json"]) != 0
        out = capsys.readouterr()
        said = out.out + out.err + Path("report.json").read_text(encoding="utf-8")
        assert f"extensions.{RULES}.invariants" in said

    def test_a_required_extension_that_forge_reads_passes(self, work: Path) -> None:
        code, report = _report(work, {**new_product(), "requiredExtensions": [RULES]})

        assert code == 0, report


# ── 0.8 has data rules with the extension ──────────────────────────────────────


class TestWhatSaidThatThereAreNone:
    def test_the_table_of_rules_does_not_say_there_are_none(self) -> None:
        from fluid_build.data_rules._coverage import render_table

        assert "declares no rules" not in render_table([], PREVIEW, new_product())
        assert "declares no rules" in render_table([], PREVIEW, {"fluidVersion": PREVIEW})

    def test_a_requirement_for_a_rule_is_met(
        self, work: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        write_product(work, new_product())

        argv = ["generate", "dbt-tests", "contract.fluid.yaml", "--out", "schema.yml"]
        argv += ["--macros-dir", "macros"]
        assert main([*argv, "--require-rule", "total_adds_up"]) == 0

    def test_the_old_place_says_where_the_part_stands_now(self) -> None:
        product = {**old_product(), "fluidVersion": PREVIEW}

        found = why_not_act(product)

        assert found is not None and found[0] == "contract_tool_part_not_read"
        assert (
            f"/exposes/1/contract/invariants: in fluidVersion {PREVIEW} this part (invariants) "
            f"stands in the extension {RULES}, at {_HERE}/invariants."
        ) in found[1]

    @pytest.mark.parametrize(
        "old, new",
        [
            (
                "/exposes/0/contract/schema/1/sharedAttribute",
                f"/exposes/0/contract/schema/1/extensions/{RULES}/sharedAttribute",
            ),
            ("/exposes/1/contract/dq/rules/0/check", f"{_HERE}/conditions/0/check"),
            (
                "/exposes/2/semantics/entities/0/lifecycle",
                f"/exposes/2/extensions/{RULES}/lifecycle/member",
            ),
            ("/exposes/1/semantics/relationships/0/minChildren", f"{_HERE}/minChildren/store"),
        ],
        ids=["column", "condition", "lifecycle", "minChildren"],
    )
    def test_each_part_of_the_table_says_its_new_place(self, old: str, new: str) -> None:
        from fluid_build._tool_parts import message, tool_parts

        product = {**old_product(), "fluidVersion": PREVIEW}
        (said,) = [
            message(product, path, name)
            for path, name in tool_parts(product)
            if ext.pointer(path) == old
        ]
        assert said.endswith(f"at {new}.")

    def test_a_part_that_no_extension_can_take_is_told_so(self) -> None:
        """A condition in a rule that says it is another kind of rule."""
        from fluid_build._tool_parts import message

        rule = {"id": "a", "type": "completeness", "check": "amount > 0"}
        output = {"contract": {"dq": {"rules": [rule]}}}
        product = {"fluidVersion": PREVIEW, "exposes": [output]}
        path = ("exposes", 0, "contract", "dq", "rules", 0, "check")

        said = message(product, path, "the condition of a quality rule")

        assert "no extension of Forge can take it as it stands" in said and RULES not in said


# ── what a catalog and the Command Center are sent ────────────────────────────


@pytest.mark.parametrize("command_center", [True, False], ids=["command center", "catalog"])
def test_publish_sends_the_written_form_or_none_of_the_extension(
    work: Path, command_center: bool
) -> None:
    import asyncio
    from unittest.mock import MagicMock, patch

    from fluid_build.cli import publish
    from fluid_build.providers.catalogs.fluid_cc import FluidCommandCenterProvider

    path = write_product(work, new_product())
    provider = MagicMock(spec=FluidCommandCenterProvider) if command_center else MagicMock()
    asset = provider.map_contract_to_asset.return_value
    provider.validate_asset.return_value = (True, None)
    config = MagicMock()
    config.get_catalog_config.return_value = {"enabled": True}

    with patch.object(publish, "get_catalog_provider", return_value=provider):
        asyncio.run(
            publish.publish_contract(
                contract_path=path, catalog_name="my-catalog", config=config, dry_run=True
            )
        )

    (sent,) = provider.map_contract_to_asset.call_args.args
    assert yaml.safe_load(asset.contract_yaml) == sent
    if command_center:
        assert sent == new_product()
    else:
        assert [mark for mark in (*MARKS, ext.READ_MARK) if mark in json.dumps(sent)] == []


def test_the_hash_the_command_center_joins_on_is_that_of_the_written_form() -> None:
    from fluid_build.cli._apply_cc_report import _contract_facts

    read = ext.for_engines(new_product())

    facts = _contract_facts(read)

    assert facts["contract_hash"] == _contract_facts(new_product())["contract_hash"]


def test_a_local_provider_handed_a_plan_reads_the_written_contract_for_the_engines() -> None:
    from fluid_build.providers.local.local import LocalProvider

    plan = {"contract": new_product(), "actions": []}

    assert LocalProvider._masking_contract(plan, {}) == ext.for_engines(new_product())


def test_the_generators_that_read_the_file_themselves_refuse_it_too(work: Path) -> None:
    from fluid_build.cli.generate_ci import _refuse_unresolved_refs
    from fluid_build.forge.core.artifact_fanout import _load_contract

    product = new_product()
    _sales_rules(product)["minChildren"] = {"shop": 1}
    path = write_product(work, product)

    for read in (_load_contract, lambda at: _refuse_unresolved_refs(str(at))):
        with pytest.raises(CLIError, match="minChildren/shop"):
            read(path)
