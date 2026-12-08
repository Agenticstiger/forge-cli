# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An Iceberg table is never written by the local provider: validate, plan and apply refuse it.

An expose bound to ``platform: local`` with ``format: iceberg`` used to pass
``fluid validate`` and ``fluid plan``; ``fluid apply`` then wrote a plain file at
``location.path``, reported success and created no table in the catalog. The local
provider writes files only, so a binding that names a table is refused wherever the
provider would write it, naming the binding and the two ways out. What another engine
writes stays valid: a Spark build on ``runtime: local`` writes its Iceberg table
through a REST catalog on platform local, and a streaming sink's runner lands its own.
"""

from __future__ import annotations

import copy
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.build_runners._embedded_sql_io import (
    EmbeddedSqlLandingError,
    _refuse_unlandable,
    further_outputs,
    refuse_unlandable_first_expose,
    refuse_unlandable_stage_exposes,
)
from fluid_build.cli._common import CLIError
from fluid_build.cli.plan import _refuse_local_iceberg
from fluid_build.iac.iceberg_validation import validate_iceberg_bindings
from fluid_build.providers.local.local import LocalProvider
from fluid_build.providers.local.planner import (
    LocalPlanError,
    local_iceberg_exposes,
    plan_actions,
)

pytestmark = pytest.mark.unit

SQL_BUILD: Dict[str, Any] = {
    "id": "load_loans",
    "pattern": "embedded-logic",
    "engine": "sql",
    "properties": {"sql": "SELECT 1 AS loan_id, 'a' AS member"},
}
SPARK_BUILD: Dict[str, Any] = {
    "id": "stream_loans",
    "engine": "spark",
    "properties": {"sql": "SELECT 1", "parameters": {"spark": {"runtime": "local"}}},
}
SINK_BUILD: Dict[str, Any] = {
    "id": "sink_loans",
    "pattern": "acquisition",
    "engine": "kafka-connect",
    "properties": {},
}
FLINK_BUILD: Dict[str, Any] = {
    "id": "flink_loans",
    "engine": "flink",
    "properties": {"sql": "SELECT 1"},
}


def _binding(fmt: Any = "iceberg", platform: Any = "local") -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "format": fmt,
        "location": {
            "path": "runtime/store/loans.parquet",
            "catalog": "rest",
            "database": "iceberg",
            "schema": "library",
            "table": "loans",
        },
    }
    if platform is not None:
        binding["platform"] = platform
    return binding


def _contract(builds: List[Dict[str, Any]], binding: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.library_loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "builds": copy.deepcopy(builds),
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": copy.deepcopy(binding),
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "integer"},
                        {"name": "member", "type": "string"},
                    ]
                },
            }
        ],
    }


# ── validate ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "fmt", ["iceberg", "ICEBERG", " Iceberg ", "iceberg-table", "Iceberg_Table"]
)
def test_validate_refuses_every_spelling_of_an_iceberg_format(fmt: str) -> None:
    errors, _warnings = validate_iceberg_bindings(_contract([SQL_BUILD], _binding(fmt)))
    assert len(errors) == 1
    assert errors[0].startswith("exposes[0].binding.format: the local provider cannot write")


def test_validate_names_the_expose_the_binding_and_both_ways_out() -> None:
    errors, _ = validate_iceberg_bindings(_contract([SQL_BUILD], _binding()))
    message = errors[0]
    assert "(expose 'loans')" in message
    assert "platform local, format iceberg, catalog rest, table library.loans" in message
    assert "binding.format: parquet" in message
    assert "Spark build" in message and "runtime is local" in message


def test_an_unset_platform_is_local() -> None:
    errors, _ = validate_iceberg_bindings(_contract([SQL_BUILD], _binding(platform=None)))
    assert len(errors) == 1
    assert "platform unset" in errors[0]


@pytest.mark.parametrize(
    "builds",
    [[SPARK_BUILD], [SINK_BUILD], [FLINK_BUILD], []],
    ids=["spark-runtime-local", "streaming-sink", "flink-outside-forge", "no-build"],
)
def test_what_another_engine_writes_stays_valid(builds: List[Dict[str, Any]]) -> None:
    contract = _contract(builds, _binding())
    assert validate_iceberg_bindings(contract)[0] == []
    assert local_iceberg_exposes(contract) == []


def test_a_spark_build_beside_a_sql_build_keeps_each_expose_with_its_writer() -> None:
    contract = _contract([SQL_BUILD, {**SPARK_BUILD, "outputs": ["stream_rows"]}], _binding())
    contract["builds"][0]["outputs"] = ["loans"]
    contract["exposes"].append(
        {"exposeId": "stream_rows", "kind": "table", "binding": _binding()},
    )
    listed = local_iceberg_exposes(contract)
    assert [(position, e["exposeId"]) for position, e in listed] == [(0, "loans")]


def test_other_formats_and_other_platforms_are_not_refused() -> None:
    assert validate_iceberg_bindings(_contract([SQL_BUILD], _binding("parquet")))[0] == []
    assert validate_iceberg_bindings(_contract([SQL_BUILD], _binding("csv")))[0] == []
    # a cloud binding is the cloud emitters' to validate, never this check's
    assert local_iceberg_exposes(_contract([SQL_BUILD], _binding("iceberg", "aws"))) == []


@pytest.mark.parametrize(
    "field, value",
    [
        ("pattern", 42),
        ("pattern", ["acquisition"]),
        ("engine", 42),
        ("engine", {"name": "sql"}),
        ("properties", 42),
        ("properties", ["sql"]),
        ("transformation", 7),
        ("transformation", {"properties": 7}),
        ("sql", 3.5),
        ("outputs", 42),
    ],
)
def test_a_build_the_schema_rejects_is_not_a_crash_here(field: str, value: Any) -> None:
    """The gate runs on a contract that may be invalid; the schema reports the bad value."""
    contract = _contract([{**SQL_BUILD, field: value}], _binding())

    errors, warnings = validate_iceberg_bindings(contract)

    assert warnings == []
    assert len(errors) <= 1
    assert all(e.startswith("exposes[0].binding.format: ") for e in errors)


def test_the_gate_opens_no_file_the_contract_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model path is contract text: validate decides without looking at the file."""
    model = tmp_path / "model.sql"
    model.write_text("SELECT 1", encoding="utf-8")
    touched: List[Path] = []
    for name in ("exists", "read_text"):
        real = getattr(Path, name)

        def spy(self: Path, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            touched.append(self)
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, spy)

    def named(path: Path) -> List[str]:
        build = {
            **SQL_BUILD,
            "properties": {},
            "transformation": {"properties": {"model": str(path)}},
        }
        return validate_iceberg_bindings(_contract([build], _binding()))[0]

    # a build that names a model has SQL to run, whether the file is there or not
    assert len(named(model)) == 1
    assert len(named(tmp_path / "gone.sql")) == 1
    assert [p for p in touched if p.name in {"model.sql", "gone.sql"}] == []


# ── plan ────────────────────────────────────────────────────────────────────


def test_the_planner_refuses_with_a_typed_error() -> None:
    with pytest.raises(LocalPlanError) as raised:
        plan_actions(_contract([SQL_BUILD], _binding()))
    exc = raised.value
    assert exc.code == "local_iceberg_unsupported"
    assert "expose 'loans'" in exc.what and "cannot write format iceberg" in exc.what
    assert "binding.format: parquet" in exc.fix
    assert exc.extras == {"exposeIds": ["loans"]}


def test_the_planner_plans_what_it_can_write() -> None:
    actions = plan_actions(_contract([SQL_BUILD], _binding("parquet")))
    assert any(a["op"] == "materialize" for a in actions)
    # a Spark build's Iceberg output is that runner's: nothing is materialized for it here
    assert plan_actions(_contract([SPARK_BUILD], _binding())) == []


def test_the_cli_gate_for_plan_and_apply_refuses() -> None:
    with pytest.raises(CLIError) as raised:
        _refuse_local_iceberg(_contract([SQL_BUILD], _binding()))
    assert raised.value.event == "local_iceberg_unsupported"
    _refuse_local_iceberg(_contract([SPARK_BUILD], _binding()))  # no error


# ── apply: the provider's writer and the embedded-SQL landing ──────────────


def test_the_provider_writer_refuses_before_it_writes(tmp_path: Path) -> None:
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    with pytest.raises(LocalPlanError) as raised:
        provider._derive_actions_from_contract(_contract([SQL_BUILD], _binding()))
    assert raised.value.code == "local_iceberg_unsupported"
    assert not (tmp_path / "runtime").exists()
    # the same contract with a file format is a runnable action
    ok = provider._derive_actions_from_contract(_contract([SQL_BUILD], _binding("parquet")))
    assert ok[0]["op"] == "sql"


def test_the_provider_leaves_a_build_it_does_not_run_alone(tmp_path: Path) -> None:
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    for build in (SPARK_BUILD, FLINK_BUILD):
        actions = provider._derive_actions_from_contract(_contract([build], _binding()))
        assert actions[0]["op"] == "noop"


@pytest.mark.parametrize("platform", ["local", "", None], ids=["local", "empty", "unset"])
def test_the_embedded_sql_landing_refuses_a_local_iceberg_binding(platform: Any) -> None:
    binding = _binding(platform=platform)
    with pytest.raises(EmbeddedSqlLandingError) as raised:
        _refuse_unlandable(binding, "runtime/store/loans.parquet", platform or "", "expose loans")
    assert "cannot write format iceberg" in raised.value.what
    assert "binding.format: parquet" in raised.value.fix
    _refuse_unlandable(_binding("parquet"), "runtime/out/loans.parquet", "local", "expose loans")


def test_every_landing_path_of_an_embedded_build_refuses() -> None:
    contract = _contract([SQL_BUILD], _binding())
    with pytest.raises(EmbeddedSqlLandingError):
        refuse_unlandable_first_expose(contract, contract["builds"][0])

    staged = {
        "id": "stage_loans",
        "pattern": "multi-stage",
        "engine": "sql",
        "properties": {
            "stages": [{"name": "a", "outputs": ["loans"], "properties": {"sql": "SELECT 1"}}]
        },
    }
    with pytest.raises(EmbeddedSqlLandingError):
        refuse_unlandable_stage_exposes(_contract([staged], _binding()), staged)

    two = _contract([{**SQL_BUILD, "outputs": ["loans", "members"]}], _binding("parquet"))
    two["exposes"].append({"exposeId": "members", "kind": "table", "binding": _binding()})
    with pytest.raises(EmbeddedSqlLandingError) as raised:
        further_outputs(two, two["builds"][0])
    assert "expose members" in raised.value.what


# ── the real CLI on the issue's example ────────────────────────────────────

#: Variables a CLI subprocess here must not inherit: API keys and debug switches.
_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION")


def _cli_env() -> Dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and k not in _NOT_INHERITED
    }


def _fluid(cwd: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_cli_env(),
    )


def _write_product(root: Path) -> None:
    base = _contract([SQL_BUILD], _binding("parquet"))
    base["exposes"][0]["binding"]["location"] = {"path": "runtime/out/loans.parquet"}
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(base), encoding="utf-8")
    (root / "overlays").mkdir()
    overlay = {"exposes": [{"binding": _binding("iceberg")}]}
    (root / "overlays" / "store.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")


def test_validate_plan_and_apply_each_stop_on_the_issue_example(tmp_path: Path) -> None:
    _write_product(tmp_path)
    for argv in (
        ["validate", "contract.fluid.yaml", "--env", "store", "--offline"],
        ["plan", "contract.fluid.yaml", "--env", "store", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--env", "store", "--yes"],
    ):
        run = _fluid(tmp_path, *argv)
        output = run.stdout + run.stderr
        assert run.returncode != 0, f"{argv[0]}: {output}"
        assert "cannot write format iceberg" in output, f"{argv[0]}: {output}"
        assert "binding.format: parquet" in output, f"{argv[0]}: {output}"
    assert not (tmp_path / "runtime" / "store").exists()
    assert not (tmp_path / "plan.json").exists()


def test_the_apply_gate_leaves_a_mode_that_writes_nothing_alone() -> None:
    from fluid_build.cli.apply import _gate_contract_for_apply

    log = logging.getLogger(__name__)
    contract = _contract([SQL_BUILD], _binding())
    with pytest.raises(CLIError) as refused:
        _gate_contract_for_apply(contract, log)
    assert refused.value.event == "local_iceberg_unsupported"

    _gate_contract_for_apply(contract, log, local_iceberg=False)


@pytest.mark.parametrize(
    "mode, says",
    [
        ("maintain", "nothing to run"),
        ("reconcile", "nothing to reconcile"),
    ],
)
def test_maintain_and_reconcile_do_not_refuse_a_local_iceberg_table(
    tmp_path: Path, mode: str, says: str
) -> None:
    """Both run no local write: the table is the Spark build's to land, or no build's."""
    contract = _contract([SQL_BUILD], _binding())
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", mode, "--yes")

    output = run.stdout + run.stderr
    assert run.returncode == 0, output
    assert says in output
    assert "cannot write format iceberg" not in output


def test_the_same_product_with_a_file_format_still_validates_and_plans(tmp_path: Path) -> None:
    _write_product(tmp_path)
    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
    ):
        run = _fluid(tmp_path, *argv)
        assert run.returncode == 0, f"{argv[0]}: {run.stdout + run.stderr}"
    logging.getLogger(__name__).debug("control run ok")
