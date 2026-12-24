# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A product with nothing to schedule any more loses the DAGs forge deployed for it, and no
other file: ``fluid schedule-sync --nothing-scheduled``, which stage 11 of ``fluid ship`` runs."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import yaml

from fluid_build.cli import _ship_stages as st
from fluid_build.cli import schedule_sync
from fluid_build.cli._common import CLIError
from fluid_build.schedulers.airflow import fluid_apply

pytestmark = pytest.mark.unit

PRODUCT = "garden.beds"
THEIRS = "# the gardener's own DAG\n"
RSYNC = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")


def _dag(build: str, env: str = "prod", product: str = PRODUCT, legacy: bool = False) -> str:
    text = fluid_apply.render_dag(
        product_id=product,
        build=fluid_apply.ScheduledBuild(
            build_id=build, schedule="0 3 * * *", timezone="UTC", retries=1
        ),
        env=env or None,
        contract_path="contract.fluid.yaml",
        env_names=[],
    )
    if legacy:  # up to 0.16.7: the same file, with no env in its dag id
        text = text.replace(f"{product}__{env}__{build}", f"{product}__{build}")
    return text


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A DAG folder several products and people share."""
    files = {
        f"{PRODUCT}__prod/water_dag.py": _dag("water"),
        f"{PRODUCT}__prod/weed_dag.py": _dag("weed"),
        f"{PRODUCT}__prod/gardener.py": THEIRS,
        f"{PRODUCT}__prod/moved_here_dag.py": _dag("water", env="test"),
        f"{PRODUCT}__test/water_dag.py": _dag("water", env="test"),
        f"{PRODUCT}/old_dag.py": _dag("old", legacy=True),
        f"{PRODUCT}/no_env_dag.py": _dag("no_env", env=""),
        "gym.visits__prod/count_dag.py": _dag("count", product="gym.visits"),
        "top_dag.py": THEIRS,
    }
    folder = tmp_path / "airflow"
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    return folder


RETIRED = [
    f"{PRODUCT}/old_dag.py",
    f"{PRODUCT}__prod/water_dag.py",
    f"{PRODUCT}__prod/weed_dag.py",
]


def _files(folder: Path) -> List[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


def _sync(*argv: str, scheduler: str = "airflow") -> int:
    parser = argparse.ArgumentParser()
    schedule_sync.register(parser.add_subparsers())
    base = ["schedule-sync", "--scheduler", scheduler, "--env", "prod"]
    return schedule_sync.run(parser.parse_args([*base, *argv]))


def _retire(*argv: str, scheduler: str = "airflow") -> int:
    return _sync("--nothing-scheduled", PRODUCT, *argv, scheduler=scheduler)


def _words(capsys: pytest.CaptureFixture[str]) -> str:
    return " ".join(capsys.readouterr().out.split())


@RSYNC
def test_only_forge_s_dags_of_the_product_and_env_go(root: Path, tmp_path: Path, capsys) -> None:
    before = _files(root)

    assert _retire("--destination", str(root), "--report", str(tmp_path / "r.json")) == 0

    assert _files(root) == [name for name in before if name not in RETIRED]
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert sorted(report["retired"]) == RETIRED and report["nothing_scheduled"] == PRODUCT
    said = _words(capsys)
    assert "gardener.py" in said and "moved_here_dag.py" in said  # left, and named

    # A second run finds nothing.
    assert _retire("--destination", str(root)) == 0
    assert "retired: none found" in _words(capsys)


@RSYNC
def test_a_dry_run_names_them_and_deletes_nothing(root: Path, capsys) -> None:
    before = _files(root)

    assert _retire("--destination", str(root), "--dry-run") == 0

    assert _files(root) == before
    said = _words(capsys)
    assert "to retire" in said and "water_dag.py" in said


def test_delete_scope_none_names_what_stays(root: Path, capsys) -> None:
    before = _files(root)

    assert _retire("--destination", str(root), "--delete-scope", "none") == 0

    assert _files(root) == before
    said = _words(capsys)
    assert "still runs them" in said and all(name in said for name in RETIRED)
    assert f"{PRODUCT}__test/" not in said


@RSYNC
def test_delete_scope_destination_goes_no_further(root: Path) -> None:
    before = _files(root)

    assert _retire("--destination", str(root), "--delete-scope", "destination") == 0

    assert _files(root) == [name for name in before if name not in RETIRED]


@RSYNC
def test_a_destination_that_is_not_there_is_not_made(tmp_path: Path, capsys) -> None:
    assert _retire("--destination", str(tmp_path / "none")) == 0

    assert not (tmp_path / "none").exists()
    assert "does not exist" in _words(capsys)


def test_a_product_folder_that_is_a_link_is_left_and_said_so(
    root: Path, tmp_path: Path, capsys
) -> None:
    (root / f"{PRODUCT}__prod").rename(tmp_path / "elsewhere")
    (root / f"{PRODUCT}__prod").symlink_to(tmp_path / "elsewhere")
    args = argparse.Namespace(nothing_scheduled=PRODUCT, env="prod", delete_scope="product")

    stale = dict(schedule_sync._stale_dags(root, None, args))

    assert stale == {f"{PRODUCT}__prod": [], PRODUCT: ["old_dag.py"]}
    assert "is a link" in _words(capsys)


def test_a_folder_that_cannot_be_read_is_said_so(root: Path, capsys) -> None:
    def _denied(self: Path) -> Any:
        raise PermissionError(13, "Permission denied")

    with patch.object(Path, "iterdir", _denied):
        assert _retire("--destination", str(root), "--delete-scope", "none") == 0

    said = _words(capsys)
    assert "cannot be read (Permission denied)" in said and "could be read there" in said


@RSYNC
def test_a_file_with_forge_s_names_and_not_its_mark_stays(root: Path) -> None:
    """The names alone made the old folder's file forge's."""
    copy = _dag("old", legacy=True)
    mine = copy.replace("Scheduled fluid build, ", "My own DAG, ", 1)
    assert mine != copy
    for folder in (PRODUCT, f"{PRODUCT}__prod"):
        (root / folder / "mine_dag.py").write_text(mine, encoding="utf-8")

    assert _retire("--destination", str(root)) == 0

    left = _files(root)
    assert f"{PRODUCT}/mine_dag.py" in left and f"{PRODUCT}__prod/mine_dag.py" in left
    assert f"{PRODUCT}/old_dag.py" not in left


def test_nothing_to_retire_needs_no_rsync(root: Path) -> None:
    for name in RETIRED:
        (root / name).unlink()

    with patch.object(schedule_sync, "_which_or_raise", side_effect=AssertionError):
        assert _retire("--destination", str(root)) == 0


def test_a_run_that_fails_does_not_say_retired(root: Path, tmp_path: Path, capsys) -> None:
    def _fails(argv: List[str], **_: Any) -> Dict[str, Any]:
        return {"argv": argv, "exit_code": 23, "stdout_tail": "", "stderr_tail": "denied"}

    with (
        patch.object(schedule_sync, "_which_or_raise", side_effect=lambda b: b),
        patch.object(schedule_sync, "_run_subprocess", side_effect=_fails),
    ):
        assert _retire("--destination", str(root), "--report", str(tmp_path / "r.json")) == 1

    assert "DAGs to retire:" in _words(capsys)
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert report["retired"] == [] and report["overall_exit"] == 1


@pytest.mark.parametrize(
    ("scheduler", "argv"),
    [
        ("airflow", ["--destination", "s3://b/dags/"]),
        ("airflow", ["--destination", "gs://b/dags/"]),
        ("airflow", ["--destination", "ssh://u@host/opt/dags"]),
        ("mwaa", ["--destination", "s3://mwaa/dags/"]),
        ("composer", ["--environment-name", "garden", "--location", "europe-west1"]),
        ("astronomer", ["--environment-name", "garden"]),
        ("airflow", ["--destination", "az://c/dags"]),
        ("airflow", ["--destination", "scp://u@host/opt/dags"]),
    ],
)
def test_where_the_mark_cannot_be_read_the_step_is_printed(
    scheduler: str, argv: List[str], capsys
) -> None:
    with patch.object(schedule_sync.subprocess, "run") as ran:
        assert _retire(*argv, scheduler=scheduler) == 0

    ran.assert_not_called()
    said = _words(capsys)
    assert "cannot be read here" in said and f"delete them from {PRODUCT}__prod/ and" in said
    assert f"0.16.7 and earlier, from {PRODUCT}/ at" in said


def test_a_git_destination_is_retired_in_its_clone(root: Path) -> None:
    calls: List[List[str]] = []

    def _done(argv: List[str]) -> Dict[str, Any]:
        return {"argv": argv, "exit_code": 0, "stdout_tail": " D x", "stderr_tail": ""}

    def _clone(argv: List[str], **_: Any) -> Dict[str, Any]:
        shutil.copytree(root, argv[-1])
        return _done(argv)

    def _inside(argv: List[str], **_: Any) -> Dict[str, Any]:
        calls.append(argv)
        return _done(argv)

    with (
        patch.object(schedule_sync, "_which_or_raise", side_effect=lambda b: b),
        patch.object(schedule_sync, "_run_subprocess", side_effect=_clone),
        patch.object(schedule_sync, "_run_subprocess_with_cwd", side_effect=_inside),
    ):
        assert _retire("--destination", "git+ssh://git@example.com/org/dags.git") == 0

    assert [c[:2] for c in calls][:3] == [["rsync", "-rv"], ["rsync", "-rv"], ["git", "add"]]
    assert calls[-1] == ["git", "push"]
    assert "--include=/water_dag.py" in calls[0] and "--exclude=*" in calls[0]
    assert "--include=/gardener.py" not in calls[0]


@pytest.mark.parametrize(
    ("scheduler", "argv"),
    [
        ("airflow", ["--destination", "/dags", "--nothing-scheduled", ""]),
        ("airflow", ["--destination", "/dags", "--nothing-scheduled", ".."]),
        ("prefect", []),
        ("dagster", []),
        ("airflow", ["--destination", "/dags", "--verify-signature", "--bundle", "b.tgz"]),
        ("airflow", ["--destination", "/dags", "--airflow-url", "https://airflow.example.org"]),
    ],
)
def test_what_has_no_meaning_here_is_refused(scheduler: str, argv: List[str]) -> None:
    with pytest.raises(CLIError) as refused:
        _retire(*argv, scheduler=scheduler)
    assert refused.value.exit_code == 2


def test_one_of_the_two_inputs_is_needed_and_not_both() -> None:
    for argv in ([], ["--nothing-scheduled", PRODUCT, "--dags-dir", "x"]):
        with pytest.raises(SystemExit):
            _sync(*argv)


# --- stage 11 -----------------------------------------------------------------------------------


def _contract(trigger: Dict[str, str], engine: Optional[str] = "airflow") -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Beds",
        "builds": [{"id": "water", "engine": "sql", "execution": {"trigger": trigger}}],
    }
    if engine:
        contract["orchestration"] = {"engine": engine}
    return contract


CRON = {"type": "schedule", "schedule": "0 3 * * *"}
CONTINUOUS = {"type": "continuous"}


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def _stage_3(contract: Dict[str, Any]) -> None:
    """What ``fluid generate artifacts --env prod`` leaves of the schedule."""
    from fluid_build.forge.core import artifact_fanout

    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    shutil.rmtree("dist", ignore_errors=True)
    Path("dist/artifacts").mkdir(parents=True)
    if artifact_fanout._schedule_skip_reason(contract) is None:
        artifact_fanout._emit_schedule(
            Path("contract.fluid.yaml"),
            Path("dist/artifacts/schedule"),
            logging.getLogger("stage 3"),
            contract=contract,
            env="prod",
        )


def _stage_11(**changes: Any) -> st.StageAction:
    settings = {"contract": "contract.fluid.yaml", "env": "prod", "scheduler": "airflow", **changes}
    return st.build_stage(11, st.ShipOptions(**settings), st.Workspace(Path.cwd()))


@RSYNC
@pytest.mark.parametrize("engine", ["airflow", None])
def test_the_second_run_of_the_pipeline_retires_the_dag(work: Path, engine: Optional[str]) -> None:
    dags = work.parent / "airflow"
    (dags / f"{PRODUCT}__prod").mkdir(parents=True)

    def _pipeline(trigger: Dict[str, str]) -> None:
        _stage_3(_contract(trigger, engine))
        argv = _stage_11(scheduler_destination=str(dags)).argv
        assert argv is not None
        parser = argparse.ArgumentParser()
        schedule_sync.register(parser.add_subparsers())
        Path("runtime").mkdir(exist_ok=True)
        assert schedule_sync.run(parser.parse_args(argv)) == 0

    _pipeline(CRON)
    assert _files(dags) == [f"{PRODUCT}__prod/water_dag.py"]
    (dags / f"{PRODUCT}__prod" / "stays.py").write_text(THEIRS, encoding="utf-8")

    _pipeline(CONTINUOUS)
    # The first sync owns the folder and mirrors it; retiring deletes forge's own file only.
    assert _files(dags) == [f"{PRODUCT}__prod/stays.py"]


TO_A_FOLDER = {"scheduler_destination": "/opt/airflow/dags"}


def test_stage_11_retires_only_when_it_is_certain(work: Path) -> None:
    _stage_3(_contract(CONTINUOUS))
    argv = _stage_11(**TO_A_FOLDER).argv or []
    assert argv[argv.index("--nothing-scheduled") + 1] == PRODUCT and "--dags-dir" not in argv
    assert argv[argv.index("--delete-scope") + 1] == "product"

    blank = _stage_11()
    assert blank.argv is None and "SCHEDULER_DESTINATION is blank" in str(blank.skip_reason)

    assert (
        _stage_11(emit="policies", **TO_A_FOLDER).argv is None
    )  # stage 3 was not asked for the schedule
    assert _stage_11(scheduler="prefect").argv is None
    assert _stage_11(contract="gone.yaml", **TO_A_FOLDER).argv is None

    for no_folder in ("a" * 126, ""):
        contract = {**_contract(CONTINUOUS), "id": no_folder}
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        assert _stage_11(**TO_A_FOLDER).argv is None  # no folder of that name can be there

    _stage_3(_contract(CRON))
    shutil.rmtree("dist/artifacts/schedule")
    assert (
        _stage_11(**TO_A_FOLDER).argv is None
    )  # there is something to schedule, and it is missing

    _stage_3(_contract(CONTINUOUS))
    shutil.rmtree("dist")
    assert _stage_11(**TO_A_FOLDER).argv is None  # stage 3 did not run


def test_with_engine_none_the_dags_stay_and_are_named(root: Path, work: Path, capsys) -> None:
    before = _files(root)
    _stage_3(_contract(CRON, engine="none"))
    for no_folder in ("s3://b/dags/", "host:/opt/dags", "file://host/dags", ""):
        assert _stage_11(scheduler_destination=no_folder).argv is None

    argv = _stage_11(scheduler_destination=str(root)).argv
    assert argv is not None and argv[argv.index("--delete-scope") + 1] == "none"
    parser = argparse.ArgumentParser()
    schedule_sync.register(parser.add_subparsers())
    Path("runtime").mkdir()
    assert schedule_sync.run(parser.parse_args(argv)) == 0

    assert _files(root) == before
    said = _words(capsys)
    assert "stay, and the scheduler still runs them" in said and "water_dag.py" in said


@pytest.mark.parametrize(
    "contract",
    [
        {
            **_contract(CONTINUOUS),
            "orchestration": {"engine": "airflow", "tasks": [{"taskId": "a"}]},
        },
        _contract({"type": "dataset", "datasets": ["s3://garden/rain/"]}),
    ],
    ids=["hand-declared tasks", "a dataset"],
)
def test_a_product_that_still_schedules_something_keeps_its_dags(
    work: Path, contract: Dict[str, Any]
) -> None:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    Path("dist/artifacts").mkdir(parents=True)

    assert _stage_11(**TO_A_FOLDER).argv is None
