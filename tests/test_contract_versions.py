# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One place answers every question about a contract's ``fluidVersion``.

A number with a hyphen is a preview: it comes before the finished version and is not equal to
it, and every question about what a contract of that line may declare answers it as it answers
the finished versions around it. Nothing else in the package compares versions by hand.
"""

from __future__ import annotations

import ast
import json
import operator
import re
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest
import yaml

from fluid_build import _schema_versions as versions
from fluid_build.cli import main
from fluid_build.schema_manager import SchemaCache, SchemaVersion, VersionConstraint

pytestmark = pytest.mark.unit

PACKAGE = Path(versions.__file__).parent
PREVIEW = "0.8.0-preview.1"
LATER = ["0.8.0", "0.8.3", PREVIEW]
#: A later one this package bundles no schema of.
UNBUNDLED = "0.7.8"


class TestTheOrder:
    def test_a_preview_comes_before_the_finished_version_and_is_not_equal_to_it(self) -> None:
        ordered = [
            "0.7.6",
            "0.7.7",
            "0.8.0-preview.1",
            "0.8.0-preview.2",
            "0.8.0-preview.10",
            "0.8.0-rc.1",
            "0.8.0",
            "0.8.3",
        ]
        assert sorted(reversed(ordered), key=versions.order_key) == ordered
        parsed = [SchemaVersion.parse(v) for v in ordered]
        assert sorted(reversed(parsed)) == parsed
        asked = (operator.lt, operator.le, operator.ne, operator.gt, operator.ge, operator.eq)
        for before, after in zip(parsed, parsed[1:], strict=False):
            answers = [ask(before, after) for ask in asked]
            assert answers == [True, True, True, False, False, False]

    def test_a_constraint_asks_the_same_order(self) -> None:
        assert not VersionConstraint.parse(">=0.8.0").matches(SchemaVersion.parse(PREVIEW))
        assert VersionConstraint.parse("<0.8.0").matches(SchemaVersion.parse(PREVIEW))
        assert VersionConstraint.parse("=0.7").matches(SchemaVersion.parse("0.7.0"))

    def test_a_number_with_a_hyphen_is_a_preview_and_never_the_default(self) -> None:
        assert versions.is_preview(PREVIEW) and not versions.is_preview("0.8.0")
        assert versions.newest_stable(["0.7.6", PREVIEW], frozenset()) == "0.7.6"

    @pytest.mark.parametrize("value", [None, "", "seven", "0", "0.7.x", "{{ env.V }}"])
    def test_what_is_no_version_answers_no_to_both_sides(self, value) -> None:
        assert not versions.at_least(value, "0.7.6")
        assert not versions.older_than(value, "0.7.6")


@pytest.mark.parametrize("version", LATER)
class TestTheSameAnswerForEveryLaterVersion:
    """0.8.0, a later patch and a preview of it carry what 0.7.7 carries."""

    def test_an_overlay_merges_lists_by_identity(self, version) -> None:
        from fluid_build.loader import _keyed_overlay_merge

        assert _keyed_overlay_merge({"fluidVersion": version}, {})

    def test_the_data_rules_apply(self, version) -> None:
        from fluid_build.data_rules import rules_apply

        assert rules_apply({"fluidVersion": version})

    def test_relationship_keys_leave_the_version_alone(self, version) -> None:
        from fluid_build.forge_datamodel.semantics_builder import version_for_relationship_keys

        relationships = {"relationships": [{"name": "to_shop"}]}
        contract = {"fluidVersion": version, "exposes": [{"semantics": relationships}]}
        assert version_for_relationship_keys(contract) is None

    def test_a_primary_key_alone_turns_no_upsert_on(self, version) -> None:
        from fluid_build.build_runners._sink_changes import implicit_upsert

        assert not implicit_upsert({"fluidVersion": version})

    def test_the_rule_groups_of_validate_run(self, version, tmp_path, monkeypatch, capfd) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("COLUMNS", "1000")
        monkeypatch.chdir(tmp_path)
        _download(version)
        contract = _contract(version)
        contract["metadata"].update(layer="Silver", productType="CDP")
        _write(contract)
        assert main(["validate", "contract.fluid.yaml", "--offline"]) == 1
        assert "productType" in "".join(capfd.readouterr())


def _download(version: str) -> None:
    """Put a schema of ``version`` where ``fluid validate`` leaves one it downloaded."""
    schema = json.loads((PACKAGE / "schemas" / "fluid-schema-0.7.7.json").read_text("utf-8"))
    schema["properties"]["fluidVersion"] = {"type": "string"}
    SchemaCache().cache_schema(SchemaVersion.parse(version), schema)


def _contract(version: str) -> dict:
    example = PACKAGE.parent / "examples" / "01-hello-world" / "contract.fluid.yaml"
    contract = yaml.safe_load(example.read_text(encoding="utf-8"))
    contract["fluidVersion"] = version
    return contract


def _write(contract: dict) -> None:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")


class TestValidateSaysThatNoCommandWillAct:
    """``validate`` reports on a downloaded version as before, with a note and the same exit."""

    @pytest.fixture
    def work(self, tmp_path, monkeypatch) -> Path:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("COLUMNS", "1000")
        monkeypatch.chdir(tmp_path)
        return tmp_path

    def _report(self, capfd, *flags: str) -> Tuple[int, dict]:
        capfd.readouterr()
        code = main(["validate", "contract.fluid.yaml", "--offline", "--format", "json", *flags])
        said = capfd.readouterr().out
        return code, json.loads(said[said.index("{") :])

    @pytest.mark.parametrize("flags", [[], ["--strict"]], ids=["plain", "strict"])
    def test_a_note_and_nothing_else_changes(self, work, capfd, flags) -> None:
        _download(UNBUNDLED)
        _write(_contract(UNBUNDLED))
        code, report = self._report(capfd, *flags)
        assert code == 0, report
        assert "no command" in json.dumps(report.get("notes")), report
        assert "no command" not in json.dumps([report.get("errors"), report.get("warnings")])

    def test_a_bundled_version_gets_none(self, work, capfd) -> None:
        _write(_contract("0.7.5"))
        code, report = self._report(capfd)
        assert code == 0 and "no command" not in json.dumps(report), report


class TestTheChangelogGivesNoVerdict:
    def test_a_side_it_does_not_know_is_refused(self, tmp_path, monkeypatch) -> None:
        from fluid_build.api.changelog import ContractValidationError, compare_contracts

        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        _download(UNBUNDLED)
        with pytest.raises(ContractValidationError) as refused:
            compare_contracts(_contract("0.7.5"), _contract(UNBUNDLED))
        assert "does not know" in str(refused.value.errors["new"])


class TestOlderContractsAreAnsweredAsBefore:
    """A contract of 0.7.1 to 0.7.6, or older, or without a version, is refused by nothing new
    and gets the answers it got."""

    @staticmethod
    def _older() -> List[str]:
        generated = [f"0.7.{patch}" for patch in range(1, 7)]
        generated += [f"0.{minor}.{patch}" for minor in (3, 4, 5, 6) for patch in range(10)]
        return generated

    @pytest.mark.parametrize("value", [None, "", "0.5", "0.6.x"])
    def test_what_is_left_to_the_older_checks(self, value) -> None:
        assert versions.why_not_act({"fluidVersion": value}) is None

    def test_every_generated_version(self) -> None:
        from fluid_build.build_runners._sink_changes import implicit_upsert
        from fluid_build.data_rules import rules_apply
        from fluid_build.loader import _keyed_overlay_merge

        for version in self._older():
            contract = {"fluidVersion": version}
            numbers = tuple(int(part) for part in version.split("."))
            assert versions.why_not_act(contract) is None, version
            assert _keyed_overlay_merge(contract, {}) == (numbers >= (0, 7, 6)), version
            assert implicit_upsert(contract), version
            assert not rules_apply(contract), version

    def test_every_older_contract_of_the_repository(self) -> None:
        repository = PACKAGE.parent
        older = set(self._older()) | {""}
        checked = 0
        for folder in ("examples", "tests/fixtures", "fluid_build/templates"):
            for path in sorted((repository / folder).rglob("*.y*ml")):
                try:
                    documents = [yaml.safe_load(path.read_text(encoding="utf-8"))]
                except yaml.YAMLError:
                    continue
                for contract in documents:
                    if not isinstance(contract, dict) or "exposes" not in contract:
                        continue
                    if str(contract.get("fluidVersion", "")) not in older:
                        continue
                    assert versions.why_not_act(contract) is None, path
                    checked += 1
        assert checked >= 60, checked


# ── Nobody else compares versions ─────────────────────────────────────────

_VERSION_TEXT = re.compile(r"^0\.[0-9]{1,2}(\.[0-9]+)?(-.*)?\.?$")


def _is_version_text(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and bool(_VERSION_TEXT.match(node.value))
    )


def _is_version_numbers(node: ast.AST) -> bool:
    """``(0, 7)``, ``(0, 7, 6)``: a FLUID version written as numbers."""
    if not isinstance(node, ast.Tuple) or len(node.elts) not in (2, 3):
        return False
    values = [e.value for e in node.elts if isinstance(e, ast.Constant) and type(e.value) is int]
    return len(values) == len(node.elts) and values[0] == 0 and 4 <= values[1] <= 20


def _by_hand(tree: ast.AST) -> Iterator[Tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for side in (node.left, *node.comparators):
                members = side.elts if isinstance(side, (ast.Tuple, ast.List, ast.Set)) else [side]
                if any(map(_is_version_text, members)):
                    yield node.lineno, "compares with a version written as text"
        elif _is_version_numbers(node):
            yield node.lineno, "writes a version as numbers"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            name, on = node.func.attr, ast.unparse(node.func.value).lower()
            args = node.args[0].elts if node.args and isinstance(node.args[0], ast.Tuple) else []
            if name == "startswith" and any(map(_is_version_text, [*node.args[:1], *args])):
                yield node.lineno, "tests how a version begins"
            elif name == "split" and "version" in on:
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "."
                ):
                    yield node.lineno, "takes a version apart"


#: Versions of other things than a FLUID contract: file -> what it takes apart.
NOT_A_FLUID_VERSION = {
    "api/impact.py": "the format_version of an OpenTofu plan",
    "build_runners/catalog_registrars/datamesh_manager.py": "a data contract's own version",
    "build_runners/dbt/runner.py": "the installed dbt",
    "cli/_preflight.py": "installed tools",
    "cli/generate_speed_transformation.py": "the installed dbt-core",
    "diagnostics/model.py": "the version of a diagnostics report",
    "forge/extensions/environment_validator.py": "the installed Python",
    "forge/providers/local.py": "the installed Python",
    "providers/__init__.py": "the version of the provider SDK",
}


def test_no_module_compares_versions_by_hand() -> None:
    found: List[str] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        name = path.relative_to(PACKAGE).as_posix()
        if name == "_schema_versions.py" or name in NOT_A_FLUID_VERSION:
            continue
        for line, what in _by_hand(ast.parse(path.read_text(encoding="utf-8"))):
            found.append(f"{name}:{line} {what}")
    assert not found, "ask fluid_build._schema_versions instead:\n" + "\n".join(found)


@pytest.mark.parametrize(
    "source",
    [
        'if version >= "0.7.3": pass',
        'if version in ("0.7.5", "0.7.6"): pass',
        'if str(c.get("fluidVersion")).startswith("0.7."): pass',
        "SINCE = (0, 7, 6)",
        'parts = str(fluid_version).split(".")',
    ],
)
def test_the_scan_finds_a_comparison_by_hand(source) -> None:
    assert list(_by_hand(ast.parse(source)))


class TestADigitThatIsNoNumber:
    @pytest.mark.parametrize("tag", ["²", "rc.¹", "preview.②", "١"])
    def test_a_preview_tag_is_ordered_as_text(self, tag: str) -> None:
        key = versions.order_key(f"0.8.0-{tag}")

        assert key is not None and key < versions.order_key("0.8.0")
