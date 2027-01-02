# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where the operations and Snowflake extensions of a 0.8.0 contract go and do not go: what
leaves the process, what a message names, what ``fluid diff`` says, and what each command says of
the containers."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build import _written_places
from fluid_build._extension_content import (
    expose_without_extensions,
    leave_out_of_actions,
    without_extensions,
)
from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.api.changelog import compare_contracts
from fluid_build.cli import main
from fluid_build.forge.core import artifact_fanout
from fluid_build.iac.contract_record import contract_record_yaml
from tests.test_stream_extensions_places import write, written

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

LOG = logging.getLogger(__name__)
PREVIEW = "0.8.0-preview.1"
IMAGE = "registry.example/library/ledger@sha256:" + "a" * 64
MARKS = ("MARKERconnection", "MARKERmail", "MARKERrelease", "MARKERclass", "MARKERrole")
OPS = f"extensions.{ext.OPERATIONS}"


def old_product() -> Dict[str, Any]:
    """A product of 0.7.7 with a marked text in each part."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bike.trips",
        "name": "Bike trips",
        "domain": "mobility",
        "metadata": {"layer": "Bronze", "owner": {"team": "bike-data"}},
        "alerts": {
            "defaults": False,
            "routes": [
                {"name": "chat", "kind": "slack", "connection": "MARKERconnection"},
                {"name": "mail", "kind": "email", "to": ["MARKERmail@bike-data.dev"]},
            ],
        },
        "builds": [
            {
                "id": "load",
                "engine": "sql",
                "pattern": "embedded-logic",
                "outputs": ["trips"],
                "properties": {"sql": "SELECT 1 AS trip_id"},
                "execution": {
                    "trigger": {"type": "schedule", "schedule": "0 5 * * *"},
                    "runtime": {"platform": "local", "resources": {"computeClass": "MARKERclass"}},
                    "orchestration": {
                        "engine": "airflow",
                        "airflow": {
                            "taskRunner": {
                                "kind": "container",
                                "image": IMAGE,
                                "release": "/releases/MARKERrelease",
                            }
                        },
                    },
                },
            }
        ],
        "exposes": [
            {
                "exposeId": "trips",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "iceberg",
                    "location": {"database": "bikes", "table": "trips", "bucket": "example-lake"},
                },
                "contract": {"schema": [{"name": "trip_id", "type": "integer"}]},
                "iceberg": {
                    "maintenance": {
                        "backend": "glue",
                        "roleArn": "arn:aws:iam::123456789012:role/MARKERrole",
                        "expireSnapshots": {"olderThan": "P7D"},
                    }
                },
            }
        ],
    }


def new_product() -> Dict[str, Any]:
    moved, left = ext.into_extensions(old_product())
    assert left == [], left
    return {**moved, "fluidVersion": PREVIEW}


def marks_in(text: str) -> List[str]:
    return [mark for mark in (*MARKS, ext.READ_MARK) if mark in text]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.delenv("FLUID_SCHEDULE_IMAGE_ALLOWLIST", raising=False)
    monkeypatch.setenv("DMM_API_KEY", "example-key-not-real")
    return tmp_path / "work"


def said(capsys: Any) -> str:
    """What the command printed, without the line breaks of the console."""
    out = capsys.readouterr()
    return "".join((out.out + out.err).split())


# ── what leaves the process ───────────────────────────────────────────────────


def test_each_part_has_its_mark_in_the_written_contract() -> None:
    assert ext.used(new_product()) == {ext.OPERATIONS, ext.SNOWFLAKE}
    assert marks_in(yaml.safe_dump(new_product())) == list(MARKS)


@pytest.mark.parametrize(
    "command",
    [
        "generate standard contract.fluid.yaml --format odps --out out",
        "generate standard contract.fluid.yaml --format odps-bitol --out out",
        "generate standard contract.fluid.yaml --format odcs --out out",
        "generate standard contract.fluid.yaml --format odps-v4.1 --out out",
        "generate standard contract.fluid.yaml --format opds --out out",
        "export-opds contract.fluid.yaml --out out",
        "odcs export contract.fluid.yaml --out out",
        "odps-bitol export contract.fluid.yaml --out out",
        "docs --src . --out out",
        "datamesh-manager publish contract.fluid.yaml --dry-run --with-contract",
        "viz-graph contract.fluid.yaml --out out/graph.dot",
    ],
)
def test_no_export_holds_a_part(work: Path, capsys: Any, command: str) -> None:
    write(work, new_product())

    assert main(command.split()) == 0

    out = capsys.readouterr()
    assert marks_in(out.out + out.err + written(work)) == []


def test_the_generated_artifacts_hold_no_part(work: Path) -> None:
    given = write(work, new_product())

    for emit in (artifact_fanout._emit_odcs, artifact_fanout._emit_odps_bitol):
        assert emit(given, work / "artifacts", LOG)

    assert marks_in(written(work / "artifacts")) == []


def test_records_and_catalogs_get_none_of_what_the_engines_hold() -> None:
    read = ext.for_engines(new_product())

    record = contract_record_yaml(read, sort_keys=False)
    payload = repr(CatalogPublicationPayload.from_contract(read))
    kept = json.dumps(without_extensions(read)[0])
    shown = json.dumps(expose_without_extensions(read, read["exposes"][0]))
    actions = [{"params": {"build": read["builds"][0], "expose": read["exposes"][0]}}]
    steps = json.dumps(leave_out_of_actions(actions, read, "It"))

    for text in (record, payload, kept, shown, steps):
        assert "trip_id" in text
        assert marks_in(text) == []


def test_the_page_of_a_plan_holds_no_part_and_the_plan_the_written_contract(
    work: Path, capsys: Any
) -> None:
    write(work, new_product())

    code = main("plan contract.fluid.yaml --out plan.json --html plan.html --provider aws".split())
    assert code == 0, said(capsys)

    assert marks_in(Path("plan.html").read_text(encoding="utf-8")) == []
    plan = json.loads(Path("plan.json").read_text(encoding="utf-8"))
    assert plan["contract"] == new_product()


@pytest.mark.parametrize("command_center", [True, False], ids=["command center", "catalog"])
def test_publish_sends_the_written_form_or_none_of_the_parts(
    work: Path, command_center: bool
) -> None:
    import asyncio
    from unittest.mock import MagicMock, patch

    from fluid_build.cli import publish
    from fluid_build.providers.catalogs.fluid_cc import FluidCommandCenterProvider

    path = write(work, new_product())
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
        assert marks_in(json.dumps(sent)) == []


# ── the place a message names ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "message, wanted",
    [
        ("alerts.routes[0].to: x", f"{OPS}.alerts.routes[0].to: x"),
        ("set alerts.sla: PT4H", f"set {OPS}.alerts.sla: PT4H"),
        ("/alerts/routes/1: x", f"/extensions/{ext.OPERATIONS}/alerts/routes/1: x"),
        (
            "builds[load].execution.orchestration.airflow.taskRunner.image: x",
            f"builds[load].{OPS}.airflow.taskRunner.image: x",
        ),
        (
            "builds[].execution.orchestration.airflow.taskRunner (build 'load')",
            f"builds[].{OPS}.airflow.taskRunner (build 'load')",
        ),
        (
            "exposes[trips].iceberg.maintenance.expireSnapshots.olderThan x",
            f"exposes[trips].{OPS}.icebergMaintenance.expireSnapshots.olderThan x",
        ),
        ("a table's iceberg.maintenance runs", f"a table's {OPS}.icebergMaintenance runs"),
        (
            "builds[load].execution.runtime.resources.computeClass names a class",
            f"builds[load].extensions.{ext.SNOWFLAKE}.computeClass names a class",
        ),
        ("https://example.com/alerts/1 is a URL", "https://example.com/alerts/1 is a URL"),
        ("builds[load].execution.trigger: x", "builds[load].execution.trigger: x"),
    ],
)
def test_a_finding_names_the_place_of_the_file(message: str, wanted: str) -> None:
    read = ext.for_engines(new_product())

    assert _written_places.text(message, read) == wanted
    assert _written_places.text(wanted, read) == wanted, "a place is translated once"


def test_a_contract_of_0_8_without_a_part_is_told_the_extension() -> None:
    message = "leave the routes out with alerts.defaults: false, or properties.stream"

    assert _written_places.text(message, {"fluidVersion": PREVIEW}) == (
        f"leave the routes out with {OPS}.alerts.defaults: false, or "
        f"extensions.{ext.STREAMS}.stream"
    )
    assert _written_places.text(message, {"fluidVersion": "0.7.7"}) == message


def _report(work: Path, product: Dict[str, Any]) -> str:
    write(work, product)
    main("validate contract.fluid.yaml --report report.json".split())
    return Path("report.json").read_text(encoding="utf-8")


def test_validate_names_the_places_of_the_extensions(work: Path) -> None:
    product = new_product()
    content = product["extensions"][ext.OPERATIONS]
    content["alerts"]["sla"] = "PT4H"  # no route watches it: a warning
    block = product["exposes"][0]["extensions"][ext.OPERATIONS]["icebergMaintenance"]
    del block["roleArn"]

    report = json.loads(_report(work, product))
    text = "\n".join(f'{issue["message"]} {issue.get("pointer", "")}' for issue in report["issues"])

    assert f"{OPS}.alerts.sla" in text, text
    assert f"{OPS}.icebergMaintenance" in text, text
    assert "iceberg.maintenance" not in text and " alerts." not in text, text
    assert "gives it no meaning" not in text, "advice on a part at its old place"


def test_a_url_pasted_as_a_connection_is_never_printed(work: Path, capsys: Any) -> None:
    pasted = "https://events.example.com/integration/ab12cd34/70867728950e/"
    product = new_product()
    product["extensions"][ext.OPERATIONS]["alerts"]["routes"][0]["connection"] = pasted

    text = _report(work, product)

    assert "ab12cd34" not in text + said(capsys)
    errors = "\n".join(i["message"] for i in json.loads(text)["issues"] if i["severity"] == "error")
    assert f"{OPS}.alerts.routes[0].connection" in errors, errors


@pytest.mark.parametrize(
    "command",
    [
        "generate schedule contract.fluid.yaml -o dags",
        "generate artifacts contract.fluid.yaml --emit schedule --out artifacts",
    ],
)
def test_a_task_runner_that_is_refused_is_named_in_its_extension(
    work: Path, capsys: Any, command: str
) -> None:
    write(work, new_product())  # the operator allows no image

    assert main(command.split()) != 0

    out = said(capsys)
    assert "FLUID_SCHEDULE_IMAGE_ALLOWLIST" in out
    assert "execution.orchestration" not in out


def test_compute_names_the_place_of_a_class(work: Path, capsys: Any) -> None:
    write(work, new_product())
    (work / "fluid.workspace.yaml").write_text("version: 1\n", encoding="utf-8")
    (work / "fluid.compute.yaml").write_text(
        "fluidComputePolicy: 1\nenvironments: [dev]\ndefaultEnvironment: dev\n"
        "snowflake:\n  classes:\n    small:\n      warehouses: {dev: W}\n",
        encoding="utf-8",
    )

    assert main("compute resolve contract.fluid.yaml".split()) != 0

    out = said(capsys)
    assert f"builds[load].extensions.{ext.SNOWFLAKE}.computeClass" in out
    assert "resources.computeClass" not in out


def test_maintain_says_that_an_expose_declares_no_upkeep(work: Path, capsys: Any) -> None:
    product = new_product()
    del product["exposes"][0]["extensions"]
    write(work, product)

    assert main("apply contract.fluid.yaml --mode maintain --expose-id trips --yes".split()) != 0

    assert f"{OPS}.icebergMaintenance" in said(capsys)


@pytest.mark.parametrize(
    "command",
    [
        "plan contract.fluid.yaml --out plan.json",
        "apply contract.fluid.yaml --yes",
        "generate iac contract.fluid.yaml --provider aws --out tofu",
    ],
)
def test_an_orchestrator_that_is_not_named_stops_each_command(
    work: Path, capsys: Any, command: str
) -> None:
    product = new_product()
    del product["builds"][0]["execution"]["orchestration"]
    write(work, product)

    assert main(command.split()) != 0

    assert "execution.orchestration.engine" in said(capsys)
    assert not (work / "plan.json").exists() and not (work / "tofu").exists()


# ── the containers ────────────────────────────────────────────────────────────


def _packaged(containers: Dict[str, str]) -> Dict[str, Any]:
    product = new_product()
    product["packaging"] = {"mode": "shared", "pool": "lake", "containers": containers}
    return product


@pytest.mark.parametrize(
    "command",
    [
        "validate contract.fluid.yaml",
        "plan contract.fluid.yaml --out plan.json",
        "apply contract.fluid.yaml --yes",
    ],
)
def test_mwaa_of_its_own_stops_validate_plan_and_apply(
    work: Path, capsys: Any, command: str
) -> None:
    write(work, _packaged({"mwaaEnvironment": "isolated"}))

    assert main(command.split()) != 0

    assert "shared-only-container" in said(capsys)
    assert not (work / "plan.json").exists() and not (work / "out").exists()


def test_validate_warns_of_a_container_forge_does_not_know(work: Path) -> None:
    report = json.loads(_report(work, _packaged({"kmskey": "shared"})))

    (warning,) = [issue["message"] for issue in report["issues"] if "kmskey" in issue["message"]]
    assert "does nothing with it. Did you mean kmsKey?" in warning


# ── fluid diff ────────────────────────────────────────────────────────────────


def _diff(before: Dict[str, Any], after: Dict[str, Any]) -> List[Any]:
    report = compare_contracts(before, after, validate=False)
    return sorted(
        (change.kind, change.severity, change.path)
        for change in (*report.breaking, *report.non_breaking, *report.info)
    )


def test_a_change_of_the_upkeep_names_the_extension() -> None:
    old_after, new_after = old_product(), new_product()
    old_after["exposes"][0]["iceberg"]["maintenance"]["expireSnapshots"]["olderThan"] = "P1D"
    held = new_after["exposes"][0]["extensions"][ext.OPERATIONS]
    held["icebergMaintenance"]["expireSnapshots"]["olderThan"] = "P1D"

    old, new = _diff(old_product(), old_after), _diff(new_product(), new_after)

    ((kind, severity, path),) = old
    assert path == "exposes[0].iceberg"
    assert new == [(kind, severity, f"exposes[0].{OPS}.icebergMaintenance")]


def test_another_change_of_the_iceberg_block_keeps_its_place() -> None:
    after = new_product()
    after["exposes"][0]["iceberg"] = {"writeFormat": "orc"}

    assert [path for _k, _s, path in _diff(new_product(), after)] == ["exposes[0].iceberg"]


@pytest.mark.parametrize("back", [False, True], ids=["to 0.8", "to 0.7.7"])
def test_a_move_between_the_versions_changes_no_part(back: bool) -> None:
    sides = (old_product(), new_product())

    changes = _diff(*(sides[::-1] if back else sides))

    assert [path for _k, _s, path in changes if path.startswith("exposes")] == []


# ── environments ──────────────────────────────────────────────────────────────


def test_an_overlay_file_changes_the_image_of_a_task_runner(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    other = "registry.example/library/ledger@sha256:" + "b" * 64
    monkeypatch.setenv("FLUID_SCHEDULE_IMAGE_ALLOWLIST", "registry.example/library")
    write(work, new_product())
    runner = {"airflow": {"taskRunner": {"image": other}}}
    patch = {"builds": [{"id": "load", "extensions": {ext.OPERATIONS: runner}}]}
    (work / "overlays").mkdir()
    (work / "overlays" / "prod.yaml").write_text(yaml.safe_dump(patch), encoding="utf-8")

    code = main("generate schedule contract.fluid.yaml --env prod -o dags".split())
    assert code == 0, said(capsys)

    text = written(work / "dags")
    assert other in text and IMAGE not in text


def test_an_entry_of_environments_changes_neither_extension(work: Path) -> None:
    product = new_product()
    runner = {"airflow": {"poolPerOutputTable": True}}
    product["environments"] = {"prod": {"extensions": {ext.OPERATIONS: runner}}}

    text = _report(work, product)

    assert "an environment does not change this extension here" in text
    assert f"/environments/prod/extensions/{ext.OPERATIONS}" in text
