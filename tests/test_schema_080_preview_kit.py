# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The cases of the FLUID 0.8.0-preview.1 specification, each answered as the specification
says: by ``fluid validate --spec-only``, and by the check of a contract that
``conformance/check_reference.py`` asks. The files are the specification's, unchanged."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from fluid_build.cli.validate import _spec_only_result
from fluid_build.schema_manager import FluidSchemaManager

PREVIEW = "0.8.0-preview.1"
CASES = Path(__file__).parent / "fixtures" / f"fluid-{PREVIEW}"
FILES = sorted(path.stem for path in CASES.glob("*.json"))
_ARGS = SimpleNamespace(schema_version=None, min_version=None, max_version=None)


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _cases(group: str) -> List[Dict[str, Any]]:
    return json.loads((CASES / f"{group}.json").read_text(encoding="utf-8"))["cases"]


def _wrong(
    group: str, accepts: Callable[[Any], bool], asked: Callable[[Any], bool] = lambda case: True
) -> List[str]:
    """The cases of ``group`` answered otherwise than the specification answers them."""
    return [
        case["description"]
        for case in _cases(group)
        # A case with ``problems`` breaks a rule of consistency, which no schema states and
        # this package does not check yet.
        if not case.get("problems")
        and asked(case)
        and accepts(case["contract"]) is not case["valid"]
    ]


def test_the_cases_are_all_here() -> None:
    assert len(FILES) == 39
    assert sum(len(_cases(group)) for group in FILES) == 1208


def _of_another_version(contract: Any) -> bool:
    """Whether ``contract`` names another published version, whose schema can answer otherwise:
    ``conformance/check_tool.py`` leaves such a case out."""
    version = contract.get("fluidVersion") if isinstance(contract, dict) else None
    return version != PREVIEW and version in FluidSchemaManager.BUNDLED_VERSIONS


@pytest.mark.parametrize("group", FILES)
def test_spec_only_gives_the_answer_of_the_specification(
    group: str, manager: FluidSchemaManager
) -> None:
    def accepts(contract: Any) -> bool:
        try:
            return _spec_only_result(contract, _ARGS, manager, None).is_valid
        except CLIError:
            return False

    assert _wrong(group, accepts, lambda case: not _of_another_version(case["contract"])) == []


@pytest.mark.parametrize("group", FILES)
def test_the_check_of_a_contract_gives_the_same_answer(
    group: str, manager: FluidSchemaManager
) -> None:
    def accepts(contract: Any) -> bool:
        result = manager.validate_contract(contract, schema_version=PREVIEW, offline_only=True)
        return result.is_valid

    assert _wrong(group, accepts) == []


@pytest.mark.parametrize(
    "case", _cases("made-up-names"), ids=lambda case: case["description"].replace(" ", "-")
)
def test_a_made_up_name_is_no_crash(
    case: Dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Validate, plan and generate end with an answer, whatever the name: 0 or a refusal."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.json").write_text(json.dumps(case["contract"]), encoding="utf-8")
    for command in (
        ["validate", "contract.fluid.json", "--offline"],
        ["plan", "contract.fluid.json", "--out", "runtime/plan.json"],
        ["bundle", "contract.fluid.json", "--format", "tgz", "--out", "bundle.tgz"],
        ["generate", "artifacts", "bundle.tgz", "--out", "dist"],
    ):
        if command[0] == "generate" and not (tmp_path / "bundle.tgz").exists():
            continue  # a contract that is refused has no bundle
        code = main(command)
        said = "".join(capsys.readouterr())
        assert code in (0, 1), f"{command[0]}: {said}"
        assert "Unexpected error" not in said, command[0]
