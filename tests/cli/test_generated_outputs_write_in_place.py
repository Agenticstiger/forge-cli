# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The files these commands write at a path the operator names land there, not where a link
leads: ``generate artifacts`` (its ``--out`` folder, cleared and made before its emitters run,
and ``MANIFEST.json``), ``forge data-model`` (the contract, its sidecars, and the DDL and
variant folders), ``mask --out``, ``contract apply-suggestion`` (``--out`` and the ``.bak``
backup), ``forge ai`` (the contract it writes or puts back) and the ODPS v4.1 provider's file.
A folder link below the working folder that leads outside it is refused before anything is
made, cleared or written (``util/own_files``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import fluid_build
from fluid_build.cli.core import FluidCLIError
from tests.cli.test_forge_writes_in_place import _kept, _link, garden  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"),
]

_HELLO = Path(fluid_build.__file__).parent / "templates" / "hello-world" / "contract.fluid.yaml"
_LOG = logging.getLogger("test")


def _refused(argv: list, capfd: pytest.CaptureFixture) -> None:
    """``fluid <argv>`` stops with the refusal: exit 1, and the message names the link."""
    from fluid_build.cli import main

    assert main(argv) == 1
    shown = capfd.readouterr()
    assert "symbolic link that leads outside" in shown.out + shown.err


# ── generate artifacts ─────────────────────────────────────────────────────


@pytest.mark.parametrize("out", ["exports/new/art", "exports"])
def test_artifacts_are_not_made_or_cleared_in_a_folder_a_link_leads_to(
    garden, out: str, capfd: pytest.CaptureFixture
) -> None:
    """Refused before the folder is made or an earlier run's output is cleared from it."""
    root, shed = garden
    shutil.copy(_HELLO, root / "contract.fluid.yaml")
    (shed / "odcs").mkdir()
    (shed / "odcs" / "notes.txt").write_text("seed list\n")
    _link(root, "exports", shed)

    _refused(["generate", "artifacts", "contract.fluid.yaml", "--out", out], capfd)

    assert sorted(os.listdir(shed)) == ["notes.txt", "odcs"]
    assert os.listdir(shed / "odcs") == ["notes.txt"]


def test_the_artifacts_manifest_is_not_written_in_a_folder_a_link_leads_to(
    garden, capfd: pytest.CaptureFixture
) -> None:
    root, shed = garden
    shutil.copy(_HELLO, root / "contract.fluid.yaml")
    _link(root, "exports", shed)
    argv = ["generate", "artifacts", "contract.fluid.yaml", "--out", "art", "--emit", "odcs"]

    _refused([*argv, "--manifest", "exports/MANIFEST.json"], capfd)

    _kept(shed)
    assert not (root / "art").exists()


def test_the_artifacts_manifest_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli import main

    root, shed = garden
    shutil.copy(_HELLO, root / "contract.fluid.yaml")
    manifest = _link(root, "art/MANIFEST.json", shed / "notes.txt")

    assert (
        main(["generate", "artifacts", "contract.fluid.yaml", "--out", "art", "--emit", "odcs"])
        == 0
    )

    _kept(shed)
    assert not manifest.is_symlink() and "files" in json.loads(manifest.read_text())


# ── forge data-model ───────────────────────────────────────────────────────

_INTENT = """
data_product:
  name: garden_harvests
  domain: garden
  description: "Garden harvests per bed"
  owner: beds@example.com
grain:
  entity: harvest_line
  description: "One row per harvest"
dimensions:
  entities: [bed, plant, date]
  attributes: [bed_name, plant_name, day]
metrics:
  - name: weight
    description: "Weight per harvest"
"""


def _data_model(root: Path, out: str, *extra: str) -> int:
    from fluid_build.cli import main

    (root / "intent.yaml").write_text(_INTENT, encoding="utf-8")
    argv = ["forge", "data-model", "from-intent", "intent.yaml", "--output", out]
    return main([*argv, "--technique", "dimensional", "--quiet", *extra])


@pytest.mark.parametrize("name", ["out.yaml", "out.yaml.model.json", "out.yaml.model.md"])
def test_a_data_model_file_is_not_written_at_a_link(garden, name: str) -> None:
    root, shed = garden
    written = _link(root, name, shed / "notes.txt")

    for extra in ((), ("--force",)):
        assert _data_model(root, "out.yaml", *extra) == 1

        _kept(shed)
        assert written.is_symlink()
        assert [p for p in os.listdir(root) if p.startswith("out.yaml")] == [name]


@pytest.mark.parametrize("flag", ["--output", "--emit-ddl-dir"])
def test_a_data_model_is_not_written_in_a_folder_a_link_leads_to(
    garden, flag: str, capfd: pytest.CaptureFixture
) -> None:
    """Refused before its first file: no contract is left without its sidecars or DDL."""
    root, shed = garden
    _link(root, "exports", shed)
    out, extra = ("exports/out.yaml", ()) if flag == "--output" else ("out.yaml", (flag, "exports"))

    assert _data_model(root, out, *extra) == 1

    shown = capfd.readouterr()
    assert "symbolic link that leads outside" in shown.out + shown.err
    _kept(shed)
    assert not [p for p in os.listdir(root) if p.startswith("out.yaml")]


# ── mask --out ─────────────────────────────────────────────────────────────


def test_mask_records_are_not_written_in_a_folder_a_link_leads_to(
    tmp_path_factory, monkeypatch, capfd: pytest.CaptureFixture
) -> None:
    pytest.importorskip("duckdb")
    from tests.cli import test_mask_cmd

    root = tmp_path_factory.mktemp("garden")
    shed = tmp_path_factory.mktemp("shed")
    monkeypatch.chdir(root)
    (root / "contract.fluid.yaml").write_text(
        yaml.safe_dump(test_mask_cmd._world.contract()), "utf-8"
    )
    test_mask_cmd._records(root / "records", None)
    (root / "masked").symlink_to(shed)

    _refused(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked/beds"], capfd)

    assert os.listdir(shed) == []


# ── contract apply-suggestion ──────────────────────────────────────────────


def _apply(root: Path, out: str | None) -> int:
    from fluid_build.cli._forge_ai_guardrails import (
        FieldSuggestion,
        Suggestion,
        write_suggestion_file,
    )
    from fluid_build.cli.contract import _run_apply_suggestion
    from tests.cli.test_contract_apply_suggestion_cli import _draft_contract

    (root / "x.fluid.yaml").write_text(yaml.safe_dump(_draft_contract()), encoding="utf-8")
    suggestion = Suggestion(
        contract_id="bronze.x",
        fields=[FieldSuggestion(path="metadata.description", value="beds", provenance="ai")],
    )
    write_suggestion_file(suggestion, root / "x.suggested.json")
    args = SimpleNamespace(
        suggestion="x.suggested.json", target="x.fluid.yaml", accept_provenance=None, out=out
    )
    return _run_apply_suggestion(args, _LOG)


def test_apply_suggestion_edits_the_contract_a_link_inside_the_project_leads_to(garden) -> None:
    from fluid_build.cli.contract import _run_apply_suggestion

    root, _ = garden
    assert _apply(root, out=None) == 0  # writes x.fluid.yaml and the suggestion
    real = root / "products" / "x.fluid.yaml"
    real.parent.mkdir()
    shutil.move(root / "x.fluid.yaml", real)
    os.remove(root / "x.fluid.yaml.bak")
    link = _link(root, "x.fluid.yaml", real)
    args = SimpleNamespace(
        suggestion="x.suggested.json", target="x.fluid.yaml", accept_provenance=None, out=None
    )

    assert _run_apply_suggestion(args, _LOG) == 0

    assert link.is_symlink() and "beds" in real.read_text()
    assert (root / "products" / "x.fluid.yaml.bak").is_file()


def test_apply_suggestion_refuses_a_contract_in_a_folder_a_link_takes_outside(garden) -> None:
    from fluid_build.cli.contract import _run_apply_suggestion

    root, shed = garden
    assert _apply(root, out=None) == 0
    shutil.copy(root / "x.fluid.yaml", shed / "x.fluid.yaml")
    _link(root, "exports", shed)
    args = SimpleNamespace(
        suggestion="x.suggested.json",
        target="exports/x.fluid.yaml",
        accept_provenance=None,
        out=None,
    )

    with pytest.raises(FluidCLIError) as refused:
        _run_apply_suggestion(args, _LOG)

    assert refused.value.event == "output_path_leads_outside"
    assert sorted(os.listdir(shed)) == ["notes.txt", "x.fluid.yaml"]


@pytest.mark.parametrize("name", ["x.fluid.yaml.bak", "merged.fluid.yaml"])
def test_apply_suggestion_replaces_a_link_at_the_files_it_writes(garden, name: str) -> None:
    root, shed = garden
    written = _link(root, name, shed / "notes.txt")

    assert _apply(root, out="merged.fluid.yaml" if name.startswith("merged") else None) == 0

    _kept(shed)
    assert not written.is_symlink() and "bronze.x" in written.read_text()


# ── forge ai ───────────────────────────────────────────────────────────────


def test_forge_ai_refuses_a_target_folder_a_link_takes_outside(garden) -> None:
    from fluid_build.cli.forge_ai import build_request

    root, shed = garden
    _link(root, "exports", shed)

    with pytest.raises(FluidCLIError) as refused:
        build_request(SimpleNamespace(target_dir="exports/beds", refine=None, context=None))

    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)


def _refine(path: str) -> Path:
    from fluid_build.cli.forge_ai import build_request

    return build_request(SimpleNamespace(refine=path, target_dir=None, context=None)).contract_path


def test_forge_ai_refines_the_contract_a_link_inside_the_project_leads_to(garden) -> None:
    root, _ = garden
    real = root / "products" / "beds" / "contract.fluid.yaml"
    real.parent.mkdir(parents=True)
    shutil.copy(_HELLO, real)
    _link(root, "contracts/beds.fluid.yaml", real)

    assert _refine("contracts/beds.fluid.yaml") == Path(os.path.realpath(real))


def test_forge_ai_refuses_a_contract_a_link_takes_outside(garden) -> None:
    root, shed = garden
    _link(root, "contract.fluid.yaml", shed / "notes.txt")

    with pytest.raises(FluidCLIError) as refused:
        _refine("contract.fluid.yaml")

    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)


def test_forge_writes_no_contract_folder_a_link_takes_outside(garden) -> None:
    from fluid_build.cli.forge_contract_factory import create_and_validate_contract

    root, shed = garden
    _link(root, "exports", shed)

    with pytest.raises(FluidCLIError) as refused:
        create_and_validate_contract({"id": "garden.beds"}, Path("exports/beds"), _LOG)

    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)


def test_forge_ai_puts_a_contract_back_without_following_a_link(garden) -> None:
    from fluid_build.cli.forge_ai import _restore

    root, shed = garden
    contract = _link(root, "contract.fluid.yaml", shed / "notes.txt")

    _restore(contract, b"id: garden.beds\n")

    _kept(shed)
    assert not contract.is_symlink() and contract.read_bytes() == b"id: garden.beds\n"


# ── the ODPS v4.1 provider's file ──────────────────────────────────────────


def test_the_odps_v4_file_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.providers.opds.opds import OdpsProvider

    root, shed = garden
    written = _link(root, "beds.opds.json", shed / "notes.txt")

    OdpsProvider()._write_opds_file({"status": "success", "count": 0}, Path("beds.opds.json"))

    _kept(shed)
    assert not written.is_symlink() and json.loads(written.read_text())["count"] == 0
    assert re.search(r'\n  "count": 0', written.read_text())
