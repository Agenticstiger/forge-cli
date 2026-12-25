# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Text written straight to a stream masks registered values and ``key=value`` secrets.

Covers the error lines of ``fluid bundle`` and ``fluid split``, the plan lines of
``fluid ship --explain``, the refine diff of the preview panel, and the ``click.echo`` error
lines of the ODCS and ODPS commands. The exception object keeps its raw text; only the line
written to the stream is masked, and a line with nothing to mask is written as it was.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret
URL_VALUE = "Hunter2value9"  # pragma: allowlist secret
TEXT = (
    f"backend said {HELD} password={KEYED_VALUE} "  # pragma: allowlist secret
    f"postgres://svc:{URL_VALUE}@db.example.net/app"  # pragma: allowlist secret
)
CLEAN = "backend said the table orders is missing (code 42)"


@pytest.fixture(autouse=True)
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _assert_masked(text: str) -> None:
    assert HELD not in text, text
    assert KEYED_VALUE not in text, text
    assert "REDACTED" in text, text


# ---------------------------------------------------------------------------
# fluid bundle
# ---------------------------------------------------------------------------

CONTRACT = "fluidVersion: 0.7.1\nkind: DataProduct\nid: example.orders\nname: orders\n"


def _bundle_args(tmp_path: Path, **over) -> argparse.Namespace:
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(CONTRACT, encoding="utf-8")
    values = dict(
        contract=str(contract),
        out=str(tmp_path / "out.fluid.bundle.tgz"),
        env=None,
        format="tgz",
        sign=False,
        sign_key=None,
        attest=False,
        verbose=False,
    )
    values.update(over)
    return argparse.Namespace(**values)


def _run_bundle(args: argparse.Namespace) -> int:
    from fluid_build.cli import bundle

    return bundle.run(args, logging.getLogger("test.bundle"))


def test_bundle_compile_failure_line_is_masked(tmp_path, monkeypatch, capsys):
    import fluid_build.loader as loader

    def boom(*_a, **_k):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(loader, "_parse_file", boom)

    code = _run_bundle(_bundle_args(tmp_path, format="yaml", out="-"))

    err = capsys.readouterr().err
    assert code == 1
    assert "Compilation failed:" in err
    _assert_masked(err)


@pytest.mark.parametrize(
    ("exc", "lead", "code"),
    [
        (FileNotFoundError, "File not found:", 2),
        (None, "$ref resolution error:", 2),
    ],
    ids=["file not found", "ref resolution"],
)
def test_bundle_compile_error_lines_are_masked(tmp_path, monkeypatch, capsys, exc, lead, code):
    import fluid_build.loader as loader

    raised = exc or loader.RefResolutionError

    def boom(*_a, **_k):
        raise raised(TEXT)

    monkeypatch.setattr(loader, "_parse_file", boom)

    assert _run_bundle(_bundle_args(tmp_path, format="yaml", out="-")) == code

    err = capsys.readouterr().err
    assert lead in err
    _assert_masked(err)


def test_bundle_spells_a_control_character_of_the_contract(tmp_path, capsys):
    from fluid_build.cli import main

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(
        'fluidVersion: "0.7.7"\nid: garden.beds\nbuilds:\n  $ref: "./a\\e[2J[/].yaml"\n'
    )
    assert main(["bundle", str(contract), "--out", str(tmp_path / "out")]) == 2
    shown = capsys.readouterr()
    assert "\\x1b[2J[/].yaml" in shown.err
    assert "\x1b[2J" not in shown.out + shown.err


@pytest.mark.parametrize("raised", [FileNotFoundError, ValueError])
def test_split_spells_a_control_character_of_an_error(tmp_path, monkeypatch, capsys, raised):
    from fluid_build.cli import main, split

    def boom(_path):
        raise raised("beds \x1b[2J[/]")

    monkeypatch.setattr(split, "_load_contract", boom)
    assert main(["split", str(tmp_path / "contract.fluid.yaml")]) != 0
    shown = capsys.readouterr()
    assert "beds \\x1b[2J[/]" in shown.err
    assert "\x1b[2J" not in shown.out + shown.err


def test_bundle_tgz_failure_line_is_masked(tmp_path, monkeypatch, capsys):
    import fluid_build.forge.core.bundle as core_bundle

    def boom(*_a, **_k):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(core_bundle, "build_bundle_tgz", boom)

    assert _run_bundle(_bundle_args(tmp_path)) == 1

    err = capsys.readouterr().err
    assert "Bundle tgz build failed:" in err
    _assert_masked(err)


def test_bundle_dbt_project_failure_line_is_masked(tmp_path, monkeypatch, capsys):
    from fluid_build.build_runners.dbt import project_files
    from fluid_build.cli import bundle

    def boom(*_a, **_k):
        raise project_files.DbtProjectFilesError(TEXT)

    monkeypatch.setattr(project_files, "collect_bundle_projects", boom)

    assert bundle._dbt_projects({"id": "example.orders"}, tmp_path / "c.yaml") is None

    _assert_masked(capsys.readouterr().err)


def _signed_run(tmp_path, monkeypatch, sign_bundle):
    from fluid_build.cli import _signing

    monkeypatch.setattr(_signing, "cosign_available", lambda: True)
    monkeypatch.setattr(_signing, "sign_bundle", sign_bundle)
    return _run_bundle(_bundle_args(tmp_path, sign=True))


def test_bundle_signing_exception_line_is_masked(tmp_path, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError(TEXT)

    assert _signed_run(tmp_path, monkeypatch, boom) == 1

    err = capsys.readouterr().err
    assert "Cosign signing raised:" in err
    _assert_masked(err)


def test_bundle_cosign_stderr_last_line_is_masked(tmp_path, monkeypatch, capsys):
    def failed(*_a, **_k):
        return {"exit_code": 3, "stderr_tail": f"warning: slow\nerror: {TEXT}\n"}

    assert _signed_run(tmp_path, monkeypatch, failed) == 1

    err = capsys.readouterr().err
    assert "cosign sign-blob exit 3:" in err
    _assert_masked(err)


def test_bundle_attestation_failure_line_is_masked(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import _attestation

    def boom(*_a, **_k):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(_attestation, "write_attestation", boom)

    assert _run_bundle(_bundle_args(tmp_path, attest=True)) == 1

    err = capsys.readouterr().err
    assert "Attestation write failed:" in err
    _assert_masked(err)


def test_bundle_clean_failure_line_is_unchanged(tmp_path, monkeypatch, capsys):
    import fluid_build.forge.core.bundle as core_bundle

    def boom(*_a, **_k):
        raise RuntimeError(CLEAN)

    monkeypatch.setattr(core_bundle, "build_bundle_tgz", boom)

    _run_bundle(_bundle_args(tmp_path))

    assert f"❌ Bundle tgz build failed: {CLEAN}\n" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# fluid split
# ---------------------------------------------------------------------------


def _split_args(tmp_path: Path, **over) -> argparse.Namespace:
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(CONTRACT + "description: " + "orders for the example shop " * 40 + "\n")
    values = dict(contract=str(contract), dry_run=False, out=None, parts="description")
    values.update(over)
    return argparse.Namespace(**values)


def _run_split(args: argparse.Namespace) -> int:
    from fluid_build.cli import split

    return split.run(args, logging.getLogger("test.split"))


def test_split_load_failure_line_is_masked(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import split

    def boom(_path):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(split, "_load_contract", boom)

    assert _run_split(_split_args(tmp_path)) == 1

    err = capsys.readouterr().err
    assert "Failed to load contract:" in err
    _assert_masked(err)


def test_split_missing_file_line_is_masked(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import split

    def boom(_path):
        raise FileNotFoundError(TEXT)

    monkeypatch.setattr(split, "_load_contract", boom)

    assert _run_split(_split_args(tmp_path)) == 2

    _assert_masked(capsys.readouterr().err)


def test_split_parts_error_line_is_masked(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import forge_contract_fragments as fragments

    def boom(_text):
        raise ValueError(TEXT)

    monkeypatch.setattr(fragments, "parse_parts", boom)

    assert _run_split(_split_args(tmp_path)) == 1

    _assert_masked(capsys.readouterr().err)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "real run"])
def test_split_not_written_line_is_masked(tmp_path, monkeypatch, capsys, dry_run):
    from fluid_build.cli import split

    monkeypatch.setattr(split, "_composed", lambda _path: ({}, TEXT))

    assert _run_split(_split_args(tmp_path, dry_run=dry_run)) == 1

    err = capsys.readouterr().err
    assert "Split not written:" in err
    _assert_masked(err)


def test_split_write_problem_line_is_masked(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import split

    monkeypatch.setattr(split, "_write_checked", lambda *_a, **_k: TEXT)

    assert _run_split(_split_args(tmp_path)) == 1

    _assert_masked(capsys.readouterr().err)


def test_split_clean_problem_line_is_unchanged(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import split

    monkeypatch.setattr(split, "_composed", lambda _path: ({}, CLEAN))

    _run_split(_split_args(tmp_path))

    assert f"❌ Split not written: {CLEAN}\n" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# fluid ship --explain
# ---------------------------------------------------------------------------


def test_ship_explain_line_is_masked(capsys):
    from fluid_build.cli import ship

    ship._out(f"warning: a real run would stop: {TEXT}")

    _assert_masked(capsys.readouterr().out)


def test_ship_explain_clean_line_is_unchanged(capsys):
    from fluid_build.cli import ship

    ship._out("stage 3 run      fluid generate-artifacts contract.fluid.yaml --env dev")

    assert capsys.readouterr().out == (
        "stage 3 run      fluid generate-artifacts contract.fluid.yaml --env dev\n"
    )


# ---------------------------------------------------------------------------
# preview panel
# ---------------------------------------------------------------------------


def _panel(assumption: str):
    from fluid_build.cli._preview_panel import PreviewPanel

    panel = PreviewPanel(run_id="run-1", target_dir=Path("runs/run-1"))
    panel.add_assumption(assumption)
    return panel


def test_panel_assumptions_are_masked_in_plain_text(monkeypatch, capsys):
    from fluid_build.cli import _preview_panel

    monkeypatch.setitem(__import__("sys").modules, "rich.console", None)

    _preview_panel.render(_panel(TEXT))

    _assert_masked(capsys.readouterr().out)


def test_panel_assumptions_are_masked_in_rich_output(capsys):
    from fluid_build.cli import _preview_panel

    _preview_panel.render(_panel(TEXT))

    _assert_masked(capsys.readouterr().out)


def test_panel_clean_assumption_is_unchanged(capsys):
    from fluid_build.cli import _preview_panel

    _preview_panel.render(_panel(CLEAN))

    assert CLEAN in capsys.readouterr().out


class _Report:
    total = 1
    has_breaking = True
    breaking = [1]
    non_breaking: list = []
    info: list = []


@pytest.fixture
def diff_body(monkeypatch):
    from fluid_build.api import changelog

    def set_body(body: str) -> None:
        monkeypatch.setattr(changelog, "compare_contracts", lambda *_a, **_k: _Report())
        monkeypatch.setattr(changelog, "render_text", lambda _report: body)

    return set_body


def test_refine_diff_body_is_masked_in_plain_text(diff_body, capsys):
    from fluid_build.cli import _preview_panel

    diff_body(f"column note changed: {TEXT}")

    assert _preview_panel.render_refine_diff({"a": 1}, {"a": 2}) is True

    _assert_masked(capsys.readouterr().out)


def test_refine_diff_body_is_masked_in_the_panel(diff_body, capsys):
    from rich.console import Console

    from fluid_build.cli import _preview_panel

    diff_body(f"column note changed: {TEXT}")
    console = Console(width=200, force_terminal=False)

    assert _preview_panel.render_refine_diff({"a": 1}, {"a": 2}, console=console) is True

    _assert_masked(capsys.readouterr().out)


def test_refine_diff_clean_body_is_unchanged(diff_body, capsys):
    from fluid_build.cli import _preview_panel

    diff_body("column amount type changed: INT to BIGINT")

    _preview_panel.render_refine_diff({"a": 1}, {"a": 2})

    assert "column amount type changed: INT to BIGINT\n" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# fluid odcs and fluid odps (click commands)
# ---------------------------------------------------------------------------


def _invoke(command, args):
    from click.testing import CliRunner

    result = CliRunner().invoke(command, args)
    return result.output


def test_odcs_export_error_line_is_masked(tmp_path, monkeypatch):
    from fluid_build.cli import odcs

    contract = tmp_path / "c.yaml"
    contract.write_text(CONTRACT, encoding="utf-8")

    def boom(_path):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(odcs, "load_contract", boom)

    output = _invoke(odcs.export_command, [str(contract)])

    assert "Export failed:" in output
    _assert_masked(output)


def test_odcs_import_error_line_is_masked(tmp_path, monkeypatch):
    from fluid_build.cli import odcs

    source = tmp_path / "c.odcs.yaml"
    source.write_text("a: 1\n", encoding="utf-8")

    def boom(self, _path):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(odcs.OdcsProvider, "import_contract", boom)

    output = _invoke(odcs.import_command, [str(source)])

    assert "Import failed:" in output
    _assert_masked(output)


def test_odcs_validate_error_line_is_masked(tmp_path, monkeypatch):
    from fluid_build.cli import _common, odcs

    source = tmp_path / "c.odcs.yaml"
    source.write_text("a: 1\n", encoding="utf-8")

    def boom(_path):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(_common, "load_yaml_json", boom)

    output = _invoke(odcs.validate_command, [str(source)])

    assert "Validation failed:" in output
    _assert_masked(output)


def test_odps_export_error_line_is_masked(tmp_path, monkeypatch):
    from fluid_build.cli import odps_standard

    contract = tmp_path / "c.yaml"
    contract.write_text(CONTRACT, encoding="utf-8")

    def boom(_path):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(odps_standard, "load_contract", boom)

    output = _invoke(odps_standard.export_command, [str(contract)])

    assert "Export failed:" in output
    _assert_masked(output)


def test_odps_validate_error_line_is_masked(tmp_path, monkeypatch):
    from fluid_build.cli import odps_standard
    from fluid_build.util import safe_yaml

    source = tmp_path / "p.odps.yaml"
    source.write_text("a: 1\n", encoding="utf-8")

    def boom(_stream):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(safe_yaml, "load_yaml_safe", boom)

    output = _invoke(odps_standard.validate_command, [str(source)])

    assert "Validation failed:" in output
    _assert_masked(output)


def test_odcs_clean_error_line_is_unchanged(tmp_path, monkeypatch):
    from fluid_build.cli import odcs

    contract = tmp_path / "c.yaml"
    contract.write_text(CONTRACT, encoding="utf-8")

    def boom(_path):
        raise RuntimeError(CLEAN)

    monkeypatch.setattr(odcs, "load_contract", boom)

    assert f"✗ Export failed: {CLEAN}\n" in _invoke(odcs.export_command, [str(contract)])
