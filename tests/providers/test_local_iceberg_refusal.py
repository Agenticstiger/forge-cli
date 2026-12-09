# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the local engine publishes as an Iceberg table, and what it still refuses.

An expose bound to ``platform: local`` with ``format: iceberg`` is published when its
binding names an Iceberg REST catalogue and everything the writer needs
(``iceberg_publish.publish_problem``). Any other is refused by validate, plan and apply
with the same two sentences, naming the binding, what is missing and the ways out: the
engine writes files only, and a file in place of a table must never report success.
What another engine writes stays valid: a Spark build on ``runtime: local`` writes its
Iceberg table through its catalogue, and a streaming sink's runner lands its own.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import logging
import os
import socket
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
from fluid_build.providers.local import iceberg_publish as publish_mod
from fluid_build.providers.local.local import LocalProvider
from fluid_build.providers.local.planner import (
    LocalPlanError,
    local_iceberg_exposes,
    plan_actions,
    validate_plan,
)
from fluid_build.util.binding_paths import local_iceberg_why_and_fix, local_provider_landing

pytestmark = pytest.mark.unit

ALLOWLIST = "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST"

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
STAGED_BUILD: Dict[str, Any] = {
    "id": "stage_loans",
    "pattern": "multi-stage",
    "engine": "sql",
    "properties": {
        "stages": [
            {
                "name": "a",
                "outputs": ["loans"],
                "properties": {"sql": "SELECT 1 AS loan_id, 'a' AS member"},
            }
        ]
    },
}


@pytest.fixture(autouse=True)
def _extra_installed_and_no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The matrix is about the binding: the extra counts as installed, and no name is
    looked up outside this machine."""
    monkeypatch.setattr(publish_mod.importlib.util, "find_spec", lambda name: object())
    real = socket.getaddrinfo

    def fake(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "localhost":
            return real("127.0.0.1", *args, **kwargs)
        try:
            ipaddress.ip_address(str(host))
        except ValueError:
            raise socket.gaierror("name not known") from None
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.delenv(ALLOWLIST, raising=False)


def _binding(fmt: Any = "iceberg", platform: Any = "local", **location: Any) -> Dict[str, Any]:
    """The binding the writer publishes; a ``None`` in ``location`` removes that key."""
    loc: Dict[str, Any] = {
        "path": "runtime/store/loans.parquet",
        "catalog": "rest",
        "uri": "http://localhost:8181/catalog",
        "warehouse": "demo",
        "database": "iceberg",
        "schema": "library",
        "table": "loans",
    }
    loc.update(location)
    binding: Dict[str, Any] = {
        "format": fmt,
        "location": {k: v for k, v in loc.items() if v is not None},
    }
    if platform is not None:
        binding["platform"] = platform
    return binding


def _refused(**location: Any) -> Dict[str, Any]:
    """A binding the writer cannot publish: it names no catalogue URL."""
    return _binding(**{"uri": None, **location})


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


# ── what is still refused ───────────────────────────────────────────────────

REFUSED = {
    "glue": ({"catalog": "glue"}, "catalog 'glue' is not one"),
    "hive": ({"catalog": "hive"}, "catalog 'hive' is not one"),
    "nessie": ({"catalog": "nessie"}, "catalog 'nessie' is not one"),
    "no-uri": ({"uri": None}, "no location.uri"),
    "no-warehouse": ({"warehouse": None}, "no location.warehouse"),
    "no-database": ({"database": None}, "no location.database"),
    "no-table": ({"table": None}, "no location.table"),
    "partitioned": ({"partitionBy": ["member"]}, "partitioned table"),
    "host-name": ({"uri": "http://catalog.example.test:8181"}, "has not listed"),
    "public-address": ({"uri": "http://8.8.8.8:8181"}, "is public"),
}


def _refused_by_every_gate(contract: Dict[str, Any], says: str) -> None:
    errors, _warnings = validate_iceberg_bindings(contract)
    assert len(errors) == 1, errors
    assert errors[0].startswith("exposes[0].binding.format: the local provider cannot write")
    assert "Here the local Iceberg publish lacks what it needs: " in errors[0] and says in errors[0]
    assert "binding.format: parquet" in errors[0]

    with pytest.raises(LocalPlanError) as planned:
        plan_actions(contract)
    assert planned.value.code == "local_iceberg_unsupported"
    assert says in planned.value.why
    assert " Or set binding.format: parquet" in planned.value.fix
    assert planned.value.extras == {"exposeIds": ["loans"]}

    with pytest.raises(CLIError) as gated:
        _refuse_local_iceberg(contract)
    assert gated.value.event == "local_iceberg_unsupported"
    assert says in gated.value.context["error"]


@pytest.mark.parametrize("location, says", REFUSED.values(), ids=list(REFUSED))
def test_what_the_writer_cannot_publish_is_refused(location: Dict[str, Any], says: str) -> None:
    _refused_by_every_gate(_contract([SQL_BUILD], _binding(**location)), says)


def test_a_column_type_without_an_iceberg_type_is_refused() -> None:
    contract = _contract([SQL_BUILD], _binding())
    contract["exposes"][0]["contract"]["schema"][1]["type"] = "array"
    _refused_by_every_gate(contract, "no safe Iceberg type")


def test_a_missing_extra_is_refused_with_the_install_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(publish_mod.importlib.util, "find_spec", lambda name: None)
    contract = _contract([SQL_BUILD], _binding())
    _refused_by_every_gate(contract, "not installed")
    errors, _ = validate_iceberg_bindings(contract)
    assert 'pip install "data-product-forge[iceberg]"' in errors[0]


@pytest.mark.parametrize(
    "fmt", ["iceberg", "ICEBERG", " Iceberg ", "iceberg-table", "Iceberg_Table"]
)
def test_every_spelling_of_an_iceberg_format_is_judged_alike(fmt: str) -> None:
    errors, _warnings = validate_iceberg_bindings(
        _contract([SQL_BUILD], _refused() | {"format": fmt})
    )
    assert len(errors) == 1
    assert errors[0].startswith("exposes[0].binding.format: the local provider cannot write")
    assert validate_iceberg_bindings(_contract([SQL_BUILD], _binding(fmt)))[0] == []


def test_the_refusal_names_the_binding_and_the_table_the_writer_would_write() -> None:
    errors, _ = validate_iceberg_bindings(_contract([SQL_BUILD], _refused()))
    message = errors[0]
    assert "(expose 'loans')" in message
    # the namespace is location.database; location.schema is no part of the table's name
    assert "platform local, format iceberg, catalog rest, table iceberg.loans" in message
    assert "library.loans" not in message
    assert "Spark build" in message and "runtime is local" in message


@pytest.mark.parametrize("location, says", REFUSED.values(), ids=list(REFUSED))
def test_a_refusal_opens_with_what_the_publish_lacks(location: Dict[str, Any], says: str) -> None:
    errors, _warnings = validate_iceberg_bindings(_contract([SQL_BUILD], _binding(**location)))

    assert "Here the local Iceberg publish lacks what it needs: " in errors[0]
    assert says in errors[0]
    assert "so apply would report success" not in errors[0]
    assert "no table exists" not in errors[0]


def test_the_table_name_follows_the_shared_namespace_rule() -> None:
    why, _fix = local_iceberg_why_and_fix(_binding(database=None))
    assert "table loans)" in why
    why, _fix = local_iceberg_why_and_fix(_binding(database="city.iceberg"))
    assert "table city.iceberg.loans)" in why


def test_an_unset_platform_is_local() -> None:
    errors, _ = validate_iceberg_bindings(_contract([SQL_BUILD], _refused(platform=None)))
    assert len(errors) == 1
    assert "platform unset" in errors[0]
    assert validate_iceberg_bindings(_contract([SQL_BUILD], _binding(platform=None)))[0] == []


# ── what is published ───────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["rest", "lakekeeper", "polaris", "unity"])
def test_a_rest_catalogue_with_every_setting_plans_a_publish(kind: str) -> None:
    contract = _contract([SQL_BUILD], _binding(catalog=kind))
    assert validate_iceberg_bindings(contract) == ([], [])
    _refuse_local_iceberg(contract)  # no error

    actions = plan_actions(contract)

    assert [a["op"] for a in actions] == ["execute_sql", "materialize", "iceberg_publish"]
    materialize, publish = actions[1], actions[2]
    assert materialize["payload"]["path"] == "runtime/store/loans.parquet"
    assert materialize["payload"]["format"] == "parquet"
    assert publish["resource_type"] == "iceberg_table"
    assert publish["resource_id"] == "loans__iceberg"
    assert publish["depends_on"] == ["loans"]
    payload = publish["payload"]
    assert payload["source"] == "runtime/store/loans.parquet"
    assert payload["target"]["namespace"] == "iceberg" and payload["target"]["table"] == "loans"
    assert payload["target"]["kind"] == kind
    assert payload["create_only"] is False
    assert payload["product_id"] == "example.library_loans_v1"
    assert payload["build_id"] == "load_loans"
    assert payload["identity"]["fluid.build"] == "load_loans"
    assert validate_plan(actions) == (True, [])


def test_the_plan_reads_the_same_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    contract = _contract([SQL_BUILD], _binding())
    monkeypatch.setenv("FLUID_RUN_ID", "run-one")
    first = plan_actions(contract)
    monkeypatch.setenv("FLUID_RUN_ID", "run-two")
    second = plan_actions(contract)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert "fluid.run-id" not in first[-1]["payload"]["identity"]


def test_create_only_is_carried_into_the_publish() -> None:
    actions = plan_actions(_contract([SQL_BUILD], _binding()), mode="create-only")
    assert actions[-1]["payload"]["create_only"] is True


@pytest.mark.parametrize(
    "path, landed",
    [
        (None, "runtime/out/loans.parquet"),
        ("runtime/store/loans", "runtime/store/loans.parquet"),
        ("runtime/store/loans.csv", "runtime/store/loans.parquet"),
    ],
)
def test_the_rows_are_landed_as_parquet_for_the_writer(path: Any, landed: str) -> None:
    actions = plan_actions(_contract([SQL_BUILD], _binding(path=path)))
    assert actions[1]["payload"]["path"] == landed
    assert actions[1]["payload"]["format"] == "parquet"
    assert actions[2]["payload"]["source"] == landed


def test_a_plan_without_a_publish_source_is_invalid() -> None:
    actions = plan_actions(_contract([SQL_BUILD], _binding()))
    del actions[-1]["payload"]["source"]
    valid, problems = validate_plan(actions)
    assert not valid and "iceberg_publish" in problems[0]


def test_a_variable_without_a_value_stops_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIBRARY_WAREHOUSE", raising=False)
    contract = _contract([SQL_BUILD], _binding(warehouse="{{ env.LIBRARY_WAREHOUSE }}"))
    assert validate_iceberg_bindings(contract) == ([], [])
    with pytest.raises(LocalPlanError) as raised:
        plan_actions(contract)
    assert raised.value.code == "local_iceberg_unsupported"
    assert "LIBRARY_WAREHOUSE" in raised.value.why


@pytest.mark.parametrize(
    "fmt, landed",
    [
        ("iceberg", ("out/loans.parquet", "parquet")),
        ("Iceberg_Table", ("out/loans.parquet", "parquet")),
        ("parquet", ("out/loans.parquet", "parquet")),
        ("json", ("out/loans", "csv")),
    ],
)
def test_the_local_landing_of_an_iceberg_format_is_parquet(fmt: str, landed: Any) -> None:
    assert local_provider_landing("out/loans", fmt) == landed


# ── what another engine writes, and what is no request at all ───────────────


@pytest.mark.parametrize(
    "builds",
    [[SPARK_BUILD], [SINK_BUILD], [FLINK_BUILD], []],
    ids=["spark-runtime-local", "streaming-sink", "flink-outside-forge", "no-build"],
)
def test_what_another_engine_writes_stays_valid(builds: List[Dict[str, Any]]) -> None:
    for binding in (_binding(), _refused()):
        contract = _contract(builds, binding)
        assert validate_iceberg_bindings(contract)[0] == []
        assert local_iceberg_exposes(contract) == []


def test_a_spark_build_beside_a_sql_build_keeps_each_expose_with_its_writer() -> None:
    contract = _contract([SQL_BUILD, {**SPARK_BUILD, "outputs": ["stream_rows"]}], _refused())
    contract["builds"][0]["outputs"] = ["loans"]
    contract["exposes"].append(
        {"exposeId": "stream_rows", "kind": "table", "binding": _refused()},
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
    contract = _contract([{**SQL_BUILD, field: value}], _refused())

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
        return validate_iceberg_bindings(_contract([build], _refused()))[0]

    # a build that names a model has SQL to run, whether the file is there or not
    assert len(named(model)) == 1
    assert len(named(tmp_path / "gone.sql")) == 1
    assert [p for p in touched if p.name in {"model.sql", "gone.sql"}] == []


def test_the_planner_plans_what_it_can_write() -> None:
    actions = plan_actions(_contract([SQL_BUILD], _binding("parquet")))
    assert [a["op"] for a in actions] == ["execute_sql", "materialize"]
    # a Spark build's Iceberg output is that runner's: nothing is planned for it here
    assert plan_actions(_contract([SPARK_BUILD], _binding())) == []


def test_the_cli_gate_leaves_another_engines_table_alone() -> None:
    _refuse_local_iceberg(_contract([SPARK_BUILD], _refused()))  # no error


# ── apply: the provider's writer and the embedded-SQL landing ──────────────


def test_the_provider_writer_refuses_before_it_writes(tmp_path: Path) -> None:
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    for build in (SQL_BUILD, STAGED_BUILD):
        with pytest.raises(LocalPlanError) as raised:
            provider._derive_actions_from_contract(_contract([build], _refused()))
        assert raised.value.code == "local_iceberg_unsupported"
    assert not (tmp_path / "runtime").exists()
    # the same contract with a file format is a runnable action, and no publish
    ok = provider._derive_actions_from_contract(_contract([SQL_BUILD], _binding("parquet")))
    assert [a["op"] for a in ok] == ["sql"]


@pytest.mark.parametrize("build", [SQL_BUILD, STAGED_BUILD], ids=["sql", "multi-stage"])
@pytest.mark.parametrize("path", ["runtime/store/loans.parquet", "runtime/store/loans", None])
def test_the_derived_actions_publish_what_the_sql_wrote(
    tmp_path: Path, build: Dict[str, Any], path: Any
) -> None:
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)

    actions = provider._derive_actions_from_contract(_contract([build], _binding(path=path)))

    assert [a["op"] for a in actions] == ["sql", "iceberg_publish"]
    (output,) = actions[0]["outputs"]
    assert output["format"] == "parquet" and output["path"].endswith("loans.parquet")
    assert actions[1]["payload"]["source"] == output["path"]
    assert actions[1]["payload"]["target"]["table"] == "loans"


def test_a_further_iceberg_output_without_a_path_is_written_and_published(
    tmp_path: Path,
) -> None:
    contract = _contract([{**SQL_BUILD, "outputs": ["members", "loans"]}], _binding(path=None))
    contract["exposes"].append(
        {
            "exposeId": "members",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "runtime/out/members.parquet"},
            },
        }
    )
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)

    actions = provider._derive_actions_from_contract(contract)

    assert [o["path"].rsplit("/", 1)[-1] for o in actions[0]["outputs"]] == [
        "members.parquet",
        "loans.parquet",
    ]
    # beside the contract, as a declared path would be
    source = Path(actions[1]["payload"]["source"])
    assert source.resolve() == (tmp_path / "runtime/out/loans.parquet").resolve()
    # and the build runner does not announce it as another stage's to deliver
    assert further_outputs(contract, contract["builds"][0]) == []


def test_the_provider_leaves_a_build_it_does_not_run_alone(tmp_path: Path) -> None:
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    for build in (SPARK_BUILD, FLINK_BUILD):
        actions = provider._derive_actions_from_contract(_contract([build], _refused()))
        assert actions[0]["op"] == "noop"


@pytest.mark.parametrize("platform", ["local", "", None], ids=["local", "empty", "unset"])
def test_the_embedded_sql_landing_refuses_what_cannot_be_published(platform: Any) -> None:
    expose = {**_contract([], _refused(platform=platform))["exposes"][0]}
    with pytest.raises(EmbeddedSqlLandingError) as raised:
        _refuse_unlandable(expose, "runtime/store/loans.parquet", platform or "", "expose loans")
    assert "cannot write format iceberg" in raised.value.what
    assert "no location.uri" in raised.value.why
    assert "binding.format: parquet" in raised.value.fix
    for binding in (_binding(platform=platform), _binding("parquet")):
        landed = _contract([], binding)["exposes"][0]
        _refuse_unlandable(landed, "runtime/store/loans.parquet", "local", "expose loans")


def test_every_landing_path_of_an_embedded_build_refuses() -> None:
    contract = _contract([SQL_BUILD], _refused())
    with pytest.raises(EmbeddedSqlLandingError):
        refuse_unlandable_first_expose(contract, contract["builds"][0])
    published = _contract([SQL_BUILD], _binding())
    refuse_unlandable_first_expose(published, published["builds"][0])

    with pytest.raises(EmbeddedSqlLandingError):
        refuse_unlandable_stage_exposes(_contract([STAGED_BUILD], _refused()), STAGED_BUILD)
    refuse_unlandable_stage_exposes(_contract([STAGED_BUILD], _binding()), STAGED_BUILD)

    two = _contract([{**SQL_BUILD, "outputs": ["loans", "members"]}], _binding("parquet"))
    two["exposes"].append({"exposeId": "members", "kind": "table", "binding": _refused()})
    with pytest.raises(EmbeddedSqlLandingError) as raised:
        further_outputs(two, two["builds"][0])
    assert "expose members" in raised.value.what


# ── the real CLI on a binding the writer cannot publish ────────────────────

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
    overlay = {"exposes": [{"binding": _refused()}]}
    (root / "overlays" / "store.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")


def test_validate_plan_and_apply_each_stop_on_a_binding_without_a_catalogue_url(
    tmp_path: Path,
) -> None:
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
    contract = _contract([SQL_BUILD], _refused())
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
    contract = _contract([SQL_BUILD], _refused())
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


def _two_exposes(second_table: str) -> Dict[str, Any]:
    """One build that writes two exposes; the second names ``second_table``."""
    contract = _contract([{**SQL_BUILD, "outputs": ["loans", "loans_copy"]}], _binding())
    copy_expose = copy.deepcopy(contract["exposes"][0])
    copy_expose["exposeId"] = "loans_copy"
    copy_expose["binding"]["location"].update(
        {"table": second_table, "path": "runtime/store/loans_copy.parquet"}
    )
    contract["exposes"].append(copy_expose)
    return contract


@pytest.mark.parametrize("second", ["loans", "Loans"])
def test_two_exposes_that_name_one_table_are_refused(second: str) -> None:
    contract = _two_exposes(second)
    errors, _warnings = validate_iceberg_bindings(contract)
    assert len(errors) == 2 and all("name the same table" in e for e in errors)
    with pytest.raises(LocalPlanError) as refused:
        plan_actions(contract)
    assert refused.value.code == "local_iceberg_unsupported"
    assert "name the same table" in refused.value.why
    assert refused.value.extras["exposeIds"] == ["loans", "loans_copy"]


def test_two_exposes_with_their_own_tables_are_published() -> None:
    contract = _two_exposes("loans_copy")
    assert validate_iceberg_bindings(contract) == ([], [])
    ops = [action["op"] for action in plan_actions(contract)]
    assert ops.count("iceberg_publish") == 2
