# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A right 0.8.0 contract that lists every extension of Forge is handed to somebody else by no
refusal: an export, a catalog, a page, a model. On the way it may be told more than once, and a
contract that was told lists the names and holds none."""

from __future__ import annotations

import copy
import json
import logging
import socket
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build._extension_content import leave_out_extensions, without_extensions
from fluid_build.cli import main
from fluid_build.schema_manager import FluidSchemaManager
from tests.protected_product import SECRET, old_product, write
from tests.test_stream_extensions_places import old_product as stream_product

pytestmark = [pytest.mark.unit, pytest.mark.own_version]


def old_contract() -> Dict[str, Any]:
    """The bike hire of 0.7.7 with a part for each extension of Forge."""
    product = old_product()
    streams = stream_product()
    docks, topic = streams["exposes"]
    docks["exposeId"] = "docks"
    docks["binding"]["location"]["path"] = "out/docks.csv"
    docks["contract"]["invariants"] = [{"id": "has_id", "check": "trip_id <> ''"}]
    topic["exposeId"] = "dock_topic"
    topic["binding"]["location"]["topic"] = "docks"
    for build in streams["builds"]:
        build["outputs"] = ["docks"]
    streams["builds"][0]["execution"] = {
        "trigger": {"type": "manual"},
        "runtime": {"platform": "local", "resources": {"computeClass": "small"}},
    }
    product["exposes"] += [docks, topic]
    product["builds"] += streams["builds"]
    product["alerts"] = {"routes": [{"name": "chat", "kind": "slack", "connection": "chat"}]}
    return product


def new_contract() -> Dict[str, Any]:
    moved, left = ext.into_extensions(old_contract())
    assert left == [], left
    new = {**moved, "fluidVersion": "0.8.0-preview.1", "requiredExtensions": sorted(ext.names())}
    assert ext.used(new) == ext.names()
    return new


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("home", "work", "work/out", "work/in"):
        (tmp_path / name).mkdir(exist_ok=True)
    for variable, value in {
        "HOME": str(tmp_path / "home"),
        "COLUMNS": "200",
        "DMM_API_KEY": "example-key-not-real",  # pragma: allowlist secret
        "FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA": "files.bikes.public",
        "FLUID_DISTORTION_MARKERENV": SECRET,
    }.items():
        monkeypatch.setenv(variable, value)
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)

    def refused(*_args: Any, **_more: Any) -> None:
        raise OSError("no test of a text connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "work"


def _targets() -> List[str]:
    import fluid_build.build_runners.catalog_registrars  # noqa: F401  (registers each of them)
    from fluid_build.api.catalog_backend import all_catalog_backend_specs

    return sorted({"fluid-command-center", *(spec.name for spec in all_catalog_backend_specs())})


COMMANDS = [
    *(
        f"publish contract.fluid.yaml --target {name}:http://127.0.0.1:9 --dry-run"
        for name in _targets()
    ),
    "datamesh-manager publish contract.fluid.yaml --dry-run --with-contract",
    "datamesh-manager publish contract.fluid.yaml contract.fluid.yaml --dry-run",
    "generate standard contract.fluid.yaml --format odcs --out out/odcs",
    "generate standard contract.fluid.yaml --format odps --out out/odps.yaml",
    "generate standard contract.fluid.yaml --format odps-bitol --out out/bitol.yaml",
    "generate standard contract.fluid.yaml --format odps-v4.1 --out out/opds.json",
    "odcs export contract.fluid.yaml --out out/one.odcs.yaml",
    "odps-bitol export contract.fluid.yaml --out out/one.odps.yaml",
    "export-opds contract.fluid.yaml --out out/opds.json",
    "generate artifacts contract.fluid.yaml --out out/artifacts",
    "docs --src . --out out/docs",
]


def _run(command: str) -> Any:
    try:
        return main(command.split())
    except SystemExit as stopped:
        return stopped.code


@pytest.mark.parametrize("command", COMMANDS)
def test_no_command_that_tells_refuses_it(
    work: Path, capsys: Any, caplog: Any, command: str
) -> None:
    """It ends as it does for the same product of 0.7.7, and writes the same files."""
    caplog.set_level(logging.DEBUG)
    write(work, old_contract())
    before = _run(command)
    made = {path.relative_to(work) for path in (work / "out").rglob("*")}
    first = "".join(capsys.readouterr())
    assert before == 0, first[-600:]
    caplog.clear()
    write(work, new_contract())

    assert _run(command) == 0, "".join(capsys.readouterr())[-600:]

    said = "".join(capsys.readouterr()) + caplog.text
    assert "ExtensionNotRead" not in said and "no object of it has" not in said
    assert "not loaded" not in "".join(
        path.read_text(encoding="utf-8") for path in (work / "out").rglob("*.html")
    )
    assert {path.relative_to(work) for path in (work / "out").rglob("*")} == made


def test_the_contract_is_right() -> None:
    result = FluidSchemaManager().validate_contract(new_contract(), offline_only=True)

    assert result.is_valid, result.errors


# ── told twice ────────────────────────────────────────────────────────────────


def test_telling_twice_gives_what_telling_once_gives() -> None:
    for form in (new_contract(), ext.for_engines(new_contract())):
        told, left = without_extensions(form)

        assert left
        assert told["requiredExtensions"] == sorted(ext.names())
        assert without_extensions(told) == (told, [])
        from_a_file = yaml.safe_load(yaml.safe_dump(copy.deepcopy(told)))
        assert leave_out_extensions(from_a_file, "The test") == told


def test_what_was_told_is_no_contract_to_act_on() -> None:
    told, _left = without_extensions(new_contract())

    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.for_engines(told)
    assert caught.value.path[0] == "requiredExtensions"


def test_telling_still_refuses_what_cannot_be_read() -> None:
    """The text would say less about what is protected than the contract does."""
    wrong = new_contract()
    wrong["exposes"][0]["extensions"][ext.PRIVACY]["nothingReadsThis"] = 1
    near = new_contract()
    held = near["exposes"][0]["extensions"]
    held["forge.privacy"] = held.pop(ext.PRIVACY)

    for contract in (wrong, near):
        with pytest.raises(ext.ExtensionNotRead):
            without_extensions(contract)


# ── library calls ─────────────────────────────────────────────────────────────


def _payload_text(contract: Any) -> str:
    from fluid_build.api.catalog_publication import CatalogPublicationPayload

    payload = CatalogPublicationPayload.from_contract(contract)
    assert payload.specs.odps_yaml and payload.specs.fluid_yaml
    assert all(asset.odcs_yaml for asset in payload.assets), "one contract for each output"
    return repr(payload)


def test_the_entry_of_a_catalog_is_the_same_however_often_it_was_told() -> None:
    told, _left = without_extensions(new_contract())
    wanted = _payload_text(new_contract())

    assert _payload_text(ext.for_engines(new_contract())) == wanted
    assert _payload_text(told) == wanted


def test_a_registration_after_a_build_gets_a_told_contract() -> None:
    from fluid_build.build_runners import _catalog

    got: List[Any] = []

    class Registrar:
        name = "of-the-test"

        def register(self, product_id: str, expose_id: str, contract: Any, _classes: Any) -> Any:
            got.append(contract)
            _payload_text(contract)  # what each of Forge's own makes of it
            return _catalog.RegistrationResult(target=self.name, urn="urn:test", succeeded=True)

    _catalog.register_registrar("of-the-test", Registrar())  # type: ignore[arg-type]
    try:
        outcome = _catalog.register_all(
            _catalog.CatalogPlan(targets=["of-the-test"]),
            "bike.trips",
            "trips",
            ext.for_engines(new_contract()),
        )
    finally:
        _catalog._REGISTRY.pop("of-the-test", None)

    assert [result.succeeded for result in outcome.results] == [True], outcome.results
    assert got == [without_extensions(new_contract())[0]]


def test_a_model_gets_the_resource() -> None:
    from fluid_build.output_ports.mcp.server import _read_resource_payload

    read = ext.for_engines(new_contract())

    for end in ("contract.yaml", "expose.json"):
        for contract in (read, without_extensions(read)[0]):
            text = _read_resource_payload(
                uri=f"fluid://bike.trips/trips/{end}",
                contract=contract,
                expose=contract["exposes"][0],
            )
            assert "trip_id" in text and ext.READ_MARK not in text and SECRET not in text


def test_the_record_beside_a_table_is_written() -> None:
    from fluid_build.iac.contract_record import contract_record_yaml

    read = ext.for_engines(new_contract())

    written = contract_record_yaml(read, sort_keys=False)

    assert written == contract_record_yaml(without_extensions(read)[0], sort_keys=False)
