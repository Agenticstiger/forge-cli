# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The OpenTofu module of ``fluid apply`` and ``fluid diff`` lands in the workdir, not where a
link leads.

The workdir is ``.fluid/iac/<provider>/<contract>`` in the project. A checkout can hold a
symbolic link there: one at ``main.tf.json`` is replaced, never written through, and a folder
link on the way that leads outside the project is refused before anything is written
(``util/own_files``). A folder link that stays inside the project is followed.
"""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _diff_state
from fluid_build.cli.core import FluidCLIError
from fluid_build.iac import runner
from tests.cli.test_diff_state_drift import S3_ONLY, _contract, _plan_doc, _Tofu, _workdir, _write
from tests.cli.test_forge_writes_in_place import _KEPT, _kept, _link, garden  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"),
]

LOG = logging.getLogger("test.iac_module_written_in_place")

_GCP_CONTRACT = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "bitcoin-price-api-imperative-part-a"
    / "contract-bigquery.fluid.yaml"
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FLUID_PROVIDER", "FLUID_STATE_BACKEND", "OPENLINEAGE_URL", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)


# ── fluid apply ───────────────────────────────────────────────────────────


@pytest.fixture
def tofu(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """``tofu`` for a dry run of the apply: what ``main.tf.json`` held at each ``init``."""
    seen: List[str] = []

    def ok(command: str) -> Any:
        return runner.TofuResult(command, 0, "", "", events=[])

    def init(workdir: str, **_: Any) -> Any:
        seen.append((Path(workdir) / "main.tf.json").read_text(encoding="utf-8"))
        return ok("init")

    monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
    monkeypatch.setattr(runner, "tofu_init", init)
    monkeypatch.setattr(runner, "tofu_plan", lambda *a, **k: ok("plan"))
    monkeypatch.setattr(runner, "tofu_state_list", lambda *a, **k: [])
    monkeypatch.setattr(runner, "tofu_state_resources", lambda *a, **k: [])
    monkeypatch.setattr(
        runner, "tofu_import", lambda *a, **k: runner.TofuResult("import", 1, "", "stub")
    )
    return seen


def _apply(project: Path) -> int:
    args = argparse.Namespace(
        contract=str(_GCP_CONTRACT),
        env=None,
        provider=None,
        workspace_dir=project,
        state_backend=None,
        dry_run=True,
        allow_data_loss=False,
    )
    return engine.apply_via_opentofu(args, LOG)


def test_apply_replaces_a_link_at_the_module_s_name(garden, tofu) -> None:
    root, shed = garden
    assert _apply(root) == 0
    (module,) = (root / ".fluid" / "iac" / "gcp").glob("*/main.tf.json")
    module.unlink()
    module.symlink_to(shed / "notes.txt")

    assert _apply(root) == 0

    _kept(shed)
    assert not module.is_symlink()
    assert json.loads(module.read_text(encoding="utf-8")) == json.loads(tofu[-1])


@pytest.mark.parametrize("linked", [".fluid", ".fluid/iac", ".fluid/iac/gcp"])
def test_apply_refuses_a_workdir_that_a_link_leads_outside_the_project(
    garden, tofu, linked: str
) -> None:
    root, shed = garden
    away = shed / "away"
    away.mkdir()
    _link(root, linked, away)

    with pytest.raises(FluidCLIError) as refused:
        _apply(root)

    assert refused.value.event == "output_path_leads_outside"
    assert "leads outside" in refused.value.message
    assert any("--workspace-dir" in fix for fix in refused.value.suggestions)
    assert list(away.iterdir()) == [] and tofu == []
    assert (shed / "notes.txt").read_text() == _KEPT


def test_apply_follows_a_workdir_link_that_stays_in_the_project(garden, tofu) -> None:
    root, shed = garden
    kept = root / "cache" / "fluid"
    kept.mkdir(parents=True)
    _link(root, ".fluid", kept)

    assert _apply(root) == 0

    assert len(list((kept / "iac" / "gcp").glob("*/main.tf.json"))) == 1
    _kept(shed)


def test_apply_makes_a_workspace_folder_not_made_yet(garden, tofu) -> None:
    root, _shed = garden
    assert _apply(root / "new" / "workspace") == 0
    assert len(list((root / "new" / "workspace" / ".fluid" / "iac" / "gcp").glob("*/*.json"))) == 1


@pytest.mark.timeout(30)
def test_apply_refuses_a_named_pipe_at_the_module_s_name(garden, tofu) -> None:
    root, _shed = garden
    assert _apply(root) == 0
    (module,) = (root / ".fluid" / "iac" / "gcp").glob("*/main.tf.json")
    module.unlink()
    os.mkfifo(module)

    with pytest.raises(engine.CLIError) as refused:
        _apply(root)

    assert refused.value.event == "opentofu_module_not_written"
    assert stat.S_ISFIFO(os.lstat(module).st_mode)


def test_apply_refuses_a_folder_at_the_module_s_name(garden, tofu) -> None:
    root, _shed = garden
    assert _apply(root) == 0
    (module,) = (root / ".fluid" / "iac" / "gcp").glob("*/main.tf.json")
    module.unlink()
    module.mkdir()

    with pytest.raises(engine.CLIError) as refused:
        _apply(root)

    assert refused.value.event == "opentofu_module_not_written"
    assert module.is_dir()


def test_the_workdir_is_made_where_tofu_and_the_module_reach_it(garden) -> None:
    """A project named through a link and ``..`` is walked from where the kernel takes it, as
    ``tofu`` and the module's writes reach the workdir, not from the name read as text."""
    from fluid_build.iac.module import write_module

    root, _shed = garden
    (root / "far" / "real").mkdir(parents=True)
    _link(root, "link", root / "far" / "real")
    project = Path("link") / ".."
    target = engine.StateTarget(
        workdir=project / ".fluid" / "iac" / "aws" / "orders",
        backend=None,
        origin="default",
        project=project,
    )

    engine.make_workdir(target)
    write_module(target.workdir / "main.tf.json", "{}")

    assert (root / "far" / ".fluid" / "iac" / "aws" / "orders" / "main.tf.json").read_text() == "{}"


# ── fluid diff ────────────────────────────────────────────────────────────


def _diff_args(contract: Path) -> argparse.Namespace:
    return argparse.Namespace(
        contract=str(contract), state_backend=None, workspace_dir=None, provider="aws"
    )


def _shed_seen_at_init(monkeypatch: pytest.MonkeyPatch, shed: Path) -> List[str]:
    """What the file outside the project held when ``tofu init`` ran, the module written."""
    seen: List[str] = []
    first = runner.tofu_init

    def init(workdir: str, **kwargs: Any) -> Any:
        seen.append((shed / "notes.txt").read_text())
        return first(workdir, **kwargs)

    monkeypatch.setattr(runner, "tofu_init", init)
    return seen


def test_diff_replaces_a_link_at_the_module_s_name_and_puts_it_back(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _workdir(root)
    workdir.mkdir(parents=True)
    (workdir / "terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    module = workdir / "main.tf.json"
    module.symlink_to(shed / "notes.txt")
    tofu = _Tofu(monkeypatch, doc=_plan_doc(tagged=False))
    seen = _shed_seen_at_init(monkeypatch, shed)

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "checked"
    assert seen == [_KEPT] and "resource" in json.loads(tofu.module_during_run)
    _kept(shed)
    assert module.is_symlink() and os.readlink(module) == str(shed / "notes.txt")


def _applied_workdir(root: Path) -> Path:
    workdir = _workdir(root)
    workdir.mkdir(parents=True)
    (workdir / "terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    return workdir


def test_diff_leaves_no_file_behind_a_link_in_the_workdir_to_a_missing_one(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _applied_workdir(root)
    (workdir / "main.tf.json").symlink_to("other.json")
    _Tofu(monkeypatch, doc=_plan_doc(tagged=False))

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "checked"
    assert os.readlink(workdir / "main.tf.json") == "other.json"
    assert sorted(os.listdir(workdir)) == ["main.tf.json", "terraform.tfstate"]


def test_diff_puts_back_a_module_its_failed_write_emptied(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails part way (a full disk) has already emptied the module: the pass puts
    back what it found."""
    import errno

    from fluid_build.util import own_files

    root, _shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _applied_workdir(root)
    (workdir / "main.tf.json").write_text('{"applied": true}', encoding="utf-8")
    _Tofu(monkeypatch, doc=_plan_doc(tagged=False))
    first = own_files._written_in_place
    calls: List[str] = []

    def full_disk(folder: str, name: str, folder_fd: Any, data: bytes) -> bool:
        calls.append(name)
        if len(calls) > 1:
            return first(folder, name, folder_fd, data)
        fd = os.open(name, os.O_WRONLY, dir_fd=folder_fd)
        os.ftruncate(fd, 0)
        os.close(fd)
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(own_files, "_written_in_place", full_disk)

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "error"
    assert (workdir / "main.tf.json").read_text(encoding="utf-8") == '{"applied": true}'


def test_diff_removes_nothing_a_link_points_to_once_its_plan_ran(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link the pass replaced is put back; a link something else left at the module's name
    meanwhile is removed, never what it leads to."""
    root, shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _applied_workdir(root)
    module = workdir / "main.tf.json"
    module.symlink_to(shed / "notes.txt")
    (root / "keep.txt").write_text(_KEPT)
    _Tofu(monkeypatch, doc=_plan_doc(tagged=False))
    first = runner.tofu_init

    def init(workdir_: str, **kwargs: Any) -> Any:
        result = first(workdir_, **kwargs)
        module.unlink()
        module.symlink_to(root / "keep.txt")
        return result

    monkeypatch.setattr(runner, "tofu_init", init)

    _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert (root / "keep.txt").read_text() == _KEPT
    assert os.readlink(module) == str(shed / "notes.txt")
    _kept(shed)


@pytest.mark.timeout(30)
def test_diff_leaves_a_named_pipe_at_the_module_s_name_alone(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _applied_workdir(root)
    os.mkfifo(workdir / "main.tf.json")
    tofu = _Tofu(monkeypatch, doc=_plan_doc(tagged=False))

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "error" and "not a regular file" in report.detail
    assert "the module was not written" in report.detail
    assert stat.S_ISFIFO(os.lstat(workdir / "main.tf.json").st_mode) and tofu.calls == []


def test_diff_leaves_a_folder_at_the_module_s_name_alone(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _shed = garden
    contract = _write(root, _contract(S3_ONLY))
    module = _applied_workdir(root) / "main.tf.json"
    module.mkdir()
    (module / "notes.txt").write_text(_KEPT)
    tofu = _Tofu(monkeypatch, doc=_plan_doc(tagged=False))

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "error" and tofu.calls == []
    assert "the module was not written" in report.detail and "main.tf.json" in report.detail
    assert os.strerror(errno.EISDIR) in report.detail
    assert (module / "notes.txt").read_text() == _KEPT


def test_a_folder_at_the_plan_s_name_does_not_hide_the_first_error(
    garden, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _applied_workdir(root)
    (workdir / "main.tf.json").mkdir()
    (workdir / _diff_state.PLAN_FILE).mkdir()
    _Tofu(monkeypatch, doc=_plan_doc(tagged=False))

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "error" and "the module was not written" in report.detail


def test_diff_puts_back_the_module_it_found(garden, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _shed = garden
    contract = _write(root, _contract(S3_ONLY))
    workdir = _workdir(root)
    workdir.mkdir(parents=True)
    (workdir / "terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    (workdir / "main.tf.json").write_text('{"applied": true}', encoding="utf-8")
    _Tofu(monkeypatch, doc=_plan_doc(tagged=False))

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "checked"
    assert (workdir / "main.tf.json").read_text(encoding="utf-8") == '{"applied": true}'


@pytest.mark.parametrize("linked", [".fluid", ".fluid/iac/aws"])
def test_diff_refuses_a_workdir_that_a_link_leads_outside_the_project(
    garden, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    root, shed = garden
    contract = _write(root, _contract(S3_ONLY))
    away = shed / "away"
    state = away / _workdir(root).relative_to(root / linked)
    state.mkdir(parents=True)
    (state / "terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    _link(root, linked, away)
    before = sorted(str(p.relative_to(away)) for p in away.rglob("*"))
    tofu = _Tofu(monkeypatch, doc=_plan_doc(tagged=False))

    report = _diff_state.check_state_drift(_contract(S3_ONLY), _diff_args(contract), LOG)

    assert report.status == "error"
    assert "leads outside" in report.detail
    assert tofu.calls == []
    assert sorted(str(p.relative_to(away)) for p in away.rglob("*")) == before


# ── the module rewritten by a run ─────────────────────────────────────────

_TABLE = "aws_glue_catalog_table.sales_orders"
_MODULE = json.dumps({"resource": {"aws_glue_catalog_table": {"sales_orders": {}}}})


class _Reconciling:
    """A plugin whose one-time access-list reconciliation changes the module."""

    def reconcile_state(self, module: Any, state: Any) -> List[Any]:
        module["patched"] = True
        return [{"dataset": "sales", "revoked": ["READER group:gone@example.com"]}]


def _rewrite(how: str, module: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if how == "import blocks":
        from fluid_build.cli._apply_table_adoption import write_import_blocks
        from fluid_build.iac.importer import ImportBlock

        write_import_blocks(module, [ImportBlock(to=_TABLE, id="sales:orders", table="s.o")])
    elif how == "held tables":
        from fluid_build.cli._apply_table_hold import Held, hold_still
        from fluid_build.iac.table_hold import TableHold

        assert hold_still(module, {_TABLE: Held(_TABLE, TableHold("s.o", ("parameters",)))})
    else:
        monkeypatch.setattr(runner, "tofu_state_resources", lambda *a, **k: [{"x": 1}])
        engine._reconcile_with_state(_Reconciling(), module, str(module.parent), {}, LOG)


@pytest.mark.parametrize("how", ["import blocks", "held tables", "reconciled access"])
def test_a_rewritten_module_replaces_a_link_at_its_name(
    garden, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    root, shed = garden
    (shed / "module.json").write_text(_MODULE, encoding="utf-8")
    module = _link(root, ".fluid/iac/aws/orders/main.tf.json", shed / "module.json")

    _rewrite(how, module, monkeypatch)

    assert (shed / "module.json").read_text(encoding="utf-8") == _MODULE
    assert not module.is_symlink()
    assert json.loads(module.read_text(encoding="utf-8")) != json.loads(_MODULE)
