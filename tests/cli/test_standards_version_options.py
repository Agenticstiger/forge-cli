# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--odps-lf-version``, ``--odps-bitol-version`` and ``--odcs-version`` on stage 3 and ``ship``.

``fluid generate artifacts`` writes the Linux Foundation ODPS (``opds``), Bitol's ODPS
(``odps-bitol``) and ODCS side by side. Each takes the version it is asked for and, asked for
none, writes the newest version the exporters support, which is the one change from before. A
version no exporter writes is a typed error with exit code 2 that names the ones it does, raised
before anything is cleared or written. ``fluid ship`` passes each option to its stage 3, and
stage 4 reads each document by the version it declares.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
import yaml

from fluid_build.cli import _standards_versions, build_parser
from fluid_build.cli._common import CLIError

pytestmark = pytest.mark.unit

_CONTRACT = Path(__file__).parent.parent.parent / "examples/01-hello-world/contract.fluid.yaml"


def _main(*argv: str) -> int:
    from fluid_build.cli import main

    return main(list(argv))


@pytest.fixture(autouse=True)
def _no_pinned_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ODPS_VERSION", "OPDS_VERSION", "ODPS_API_VERSION"):
        monkeypatch.delenv(name, raising=False)


def _emit(tmp_path: Path, *options: str, emit: str = "opds,odps-bitol,odcs") -> Path:
    out = tmp_path / "out"
    code = _main(
        "generate", "artifacts", str(_CONTRACT), "--out", str(out), "--emit", emit, *options
    )
    assert code == 0
    return out


def _documents(out: Path) -> Dict[str, List[Dict[str, Any]]]:
    def yaml_docs(pattern: str) -> List[Dict[str, Any]]:
        return [d for f in sorted(out.glob(pattern)) for d in yaml.safe_load_all(f.read_text())]

    return {
        "opds": [json.loads(f.read_text()) for f in sorted(out.glob("opds/*.opds.json"))],
        "bitol": yaml_docs("odps-bitol/*.odps.yaml"),
        "bitol-odcs": yaml_docs("odps-bitol/*.odcs.yaml"),
        "odcs": yaml_docs("odcs/*.yaml"),
    }


def test_the_three_options_are_on_stage_3_and_on_ship() -> None:
    parser = build_parser()
    for argv in (["generate", "artifacts", "bundle.tgz"], ["ship", "c.fluid.yaml"]):
        args = parser.parse_args(
            [
                *argv,
                "--odps-lf-version",
                "4.1",
                "--odps-bitol-version",
                "1.0.0",
                "--odcs-version",
                "3.1.0",
            ]
        )
        assert (args.odps_lf_version, args.odps_bitol_version, args.odcs_version) == (
            "4.1",
            "1.0.0",
            "3.1.0",
        )
        plain = parser.parse_args(argv)
        assert (plain.odps_lf_version, plain.odps_bitol_version, plain.odcs_version) == (
            None,
            None,
            None,
        )


def test_each_option_names_a_version_in_the_spelling_of_its_standard() -> None:
    args = argparse.Namespace(
        odps_lf_version="v4.2", odps_bitol_version="1.1.0", odcs_version="3.2.0"
    )
    standards = _standards_versions.requested(args)
    assert (standards.odps_lf, standards.odps_bitol, standards.odcs) == ("4.2", "v1.1.0", "v3.2.0")
    nothing = _standards_versions.requested(argparse.Namespace())
    assert (nothing.odps_lf, nothing.odps_bitol, nothing.odcs) == (None, None, None)


@pytest.mark.parametrize(
    ("attribute", "value", "event", "listed"),
    [
        ("odps_lf_version", "4.3", "odps_lf_version_unsupported", ("4.1", "4.2")),
        ("odps_bitol_version", "1.2.0", "odps_bitol_version_unsupported", ("1.0.0", "1.1.0")),
        ("odcs_version", "3.3.0", "odcs_version_unsupported", ("3.1.0", "3.2.0")),
    ],
)
def test_a_version_no_exporter_writes_is_a_typed_error_that_names_the_ones_it_does(
    attribute: str, value: str, event: str, listed: Any
) -> None:
    with pytest.raises(CLIError) as raised:
        _standards_versions.requested(argparse.Namespace(**{attribute: value}))
    assert raised.value.event == event and raised.value.exit_code == 2
    assert all(version in raised.value.context["message"] for version in listed)


def test_the_typed_errors_have_guidance() -> None:
    from fluid_build._error_catalog import _GUIDANCE

    for event in (
        "odps_lf_version_unsupported",
        "odps_bitol_version_unsupported",
        "odcs_version_unsupported",
    ):
        assert _GUIDANCE[event][0]


def test_stage_3_writes_the_newest_version_of_each_standard_by_default(tmp_path: Path) -> None:
    docs = _documents(_emit(tmp_path))
    assert {d["version"] for d in docs["opds"]} == {"4.2"}
    assert {d["apiVersion"] for d in docs["bitol"]} == {"v1.1.0"}
    assert {d["apiVersion"] for d in docs["bitol-odcs"]} == {"v3.2.0"}
    assert {d["apiVersion"] for d in docs["odcs"]} == {"v3.2.0"}
    assert docs["opds"][0]["schema"] == "https://opendataproducts.org/v4.2/schema/odps.json"
    contract = docs["opds"][0]["product"]["contract"]["default"]
    assert contract["type"] == "ODCS" and contract["contractVersion"] == "3.2.0"


def test_stage_3_writes_the_versions_it_is_asked_for(tmp_path: Path) -> None:
    out = _emit(
        tmp_path,
        "--odps-lf-version",
        "4.1",
        "--odps-bitol-version",
        "v1.0.0",
        "--odcs-version",
        "3.1.0",
    )
    docs = _documents(out)
    assert {d["version"] for d in docs["opds"]} == {"4.1"}
    assert "contract" not in docs["opds"][0]["product"]
    assert {d["apiVersion"] for d in docs["bitol"]} == {"v1.0.0"}
    assert "type" not in docs["bitol"][0]
    assert {d["apiVersion"] for d in docs["bitol-odcs"] + docs["odcs"]} == {"v3.1.0"}


def test_each_option_moves_its_own_standard_only(tmp_path: Path) -> None:
    docs = _documents(_emit(tmp_path, "--odcs-version", "3.1.0"))
    assert {d["version"] for d in docs["opds"]} == {"4.2"}
    assert docs["opds"][0]["product"]["contract"]["default"]["contractVersion"] == "3.1.0"
    assert {d["apiVersion"] for d in docs["bitol"]} == {"v1.1.0"}
    assert {d["apiVersion"] for d in docs["bitol-odcs"] + docs["odcs"]} == {"v3.1.0"}


def test_the_environment_pins_a_version_the_newest_does_not_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODPS_VERSION", "4.1")
    monkeypatch.setenv("ODPS_API_VERSION", "v1.0.0")
    docs = _documents(_emit(tmp_path))
    assert {d["version"] for d in docs["opds"]} == {"4.1"}
    assert {d["apiVersion"] for d in docs["bitol"]} == {"v1.0.0"}
    assert {d["apiVersion"] for d in docs["odcs"]} == {"v3.2.0"}


@pytest.mark.parametrize(
    "option",
    [("--odps-lf-version", "4.3"), ("--odps-bitol-version", "9"), ("--odcs-version", "9.9.9")],
)
def test_a_refused_version_writes_nothing(tmp_path: Path, option: Any) -> None:
    out = tmp_path / "out"
    code = _main("generate", "artifacts", str(_CONTRACT), "--out", str(out), *option)
    assert code == 2
    assert not out.exists()


@pytest.mark.parametrize("pinned", [(), ("--odps-lf-version", "4.1", "--odcs-version", "3.1.0")])
def test_stage_4_reads_each_document_by_the_version_it_declares(
    tmp_path: Path, pinned: Any
) -> None:
    out = _emit(tmp_path, *pinned)
    assert _main("validate-artifacts", str(out)) == 0


def test_stage_4_refuses_an_opds_document_that_breaks_the_schema_of_its_version(
    tmp_path: Path,
) -> None:
    out = _emit(tmp_path, emit="opds")
    path = next(out.glob("opds/*.opds.json"))
    doc = json.loads(path.read_text())
    del doc["product"]["dataAccess"]["default"]["outputPortType"]
    path.write_text(json.dumps(doc))
    from fluid_build.forge.core.artifact_validators import validate_opds

    issues = validate_opds("opds/x.opds.json", path.read_bytes())
    assert any(
        i.severity == "error" and i.code == "OPDS001" and "product.dataAccess" in i.message
        for i in issues
    )
    # The same document, read as the 4.1 it is not, has no such requirement.
    doc["version"] = "4.1"
    del doc["product"]["dataAccess"]["default"]["contract"]
    older = validate_opds("opds/x.opds.json", json.dumps(doc).encode())
    assert not [i for i in older if i.severity == "error"]


def test_ship_passes_each_option_to_stage_3_and_not_when_left_out(tmp_path: Path) -> None:
    from fluid_build.cli import _ship_stages as st

    parser = build_parser()
    ws = st.Workspace(tmp_path)
    asked = st.resolve_options(
        parser.parse_args(
            [
                "ship",
                "c.fluid.yaml",
                "--odps-lf-version",
                "4.1",
                "--odps-bitol-version",
                "v1.0.0",
                "--odcs-version",
                "3.1.0",
            ]
        ),
        "c.fluid.yaml",
        {},
    )
    argv = st.build_stage(3, asked, ws).argv or []
    for flag, value in (
        ("--odps-lf-version", "4.1"),
        ("--odps-bitol-version", "v1.0.0"),
        ("--odcs-version", "3.1.0"),
    ):
        assert argv[argv.index(flag) + 1] == value
    plain = st.resolve_options(parser.parse_args(["ship", "c.fluid.yaml"]), "c.fluid.yaml", {})
    plain_argv = st.build_stage(3, plain, ws).argv or []
    assert not {"--odps-lf-version", "--odps-bitol-version", "--odcs-version"} & set(plain_argv)


def test_ship_refuses_a_version_no_exporter_writes_before_any_stage(tmp_path: Path) -> None:
    from fluid_build.cli import _ship_stages as st

    args = build_parser().parse_args(["ship", "c.fluid.yaml", "--odps-lf-version", "4.3"])
    with pytest.raises(CLIError) as raised:
        st.resolve_options(args, "c.fluid.yaml", {})
    assert raised.value.event == "odps_lf_version_unsupported"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_option_is_no_choice(blank: str) -> None:
    args = argparse.Namespace(odps_lf_version=blank, odps_bitol_version=blank, odcs_version=blank)
    standards = _standards_versions.requested(args)
    assert (standards.odps_lf, standards.odps_bitol, standards.odcs) == (None, None, None)


def test_blank_options_write_the_newest_as_no_options_do(tmp_path: Path) -> None:
    docs = _documents(
        _emit(
            tmp_path,
            "--odps-lf-version",
            "",
            "--odps-bitol-version",
            "",
            "--odcs-version",
            "",
        )
    )
    assert {d["version"] for d in docs["opds"]} == {"4.2"}
    assert {d["apiVersion"] for d in docs["bitol"]} == {"v1.1.0"}
    assert {d["apiVersion"] for d in docs["bitol-odcs"] + docs["odcs"]} == {"v3.2.0"}


def _snapshot(out: Path) -> Dict[str, bytes]:
    return {str(p.relative_to(out)): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}


@pytest.mark.parametrize(
    ("variable", "value", "emit", "event"),
    [
        ("ODPS_VERSION", "9.9", "opds", "odps_lf_version_unsupported"),
        ("OPDS_VERSION", "4.3", "opds,odcs", "odps_lf_version_unsupported"),
        ("ODPS_API_VERSION", "v9.9.9", "odps-bitol", "odps_bitol_version_unsupported"),
    ],
)
def test_a_pin_no_exporter_writes_is_a_typed_error_that_leaves_the_earlier_run_as_it_was(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
    emit: str,
    event: str,
) -> None:
    out = _emit(tmp_path, emit=emit)
    before = _snapshot(out)
    monkeypatch.setenv(variable, value)

    with pytest.raises(CLIError) as raised:
        _standards_versions.requested(argparse.Namespace(emit=emit))
    assert raised.value.event == event and raised.value.exit_code == 2
    assert variable in raised.value.context["message"]

    code = _main("generate", "artifacts", str(_CONTRACT), "--out", str(out), "--emit", emit)
    assert code == 2
    assert _snapshot(out) == before


def test_a_pin_of_a_standard_the_run_does_not_write_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODPS_VERSION", "9.9")
    monkeypatch.setenv("ODPS_API_VERSION", "v9.9.9")
    docs = _documents(_emit(tmp_path, emit="odcs"))
    assert {d["apiVersion"] for d in docs["odcs"]} == {"v3.2.0"}


def test_a_blank_pin_is_no_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODPS_VERSION", "  ")
    monkeypatch.setenv("ODPS_API_VERSION", "")
    docs = _documents(_emit(tmp_path))
    assert {d["version"] for d in docs["opds"]} == {"4.2"}
    assert {d["apiVersion"] for d in docs["bitol"]} == {"v1.1.0"}


def _prepared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> Any:
    """What ``fluid ship`` settles before any stage runs, for a copy of the example contract."""
    from fluid_build.cli import ship

    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(_CONTRACT.read_text())
    args = build_parser().parse_args(["ship", "contract.fluid.yaml", *argv])
    return ship._prepare(args)


@pytest.mark.parametrize(
    ("variable", "argv", "event"),
    [
        ("ODPS_VERSION", (), "odps_lf_version_unsupported"),
        ("ODPS_VERSION", ("--emit", "opds,odcs"), "odps_lf_version_unsupported"),
        ("ODPS_API_VERSION", (), "odps_bitol_version_unsupported"),
        ("ODPS_API_VERSION", ("--emit", "odps-bitol"), "odps_bitol_version_unsupported"),
    ],
)
def test_ship_refuses_a_pin_no_exporter_writes_before_any_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    argv: Any,
    event: str,
) -> None:
    monkeypatch.setenv(variable, "9.9.9" if variable == "ODPS_API_VERSION" else "9.9")
    with pytest.raises(CLIError) as raised:
        _prepared(tmp_path, monkeypatch, *argv)
    assert raised.value.event == event and raised.value.exit_code == 2
    assert variable in raised.value.context["message"]


@pytest.mark.parametrize(
    ("argv", "variables"),
    [
        (("--emit", "odcs"), {}),
        ((), {"GENERATE_EMIT": "odcs"}),
        (("--no-generate-artifacts",), {}),
        (("--skip-stage", "3"), {}),
        (("--stage", "4"), {}),
        ((), {"RUN_STAGE_3_GENERATE_ARTIFACTS": "false"}),
    ],
)
def test_ship_reads_a_pin_only_when_stage_3_runs_and_writes_that_standard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: Any, variables: Dict[str, str]
) -> None:
    monkeypatch.setenv("ODPS_VERSION", "9.9")
    monkeypatch.setenv("ODPS_API_VERSION", "9.9.9")
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    opts, selected, _why, _directory = _prepared(tmp_path, monkeypatch, *argv)
    assert selected


def test_generate_standard_odps_v4_1_writes_4_1_whatever_the_pin_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODPS_VERSION", "4.2")
    out = tmp_path / "product.odps-v4.1.json"
    code = _main("generate", "standard", str(_CONTRACT), "--format", "odps-v4.1", "--out", str(out))
    assert code == 0
    doc = json.loads(out.read_text())
    assert doc["version"] == "4.1"
    assert "contract" not in doc["product"]


def _odps_validate(path: Path) -> "tuple[int, str]":
    """Exit code and report of ``fluid odps validate --spec odps-4.1`` for the file."""
    from fluid_build.cli import odps as odps_cli

    args = argparse.Namespace(file=str(path), spec="odps-4.1", version=None, full_schema=True)
    with (
        patch("fluid_build.cli.odps.console_error") as errors,
        patch("fluid_build.cli.odps.cprint") as printed,
    ):
        code = odps_cli.cmd_opds_validate(args, logging.getLogger(__name__))
    lines = [call.args[0] for call in errors.call_args_list + printed.call_args_list]
    return code, "\n".join(lines)


def test_odps_validate_reads_the_version_a_document_declares(tmp_path: Path) -> None:
    doc_path = next(_emit(tmp_path, emit="opds").glob("opds/*.opds.json"))
    code, report = _odps_validate(doc_path)
    assert code == 0
    assert "ODPS v4.2 file is valid" in report
    assert "https://opendataproducts.org/v4.2/schema/odps.json" in report

    doc = json.loads(doc_path.read_text())
    doc["product"]["dataAccess"]["default"]["format"] = "Parquet"
    doc["version"] = "4.1"
    doc_path.write_text(json.dumps(doc))
    code, report = _odps_validate(doc_path)
    assert code == 1
    assert "ODPS v4.1 validation failed" in report
