# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Snowflake region check as OpenTofu reads it.

``tofu`` evaluates the emitted condition, with the account's region written in for
``self.region``, as the output of an otherwise empty module (``tofu apply``, then ``tofu output
-json``), so the HCL string escaping and the RE2 pattern are proven by the binary that runs
them; ``tofu validate`` accepts the module with the data source and its postcondition. No call
reads standard input: ``tofu console`` does, and it waits there for ever under a wrapper that
holds the binary's input open, as setup-opentofu's does in CI. Skipped unless ``tofu`` is on
PATH; ``validate`` also needs the provider (from the run's cache or the registry).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac import build_module, runner
from fluid_build.iac.module import write_dependency_lock
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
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


def _tofu(tofu: str, workdir: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [tofu, *args],
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _evaluate(expression: str, workdir: Path, tofu: str) -> Any:
    """What ``tofu`` computes for ``expression``: the value of the one output of a module that
    holds nothing else, read with ``tofu output -json``. Reads no standard input."""
    module = {"output": {"value": {"value": "${" + expression + "}"}}}
    (workdir / "main.tf.json").write_text(json.dumps(module))
    for args in (
        ("init", "-input=false", "-no-color"),
        ("apply", "-auto-approve", "-input=false", "-no-color"),
    ):
        run = _tofu(tofu, workdir, *args)
        assert run.returncode == 0, run.stderr or run.stdout
    output = _tofu(tofu, workdir, "output", "-json", "-no-color")
    assert output.returncode == 0, output.stderr or output.stdout
    return json.loads(output.stdout)["value"]["value"]


@_needs_tofu
@pytest.mark.parametrize(
    "declared, live, same",
    [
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
    ],
)
def test_the_condition_holds_only_for_the_declared_region(
    declared: str, live: str, same: bool, tmp_path: Path
) -> None:
    expression = _condition(declared).replace("self.region", json.dumps(live))
    assert _evaluate(expression, tmp_path, str(_TOFU)) is same


#: A stand-in for setup-opentofu's wrapper: it runs the binary with standard input a pipe it
#: never writes to or closes.
_HOLDING_WRAPPER = """import subprocess, sys
child = subprocess.Popen([{real!r}, *sys.argv[1:]], stdin=subprocess.PIPE)
sys.exit(child.wait())
"""


@_needs_tofu
def test_the_evaluation_ends_under_a_wrapper_that_holds_input_open(tmp_path: Path) -> None:
    wrapper = tmp_path / "bin" / "tofu"
    wrapper.parent.mkdir()
    wrapper.write_text(f"#!{sys.executable}\n" + _HOLDING_WRAPPER.format(real=str(_TOFU)))
    wrapper.chmod(0o755)
    workdir = tmp_path / "module"
    workdir.mkdir()
    expression = _condition("eu-central-2").replace("self.region", json.dumps("AWS_EU_CENTRAL_2"))
    assert _evaluate(expression, workdir, str(wrapper)) is True


@_needs_tofu
def test_the_module_with_the_region_check_passes_tofu_validate(tmp_path: Path) -> None:
    plugin = SnowflakeIacPlugin()
    (tmp_path / "main.tf.json").write_text(build_module(plugin, _contract("eu-central-2")))
    write_dependency_lock(plugin, str(tmp_path))
    init = subprocess.run(
        [str(_TOFU), "init", "-backend=false", "-input=false", "-no-color"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if init.returncode != 0:
        skip_on_registry_outage(init.stderr + init.stdout)
    assert init.returncode == 0, init.stderr or init.stdout
    validate = subprocess.run(
        [str(_TOFU), "validate", "-no-color"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout
