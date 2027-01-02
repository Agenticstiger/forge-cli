# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``requiredExtensions`` of a 0.8.0 contract lists an extension of Forge, and no object has it:
somebody wanted what it does. Every command that acts and every entry into the library refuses."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.cli import main
from fluid_build.schema_manager import FluidSchemaManager
from tests.protected_product import PREVIEW, new_product, old_product, write

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

#: Names that somebody may have meant as the privacy extension, and that somebody else may own.
MEANT = ["org.fluid.privacy", "com.example.masks"]


def unprotected(under: str = "") -> Dict[str, Any]:
    """The bike hire, whose list asks for privacy and whose objects do not have it, or have it
    under another name."""
    product = new_product()
    for owner in (product, *product["consumers"], *product["exposes"]):
        held = owner.get("extensions", {}).pop(ext.PRIVACY, None)
        if held is not None and under:
            owner["extensions"][under] = held
        if owner.get("extensions") == {}:
            del owner["extensions"]
    return product


# ── where the extensions are read ─────────────────────────────────────────────


@pytest.mark.parametrize("under", ["", *MEANT])
def test_a_listed_extension_that_no_object_has_is_refused(under: str) -> None:
    product = unprotected(under)
    at = product["requiredExtensions"].index(ext.PRIVACY)

    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.for_engines(product)

    assert caught.value.path == ("requiredExtensions", at)
    assert ext.PRIVACY in caught.value.why
    if under:
        assert f"extensions that Forge does not read: {under}." in caught.value.why
    else:
        assert "does not read" not in caught.value.why
    assert ext.for_findings(product)["exposes"][1]["kind"] == "data_profile"


@pytest.mark.parametrize("name", sorted(ext.names()))
def test_each_extension_of_forge_is_judged(name: str) -> None:
    contract = {"fluidVersion": PREVIEW, "requiredExtensions": [name], "exposes": []}

    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.for_engines(contract)

    assert caught.value.pointer == "/requiredExtensions/0" and name in caught.value.why
    assert ext.for_engines({**contract, "fluidVersion": "0.7.7"})["exposes"] == []


def test_an_extension_of_another_tool_is_not_judged_here() -> None:
    contract = {"fluidVersion": PREVIEW, "requiredExtensions": ["com.example.costs"]}

    assert ext.unused(contract) == []
    assert ext.for_engines(contract) is contract


def test_many_names_and_long_ones_are_cut() -> None:
    other = {f"com.example.n{number}": {} for number in range(9)}
    contract = {
        "fluidVersion": PREVIEW,
        "requiredExtensions": [ext.PRIVACY],
        "extensions": {**other, "a" * 300_000: {}},
    }

    ((_name, _path, said),) = ext.unused(contract)

    assert len(said) < 900 and "(300000 characters)" in said and "and 5 more" in said


def test_an_environment_is_no_place_for_what_protects() -> None:
    """An entry of the block can hold a topic, which then counts; never a mask."""
    held = {"exposes": [{"exposeId": "a", "extensions": {ext.PRIVACY: {"masking": []}}}]}
    topic = {"binding": {"extensions": {ext.KAFKA: {"topic": {"partitions": 2}}}}}
    contract = {"fluidVersion": PREVIEW, "exposes": [{"exposeId": "a"}]}

    only = {**contract, "requiredExtensions": [ext.PRIVACY], "environments": {"prod": held}}
    with pytest.raises(ext.ExtensionNotRead):
        ext.for_engines(only)
    entry = {"prod": {"exposes": [{"exposeId": "a", **topic}]}}
    kafka = {**contract, "requiredExtensions": [ext.KAFKA], "environments": entry}
    assert ext.as_written(ext.for_engines(kafka)) == kafka


# ── a contract that was judged ────────────────────────────────────────────────


def test_a_part_of_a_judged_contract_is_not_judged_again() -> None:
    """An engine looks at some outputs alone: the list asked for what the others have."""
    product = new_product()
    del product["extensions"]  # the contract's own, which no engine leaves out
    read = ext.for_engines(product)
    part = {**read, "exposes": [], "consumers": []}

    assert ext.for_engines(part) == part
    assert ext.for_engines(copy.deepcopy(part)) == part
    again = ext.without_unused(part)
    assert "requiredExtensions" not in again
    assert ext.as_written(again) == {
        key: value for key, value in product.items() if key != "requiredExtensions"
    } | {"exposes": [], "consumers": []}


def test_what_was_judged_goes_back_exactly() -> None:
    read = ext.for_engines(new_product())

    assert ext.READ_MARK in read
    assert ext.as_written(read) == new_product()
    for gone in (ext.as_written(read), ext.as_told(read), ext.at_old_places_only(read)):
        assert ext.READ_MARK not in json.dumps(gone)
    from_a_file = json.loads(json.dumps(read))
    with pytest.raises(ext.ExtensionNotRead):
        ext.for_engines(from_a_file)


def test_a_mark_that_somebody_wrote_judges_nothing() -> None:
    marked = {**unprotected(), ext.READ_MARK: {"by": 10**9 + 7 + len("")}}
    marked = json.loads(json.dumps(marked))

    with pytest.raises(ext.ExtensionNotRead):
        ext.for_engines(marked)


# ── the ways in ───────────────────────────────────────────────────────────────


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.setenv("DMM_API_KEY", "example-key-not-real")
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "work"


COMMANDS = [
    "validate contract.fluid.yaml",
    "plan contract.fluid.yaml --out out/plan.json",
    "apply contract.fluid.yaml --yes",
    "apply contract.fluid.yaml --yes --mode amend-and-build",
    "diff contract.fluid.yaml --no-live --out out/diff.json",
    "diff contract.fluid.yaml --baseline contract.fluid.yaml",
    "test contract.fluid.yaml",
    "verify contract.fluid.yaml",
    "bundle contract.fluid.yaml --out out/b.tgz --format tgz",
    "mask contract.fluid.yaml --in in --out out/masked",
    "profile contract.fluid.yaml --allow-non-dp-release --source data/trips.csv --out out/p.json",
    "profile contract.fluid.yaml --allow-non-dp-release --consumer city --expose-id trips "
    "--source data/trips.csv --out out/p.json",
    "privacy-audit contract.fluid.yaml --source data/trips.csv --synthetic data/trips.csv "
    "--without-holdout --out out/a.json",
    "mcp output-port serve contract.fluid.yaml --expose-id trips",
    "mcp output-port serve contract.fluid.yaml --expose-id trips --consumer city",
    "mcp output-port list contract.fluid.yaml",
    "mcp output-port doctor contract.fluid.yaml --expose-id trips",
    "policy-check contract.fluid.yaml",
    "policy-compile contract.fluid.yaml --out out/bindings.json",
    "generate artifacts contract.fluid.yaml --out out/artifacts",
    "generate iac contract.fluid.yaml --out out/tofu",
    "generate schedule contract.fluid.yaml --scheduler airflow --out out/dags",
    "generate dbt-tests contract.fluid.yaml --out out/schema.yml",
    "generate transformation contract.fluid.yaml --out out/dbt",
    "generate standard contract.fluid.yaml --format odcs --out out/odcs",
    "odcs export contract.fluid.yaml --out out/one.odcs.yaml",
    "export contract.fluid.yaml --engine airflow -o out/dag",
    "publish contract.fluid.yaml --dry-run --target fluid-command-center",
    "datamesh-manager publish contract.fluid.yaml --dry-run",
    "viz-graph contract.fluid.yaml --out out/graph.dot",
    "secrets check contract.fluid.yaml",
]


@pytest.mark.parametrize("under", ["", *MEANT], ids=["nowhere", "privacy", "masks"])
@pytest.mark.parametrize("command", COMMANDS)
def test_every_command_refuses_it(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, command: str, under: str
) -> None:
    started: List[Any] = []
    if "serve" in command:
        pytest.importorskip("mcp")
        monkeypatch.setattr(
            "fluid_build.output_ports.mcp.run_stdio", lambda **kwargs: started.append(kwargs) or 0
        )
    write(work, unprotected(under))

    try:
        code: Any = main(command.split())
    except SystemExit as stopped:
        code = stopped.code

    said = "".join("".join(capsys.readouterr()).split())
    assert code not in (0, None), said[-600:]
    assert started == []
    assert ext.PRIVACY in said, said[-600:]
    assert [path for path in (work / "out").rglob("*") if path.is_file()] == []


def test_validate_says_it_once(work: Path) -> None:
    write(work, unprotected(MEANT[0]))

    assert main("validate contract.fluid.yaml --report report.json".split()) != 0

    issues = json.loads(Path("report.json").read_text(encoding="utf-8"))["issues"]
    errors = [issue for issue in issues if issue["severity"] == "error"]
    assert [issue["pointer"].rpartition("/")[0] for issue in errors] == ["/requiredExtensions"]


def test_the_catalog_has_no_page_of_it(work: Path) -> None:
    """One contract that cannot be read does not stop the pages of the others."""
    write(work, unprotected(MEANT[0]))

    main("docs --src . --out out".split())

    text = "".join(p.read_text(encoding="utf-8") for p in (work / "out").rglob("*.html"))
    assert "not loaded" in text and ext.PRIVACY in text
    assert "station" not in text, "no page shows its columns"


def _entries() -> Dict[str, Callable[[Dict[str, Any]], Any]]:
    from fluid_build.api import expand_extensions
    from fluid_build.data_profile import lint_contract
    from fluid_build.data_rules._compile import compile_rules
    from fluid_build.policy.schema_engine import SchemaBasedPolicyEngine

    def port(contract: Dict[str, Any]) -> Any:
        pytest.importorskip("mcp")
        from fluid_build.output_ports.mcp import OutputPortMcpServer, OutputPortPolicy

        return OutputPortMcpServer(
            contract=contract, expose=contract["exposes"][0], policy=OutputPortPolicy()
        )

    return {
        "expand": expand_extensions,
        "rules": compile_rules,
        "profiles": lint_contract,
        "policy": SchemaBasedPolicyEngine,
        "port": port,
    }


@pytest.mark.parametrize("entry", _entries())
@pytest.mark.usefixtures("in_a_scratch_directory")
def test_a_library_refuses_it(entry: str) -> None:
    call = _entries()[entry]

    with pytest.raises(ext.ExtensionNotRead):
        call(unprotected(MEANT[0]))
    call(new_product())


def test_the_check_before_serving_refuses_it() -> None:
    result = FluidSchemaManager().validate_contract(
        unprotected(), offline_only=True, served_only=True
    )

    assert not result.is_valid
    (said,) = [error for error in result.errors if ext.PRIVACY in error]
    assert said.startswith("/requiredExtensions/")


# ── an environment, and an upgrade ────────────────────────────────────────────


def _environment_without_masks(work: Path, product: Dict[str, Any]) -> Tuple[Path, Path]:
    """A contract whose masks distort, and an overlay under which each is one of the core."""
    for expose in product["exposes"]:
        expose.pop("producer", None)
    path = write(work, product)
    (work / "overlays").mkdir()
    overlay = work / "overlays" / "prod.yaml"
    return path, overlay


def test_an_upgrade_writes_no_environment_that_lists_what_it_lacks(work: Path, capsys: Any) -> None:
    old = old_product()
    old["exposes"] = old["exposes"][:1]
    del old["privacy"], old["consumers"]
    trips = old["exposes"][0]
    del trips["policy"]["privacy"]["contributorKey"]
    del trips["contract"]["schema"][2]["placeholders"]
    trips["policy"]["privacy"]["masking"] = [{"column": "day", "strategy": "shift"}]
    path, overlay = _environment_without_masks(work, old)
    hashed = [{"column": "rider", "strategy": "hash"}]
    change = {"exposeId": "trips", "policy": {"privacy": {"masking": hashed}}}
    overlay.write_text(yaml.safe_dump({"exposes": [change]}), encoding="utf-8")
    before = (path.read_bytes(), overlay.read_bytes())

    code = main("contract upgrade contract.fluid.yaml --write".split())

    said = " ".join("".join(capsys.readouterr()).split())
    assert code == 1 and (path.read_bytes(), overlay.read_bytes()) == before
    assert "prod" in said


# ── the part stands in an overlay alone ───────────────────────────────────────


def _with_the_part_in_an_overlay(work: Path, version: str) -> None:
    """The contract lists what one environment needs, and has no such part itself."""
    key = {"contributorKey": ["rider"]}
    product = unprotected()
    change: Dict[str, Any] = {"extensions": {ext.PRIVACY: key}}
    if version == "0.7.7":
        product = old_product()
        del product["privacy"]
        del product["exposes"][0]["policy"]["privacy"]
        for consumer in product["consumers"]:
            consumer.pop("audience", None), consumer.pop("clearance", None)
        change = {"policy": {"privacy": key}}
    write(work, product)
    (work / "overlays").mkdir(exist_ok=True)
    overlay = {"exposes": [{"exposeId": "trips", **change}]}
    (work / "overlays" / "prod.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")


IN_AN_ENVIRONMENT = [
    "validate contract.fluid.yaml --env prod",
    "plan contract.fluid.yaml --env prod --out out/plan.json",
    "bundle contract.fluid.yaml --env prod --out out/b.tgz --format tgz",
    "profile contract.fluid.yaml --env prod --allow-non-dp-release --expose-id trips "
    "--source data/trips.csv --out out/p.json",
]


@pytest.mark.parametrize("command", IN_AN_ENVIRONMENT)
def test_a_part_in_an_overlay_alone_is_enough_for_that_environment(
    work: Path, capsys: Any, command: str
) -> None:
    """The contract without its overlay is read to compare the two, and is not judged."""
    (work / "out").mkdir()
    _with_the_part_in_an_overlay(work, "0.7.7")
    before = main(command.split())
    first = "".join(capsys.readouterr())
    _with_the_part_in_an_overlay(work, PREVIEW)

    code = main(command.split())

    said = "".join(capsys.readouterr())
    assert (before, code) == (0, 0), first[-400:] + said[-400:]
    assert "no object of it has" not in said


@pytest.mark.parametrize("command", [each.replace(" --env prod", "") for each in IN_AN_ENVIRONMENT])
def test_the_contract_without_its_overlay_is_still_refused(
    work: Path, capsys: Any, command: str
) -> None:
    _with_the_part_in_an_overlay(work, PREVIEW)

    assert main(command.split()) != 0
    assert ext.PRIVACY in "".join("".join(capsys.readouterr()).split())


def test_a_pipeline_is_written_when_an_environment_uses_the_name(work: Path, capsys: Any) -> None:
    """Which environment it runs is chosen in the pipeline. A name that none uses is refused."""
    _with_the_part_in_an_overlay(work, PREVIEW)
    command = "generate ci contract.fluid.yaml --system github --out out/ci.yml".split()

    assert main(command) == 0, "".join(capsys.readouterr())
    (work / "overlays" / "prod.yaml").write_text("name: Trips\n", encoding="utf-8")
    capsys.readouterr()
    assert main(command) != 0
    assert ext.PRIVACY in "".join("".join(capsys.readouterr()).split())


def test_the_contract_alone_is_still_compared(work: Path, capsys: Any) -> None:
    """An overlay that brings a privacy block of its own changes the one of the contract."""
    _with_the_part_in_an_overlay(work, PREVIEW)
    block = {"extensions": {ext.PRIVACY: {"privacy": {"formalDpRequired": False}}}}
    (work / "overlays" / "prod.yaml").write_text(yaml.safe_dump(block), encoding="utf-8")

    for command in IN_AN_ENVIRONMENT[2:]:
        assert main(command.split()) != 0
        said = " ".join("".join(capsys.readouterr()).split())
        assert "privacy block" in said, said[-400:]
