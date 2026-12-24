# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The region check for a region the region tables do not know, as OpenTofu reads it.

Such a region is compared by the SHA-256 digests of the region ids an account in it reports,
so the module's check, and what ``tofu`` prints when it fails, hold none of its text. The digest
condition must hold exactly where the pattern a known region is checked with would: the same
ids, with or without the region group, in any case, and one qualifier after the id unless the
declared region names one. ``tofu`` computes each condition here, with the account's region
written in for ``self.region``, from a module that holds nothing but an output (no ``tofu
console``, standard input closed). Skipped unless ``tofu`` is on PATH.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac import build_module, runner
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.iac.providers.snowflake_region import (
    _digest_condition,
    _pattern_condition,
    account_region_ids,
    is_known_region,
)
from tests._infrastructure.tofu_report import skip_on_registry_outage

pytestmark = [pytest.mark.integration, pytest.mark.provider]

_TOFU = runner.tofu_path()
_needs_tofu = pytest.mark.skipif(_TOFU is None, reason="the `tofu` binary is not on PATH")


def _contract(region: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": "SHELF_DB",
                        "schema": "LENDING",
                        "table": "LOANS",
                        "region": region,
                    },
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
            }
        ],
    }


def _condition(region: str) -> str:
    """The emitted condition as ``tofu`` reads it from the rendered module (``${...}`` off)."""
    document = json.loads(build_module(SnowflakeIacPlugin(), _contract(region)))
    (body,) = document["data"]["snowflake_current_account"].values()
    (check,) = body["lifecycle"]["postcondition"]
    expression = check["condition"]
    assert expression.startswith("${") and expression.endswith("}")
    return expression[2:-1]


def _tofu(workdir: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [str(_TOFU), *args],
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _evaluate(expressions: Dict[str, str], workdir: Path) -> Dict[str, Any]:
    """What ``tofu`` computes for each expression: the outputs of a module that holds nothing
    else, read with ``tofu output -json``. Reads no standard input."""
    module = {"output": {name: {"value": "${" + text + "}"} for name, text in expressions.items()}}
    (workdir / "main.tf.json").write_text(json.dumps(module))
    for args in (
        ("init", "-input=false", "-no-color"),
        ("apply", "-auto-approve", "-input=false", "-no-color"),
    ):
        run = _tofu(workdir, *args)
        assert run.returncode == 0, run.stderr or run.stdout
    output = _tofu(workdir, "output", "-json", "-no-color")
    assert output.returncode == 0, output.stderr or output.stdout
    return {name: value["value"] for name, value in json.loads(output.stdout).items()}


#: ``(declared, the account's CURRENT_REGION(), same region)``. None of the declared regions is
#: in the region tables.
_CASES = [
    ("AZURE_SHELFREGION", "AZURE_SHELFREGION", True),
    ("AZURE_SHELFREGION", "PUBLIC.AZURE_SHELFREGION", True),
    ("AZURE_SHELFREGION", "shelf_group.azure_shelfregion", True),
    ("AZURE_SHELFREGION", "AZURE_SHELFREGION_FHPLUS", True),
    ("AZURE_SHELFREGION", "AZURE_SHELFREGIONS", False),
    ("AZURE_SHELFREGION", "AWS_SHELFREGION", False),
    ("AZURE_SHELFREGION", "AZURE_SHELFREGION_FH_PLUS", False),
    ("shelfregion", "AWS_SHELFREGION", True),
    ("shelfregion", "GCP_SHELFREGION", True),
    ("shelfregion", "AZURE_OTHERREGION", False),
    ("shelf-north-9", "AWS_SHELF_NORTH_9", True),
    ("shelf-north-9", "PUBLIC.AWS_SHELF_NORTH_9_DOD", True),
    ("shelf-north-9", "AWS_SHELF_NORTH_90", False),
    ("AWS_SHELF_NORTH_9_DOD", "AWS_SHELF_NORTH_9_DOD", True),
    ("AWS_SHELF_NORTH_9_DOD", "AWS_SHELF_NORTH_9", False),
    ("AWS_SHELF_NORTH_9_DOD", "AWS_SHELF_NORTH_9_DOD_FHPLUS", False),
    ("shelfregionnine", "AWS_SHELFREGIONNINE", True),
    ("shelfregionnine", "AWS_EU_CENTRAL_1", False),
]


def _pattern_holds(declared: str, live: str) -> bool:
    """What the pattern a known region is checked with says for ``declared``."""
    return re.fullmatch(account_region_ids(declared), live.upper().split(".")[-1]) is not None


@pytest.mark.parametrize("declared, live, same", _CASES)
def test_the_cases_are_regions_the_tables_do_not_know(declared: str, live: str, same: bool) -> None:
    assert not is_known_region(declared)
    assert "sha256(" in _condition(declared)
    # The digest condition is to agree with the pattern: the cases are what the pattern says.
    assert _pattern_holds(declared, live) is same


@_needs_tofu
def test_the_digest_condition_holds_only_for_the_declared_region(tmp_path: Path) -> None:
    expressions = {
        f"case_{index}": _condition(declared).replace("self.region", json.dumps(live))
        for index, (declared, live, _same) in enumerate(_CASES)
    }
    values = _evaluate(expressions, tmp_path)
    found = {(d, live): values[f"case_{i}"] for i, (d, live, _s) in enumerate(_CASES)}
    assert found == {(d, live): same for d, live, same in _CASES}


#: The cases ``test_snowflake_region_tofu.py`` checks the pattern with (regions the tables know):
#: the digest condition is to give each the same verdict.
_PATTERN_CASES = [
    ("eu-central-2", "AWS_EU_CENTRAL_2", True),
    ("eu-central-2", "PUBLIC.AWS_EU_CENTRAL_2", True),
    ("eu-central-2", "SHELF_GROUP.AWS_EU_CENTRAL_2", True),
    ("eu-central-2", "SHELF_GROUP.AWS_EU_CENTRAL_1", False),
    ("AWS_EU_CENTRAL_2", "aws_eu_central_2", True),
    ("eu-central-2", "AWS_EU_CENTRAL_1", False),
    ("us-gov-west-1", "AWS_US_GOV_WEST_1_FHPLUS", True),
    ("AWS_US_GOV_WEST_1_FHPLUS", "AWS_US_GOV_WEST_1", False),
    ("switzerlandnorth", "PUBLIC.AZURE_SWITZERLANDN", True),
    ("eastus", "AZURE_EASTUS2", False),
]


@_needs_tofu
def test_the_digest_and_the_pattern_give_every_case_the_same_verdict(tmp_path: Path) -> None:
    """Parity: each case of the pattern's own tests and of the unknown regions above, through
    both conditions, whichever of the two the module writes for the region; and a region the
    account does not report fails both."""
    cases = _PATTERN_CASES + _CASES
    expressions: Dict[str, str] = {}
    for index, (declared, live, _same) in enumerate(cases):
        for form, build in (("pattern", _pattern_condition), ("digest", _digest_condition)):
            expressions[f"{form}_{index}"] = build(declared).replace(
                "self.region", json.dumps(live)
            )
            expressions[f"{form}_null_{index}"] = build(declared).replace("self.region", "null")
    values = _evaluate(expressions, tmp_path)
    for index, (declared, live, same) in enumerate(cases):
        found = (values[f"pattern_{index}"], values[f"digest_{index}"])
        assert found == (same, same), (declared, live, found)
        nulls = (values[f"pattern_null_{index}"], values[f"digest_null_{index}"])
        assert nulls == (False, False), (declared, nulls)


@_needs_tofu
def test_a_region_the_account_does_not_report_fails_both_checks(tmp_path: Path) -> None:
    """A null region fails the check, as the pattern's ``can`` makes it fail, and does not
    stop the plan with an evaluation error."""
    expressions = {
        "digest": _condition("AZURE_SHELFREGION").replace("self.region", "null"),
        "pattern": _condition("eu-central-2").replace("self.region", "null"),
    }
    assert _evaluate(expressions, tmp_path) == {"digest": False, "pattern": False}


@_needs_tofu
def test_the_module_with_a_digest_check_passes_tofu_validate(tmp_path: Path) -> None:
    from fluid_build.iac.module import write_dependency_lock

    plugin = SnowflakeIacPlugin()
    (tmp_path / "main.tf.json").write_text(build_module(plugin, _contract("AZURE_SHELFREGION")))
    write_dependency_lock(plugin, str(tmp_path))
    init = _tofu(tmp_path, "init", "-backend=false", "-input=false", "-no-color")
    if init.returncode != 0:
        skip_on_registry_outage(init.stderr + init.stdout)
    assert init.returncode == 0, init.stderr or init.stdout
    validate = _tofu(tmp_path, "validate", "-no-color")
    assert validate.returncode == 0, validate.stderr or validate.stdout
