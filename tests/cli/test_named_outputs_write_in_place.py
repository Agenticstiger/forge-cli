# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""More files a command writes at a path the operator names land there, not where a link leads.

The ``--output`` of ``market`` and of a blueprint it instantiates, the contract ``odcs import``
writes, the document ``odcs export`` writes, the ``--report`` of ``odcs validate``, the
documents ``odps export`` (``--out`` and ``--out-dir``) and ``odps-bitol export`` write and the
contract ``odps import`` writes, the ``--out`` of ``verify``, the files ``generate dbt-tests`` writes (the tests, their
macros, ``packages.yml`` and the coverage report) and the contract ``split`` rewrites: each is
called with a symbolic link at its name, or at a folder on the way, and the file the link leads
to must be left as it was (``util/own_files``).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Tuple
from unittest.mock import MagicMock, patch

import pytest
import yaml

import fluid_build
from fluid_build.cli._errors import FluidUserError
from fluid_build.cli.core import FluidCLIError
from tests.cli.test_forge_writes_in_place import _kept, _link, garden  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"),
]

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_HELLO = Path(fluid_build.__file__).parent / "templates" / "hello-world" / "contract.fluid.yaml"
_LOG = logging.getLogger("test")


@pytest.fixture
def beds(garden):
    """The garden, with a FLUID contract, an ODCS contract and an ODPS product to work on."""
    root, shed = garden
    shutil.copy(_HELLO, root / "contract.fluid.yaml")
    shutil.copy(_FIXTURES / "odcs" / "contract-minimal.yaml", root / "odcs.yaml")
    shutil.copytree(_FIXTURES / "odps" / "product-bitol", root / "bitol")
    return root, shed


def _cli(*argv: str) -> Callable[[str], int]:
    """A writer that runs ``fluid <argv>``, ``{out}`` standing for the path it is given."""

    def write(path: str) -> int:
        from fluid_build.cli import main

        return main([part.format(out=path) for part in argv])

    return write


def _market(path: str) -> int:
    from fluid_build.cli.market import generate_output

    return generate_output([], SimpleNamespace(format="json", output=path), None, _LOG)


def _blueprint(path: str, force: bool = False) -> int:
    from fluid_build.cli import marketplace

    args = SimpleNamespace(
        blueprint_id="fluid.starter",
        params=json.dumps({"product_name": "Beds", "domain": "garden"}),
        interactive=False,
        output=path,
        submit=False,
        force=force,
    )
    with patch.object(marketplace, "console", MagicMock()):
        return marketplace.instantiate_blueprint(args, _LOG, None)


def _odcs_import(path: str, force: bool = False) -> int:
    from fluid_build.cli.odcs import _run_odcs_import

    return _run_odcs_import(
        SimpleNamespace(odcs_file="odcs.yaml", output=path, format="yaml", force=force)
    )


def _odcs_report(path: str) -> int:
    from fluid_build.cli.odcs import _write_validate_report

    _write_validate_report(SimpleNamespace(report=path), {"ok": True})
    return 0


#: Each writer, and a text the file it writes holds.
_WRITERS: Dict[str, Tuple[Callable[[str], int], str]] = {
    "market": (_market, "[]"),
    "market-blueprint": (_blueprint, '"id": "garden.beds"'),
    "odcs-import": (_odcs_import, "id: minimal.contract"),
    "odcs-export": (
        _cli("odcs", "export", "contract.fluid.yaml", "-o", "{out}"),
        "kind: DataContract",
    ),
    "odcs-validate-report": (_odcs_report, '"ok": true'),
    "odps-export-bitol": (
        _cli("odps", "export", "contract.fluid.yaml", "--spec", "bitol-1.0.0", "--out", "{out}"),
        "id: tutorial.hello_world_v1",
    ),
    "odps-export-4.1": (
        _cli("odps", "export", "contract.fluid.yaml", "--spec", "odps-4.1", "--out", "{out}"),
        '"version": "4.1"',
    ),
    "odps-bitol-export": (
        _cli("odps-bitol", "export", "contract.fluid.yaml", "-o", "{out}"),
        "id: tutorial.hello_world_v1",
    ),
    "odps-import": (
        _cli("odps", "import", "bitol/commerce.orders-product.odps.yaml", "--out", "{out}"),
        "id: commerce.orders-product",
    ),
    "verify": (
        _cli("verify", "contract.fluid.yaml", "--out", "{out}"),
        '"tutorial.hello_world_v1"',
    ),
}


#: The writers of a contract: they write over no file that holds something else, nor at a link
#: (``cli/_existing_files``), and each of them with ``--force``.
_CONTRACTS: Dict[str, Callable[[str], int]] = {
    "market-blueprint": lambda path: _blueprint(path, force=True),
    "odcs-import": lambda path: _odcs_import(path, force=True),
    "odps-import": _cli(
        "odps",
        "import",
        "bitol/commerce.orders-product.odps.yaml",
        "--out",
        "{out}",
        "--force",
    ),
}


def _refused_outside(write: Callable[[str], int], path: str, capfd: pytest.CaptureFixture) -> None:
    """``write`` stops with ``output_path_leads_outside``: raised, or shown with exit 1."""
    try:
        rc = write(path)
    except FluidCLIError as refused:
        assert refused.event == "output_path_leads_outside"
        return
    shown = capfd.readouterr()
    assert rc == 1
    assert "symbolic link that leads outside" in shown.out + shown.err


@pytest.mark.parametrize("writer", sorted(set(_WRITERS) - set(_CONTRACTS)))
def test_a_named_output_replaces_a_link_at_its_name(beds, writer: str) -> None:
    root, shed = beds
    write, holds = _WRITERS[writer]
    out = _link(root, "out.txt", shed / "notes.txt")

    write("out.txt")

    _kept(shed)
    assert not out.is_symlink() and holds in out.read_text()


@pytest.mark.parametrize("writer", sorted(_CONTRACTS))
def test_a_contract_is_not_written_at_a_link(beds, writer: str) -> None:
    root, shed = beds
    out = _link(root, "out.txt", shed / "notes.txt")

    for write in (_WRITERS[writer][0], _CONTRACTS[writer]):
        try:
            assert write("out.txt") == 1
        except FluidUserError as refused:
            assert "is a link: name the file it leads to" in refused.fix
        _kept(shed)
        assert out.is_symlink()


@pytest.mark.parametrize("writer", sorted(_WRITERS))
def test_a_named_output_is_not_written_in_a_folder_a_link_leads_to(
    beds, writer: str, capfd: pytest.CaptureFixture
) -> None:
    root, shed = beds
    _link(root, "exports", shed)

    _refused_outside(_WRITERS[writer][0], "exports/out.txt", capfd)

    _kept(shed)


@pytest.mark.parametrize("writer", sorted(_WRITERS))
def test_a_named_output_is_written_in_place_over_an_existing_one(beds, writer: str) -> None:
    """An existing file keeps its file, as when it was opened by name: a folder a program may
    not write to, or a single file mounted into a container, still takes it."""
    root, _ = beds
    out = root / "out.txt"
    out.write_text("an earlier run\n")
    before = out.stat().st_ino

    _CONTRACTS.get(writer, _WRITERS[writer][0])("out.txt")

    assert out.stat().st_ino == before and _WRITERS[writer][1] in out.read_text()


def test_the_market_output_writes_what_it_wrote_by_name(beds) -> None:
    from fluid_build.cli._market_render import format_json_output

    root, _ = beds
    assert _market("results.json") == 0
    assert (root / "results.json").read_text() == format_json_output([])


# ── odps export --out-dir ──────────────────────────────────────────────────


def test_an_odps_bundle_is_not_written_in_a_folder_a_link_leads_to(
    beds, capfd: pytest.CaptureFixture
) -> None:
    root, shed = beds
    _link(root, "exports", shed)
    write = _cli(
        "odps", "export", "contract.fluid.yaml", "--spec", "bitol-1.0.0", "--out-dir", "{out}"
    )

    _refused_outside(write, "exports/bundle", capfd)

    _kept(shed)


def test_an_odps_bundle_is_written_in_a_folder_a_link_inside_the_project_leads_to(beds) -> None:
    root, _ = beds
    (root / "build").mkdir()
    _link(root, "exports", root / "build")

    assert (
        _cli(
            "odps", "export", "contract.fluid.yaml", "--spec", "bitol-1.0.0", "--out-dir", "{out}"
        )("exports/bundle")
        == 0
    )

    written = sorted(os.listdir(root / "build" / "bundle"))
    assert written == [
        "tutorial.hello_world_v1.hello_message.odcs.yaml",
        "tutorial.hello_world_v1.odps.yaml",
    ]


# ── generate dbt-tests ─────────────────────────────────────────────────────

_FRESH = {"id": "fresh", "type": "freshness", "selector": "planted_at", "window": "PT6H"}
_KEY = {"id": "bed_row_unique", "type": "uniqueness", "selector": "bed, row"}


def _dbt_contract(root: Path) -> str:
    """A contract whose tests need the ``fluid_rule`` and ``fluid_unique_combination`` macros
    and a package (``packages.yml``)."""
    from tests.data_rules.test_compile import _billing

    contract = _billing()
    expose = contract["exposes"][0]
    expose["contract"]["schema"] += [
        {"name": "planted_at", "type": "timestamp"},
        {"name": "bed", "type": "string"},
        {"name": "row", "type": "string"},
    ]
    expose["contract"]["dq"] = {"rules": [dict(_FRESH), dict(_KEY)]}
    path = root / "beds.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return str(path)


def _dbt(root: Path, out: str = "models/schema.yml", contract: Any = None, **extra: Any) -> int:
    from fluid_build.cli.generate_dbt_tests import run

    if contract is not None:
        (root / "plain.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    args = SimpleNamespace(
        contract=str(root / "plain.fluid.yaml") if contract is not None else _dbt_contract(root),
        out=out,
        env=None,
        dbt_tests_key="data_tests",
        macros_dir=extra.pop("macros_dir", "macros"),
        **extra,
    )
    return run(args, _LOG)


#: Each file ``generate dbt-tests`` writes, by the name it writes it at, and a text it holds.
_DBT_FILES = {
    "models/schema.yml": "# managed-by: fluid",
    "macros/fluid/fluid_rule.sql": "fluid_rule",
    "macros/fluid/fluid_unique_combination.sql": "fluid_unique_combination",
    "models/packages.yml": "dbt-labs/dbt_utils",
    "coverage.json": '"id": "gross_from_net"',
}


@pytest.mark.parametrize("name", sorted(_DBT_FILES))
def test_a_dbt_tests_file_replaces_a_link_at_its_name(garden, name: str) -> None:
    """A link to a file not made yet: the old check of a file fluid does not manage looked
    where the link leads, found nothing there, and the write made that file."""
    root, shed = garden
    written = _link(root, name, shed / "new.txt")

    assert _dbt(root, coverage_out="coverage.json") == 0

    _kept(shed)
    assert not written.is_symlink() and _DBT_FILES[name] in written.read_text()


@pytest.mark.parametrize("folder", ["models", "macros", "reports"])
def test_dbt_tests_files_are_not_written_in_a_folder_a_link_leads_to(garden, folder: str) -> None:
    """Refused before the first file is written: no tests are left without their macros."""
    root, shed = garden
    _link(root, folder, shed)

    with pytest.raises(FluidCLIError) as refused:
        _dbt(root, coverage_out="reports/coverage.json")

    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)
    written = ["models/schema.yml", "models/packages.yml"]
    if folder != "macros":  # the coverage report is written before the tests are rendered
        written.append("reports/coverage.json")
    assert not [name for name in written if (root / name).exists()]


def test_a_macro_folder_that_leads_outside_is_left_alone_when_no_macro_is_written(garden) -> None:
    root, shed = garden
    _link(root, "macros", shed)
    plain = {
        "exposes": [
            {
                "exposeId": "beds",
                "binding": {"location": {"table": "BEDS"}},
                "contract": {"schema": [{"name": "id", "type": "STRING", "required": True}]},
            }
        ]
    }

    assert _dbt(root, contract=plain) == 0

    _kept(shed)
    assert (root / "models" / "schema.yml").is_file()


def test_dbt_tests_files_are_written_in_place_over_their_own(garden) -> None:
    root, _ = garden
    assert _dbt(root, coverage_out="coverage.json") == 0
    before = {name: (root / name).stat().st_ino for name in _DBT_FILES}

    assert _dbt(root, coverage_out="coverage.json") == 0

    assert {name: (root / name).stat().st_ino for name in _DBT_FILES} == before


# ── split ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("dry_run", [False, True])
def test_split_writes_nothing_in_a_folder_a_link_leads_to(
    beds, dry_run: bool, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import main

    root, shed = beds
    _link(root, "exports", shed)

    argv = ["split", "contract.fluid.yaml", "--out", "exports/split"]
    assert main(argv + (["--dry-run"] if dry_run else [])) == 1

    _kept(shed)
    assert "exports" in capsys.readouterr().err


def test_split_writes_in_a_folder_a_link_inside_the_project_leads_to(beds) -> None:
    from fluid_build.cli import main

    root, _ = beds
    (root / "build").mkdir()
    _link(root, "exports", root / "build")

    assert main(["split", "contract.fluid.yaml", "--out", "exports/split"]) == 0

    assert (root / "build" / "split" / "contract.fluid.yaml").is_file()


def test_split_takes_a_dot_dot_in_its_out_folder_as_written(beds) -> None:
    """``..`` in ``--out`` is taken as written, as forge's own files take it: after a link
    it does not lead where the link leads, and the check, the files and the root agree."""
    from fluid_build.cli import main

    root, shed = beds
    (shed / "deep").mkdir()
    _link(root, "exports", shed / "deep")

    assert main(["split", "contract.fluid.yaml", "--out", "exports/../dist", "--dry-run"]) == 0
    assert main(["split", "contract.fluid.yaml", "--out", "exports/../dist"]) == 0

    assert sorted(os.listdir(shed)) == ["deep", "notes.txt"] and not os.listdir(shed / "deep")
    assert "$ref" in (root / "dist" / "contract.fluid.yaml").read_text()


def test_split_writes_the_contract_in_place(beds) -> None:
    from fluid_build.cli import main

    root, _ = beds
    contract = root / "contract.fluid.yaml"
    before = contract.stat().st_ino

    assert main(["split", "contract.fluid.yaml"]) == 0

    assert contract.stat().st_ino == before and "$ref" in contract.read_text()


def test_split_writes_no_root_through_a_link_planted_after_its_check(beds) -> None:
    """A link put at the root's name between the check and the write is replaced, not written
    through: the file it leads to, not made yet, is not made."""
    from fluid_build.cli import main, split

    root, shed = beds
    encoded = split._encoded

    def plant_then_encode(root_out: Path, *rest: Any) -> Any:
        result = encoded(root_out, *rest)
        _link(root, os.path.relpath(root_out, root), shed / "new.txt")
        return result

    (root / "out").mkdir()
    with patch.object(split, "_encoded", plant_then_encode):
        assert main(["split", "contract.fluid.yaml", "--out", "out"]) == 0

    _kept(shed)
    written = root / "out" / "contract.fluid.yaml"
    assert not written.is_symlink() and "$ref" in written.read_text()


def test_split_puts_the_contract_back_without_following_a_link(garden) -> None:
    from fluid_build.cli.split import _put_back

    root, shed = garden
    contract = _link(root, "contract.fluid.yaml", shed / "notes.txt")

    _put_back(contract, b"id: garden.beds\n")

    _kept(shed)
    assert not contract.is_symlink() and contract.read_bytes() == b"id: garden.beds\n"
