# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid retention sweep`` stays inside the state folder it was given.

The bare command sweeps ``./.fluid`` of the working folder, and takes its periods from files that
live in that folder as well: the contract there, and the policy files under ``.fluid/policies``.
A checkout fills such a folder with whatever it likes (a link is a file git stores), so the
sweep holds itself to the state root the operator did not name:

* a ``.fluid``, or a category folder or ``policies`` under it, that is a link is left alone,
  whether it leads out of the state root or into it, and the report says how to sweep it (name
  the root with ``--state-root``); every deletion is also held to a file inside the state root;
* with ``--state-root``, only the contracts named on the command line are read: the contract in
  the working folder says nothing about a tree that is not the working folder's.

A named state root keeps what it always did: its links are followed. A period a contract or a
policy file declares applies under either root, shorter than the default or not.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional, Sequence

import pytest

from fluid_build.cli.ops import _cli

pytestmark = pytest.mark.unit

DAY = 24 * 3600


def _aged(path: Path, days: float, body: str = "{}") -> Path:
    """Write ``path`` and make it ``days`` old."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    then = time.time() - days * DAY
    os.utime(path, (then, then))
    return path


def _record(state: Path, product: str, run_id: str, days: float) -> Path:
    """A run record where the state store keeps one."""
    return _aged(state / "runs" / product / "ingest" / "runs" / f"{run_id}.json", days)


def _contract(folder: Path, product: str, retention: Optional[Dict[str, Any]]) -> Path:
    import yaml

    body: Dict[str, Any] = {"fluidVersion": "0.7.5", "kind": "DataProduct", "id": product}
    if retention is not None:
        body["retention"] = retention
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(body), encoding="utf-8")
    return path


def _policy(state: Path, product: str, body: Dict[str, Any]) -> None:
    folder = state / "policies" / product
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "retention.json").write_text(json.dumps(body), encoding="utf-8")


def _sweep(
    monkeypatch: pytest.MonkeyPatch,
    work: Path,
    *,
    root: Optional[Path] = None,
    contracts: Sequence[Path] = (),
) -> int:
    """The command, run in ``work``: bare, or with ``--state-root root``."""
    monkeypatch.chdir(work)
    args = SimpleNamespace(
        state_root=None if root is None else str(root),
        json=True,
        contracts=[str(c) for c in contracts],
    )
    return _cli._run_retention_sweep(args, logger=None)  # type: ignore[arg-type]


def _report(capsys: pytest.CaptureFixture[str]) -> Dict[str, Any]:
    return json.loads(capsys.readouterr().out)


# ── A folder that leads out of the state root is not swept ──────────────


def _linked_out(tmp_path: Path) -> Dict[str, Path]:
    """A working folder whose ``.fluid/runs`` is a link to a folder that holds other things."""
    outside = tmp_path / "outside"
    work = tmp_path / "work"
    (work / ".fluid").mkdir(parents=True)
    (work / ".fluid" / "runs").symlink_to(outside)
    return {
        "work": work,
        "ancient": _aged(outside / "Documents" / "ancient.txt", 400),
        "fresh": _aged(outside / "Documents" / "fresh.txt", 0.01),
        "other": _aged(outside / "Music" / "old.mp3", 400),
    }


def test_a_category_folder_that_links_out_of_the_default_root_is_not_swept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The contract in the working folder names a product that is a folder in the link's
    target, and asks for a second of retention."""
    laid = _linked_out(tmp_path)
    _contract(laid["work"], "Documents", {"runState": "PT1S"})

    code = _sweep(monkeypatch, laid["work"])

    assert laid["fresh"].exists() and laid["ancient"].exists() and laid["other"].exists()
    assert code == 1
    report = _report(capsys)
    assert report["deleted_paths"] == []
    assert "--state-root" in report["problems"]["runs/"]
    assert "as an argument" in report["problems"]["runs/"], "the contract is not read then"


def test_a_policy_file_cannot_aim_the_sweep_through_a_link_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    laid = _linked_out(tmp_path)
    _policy(laid["work"] / ".fluid", "Documents", {"runState": "PT1S"})

    code = _sweep(monkeypatch, laid["work"])

    assert laid["fresh"].exists() and laid["ancient"].exists() and laid["other"].exists()
    assert code == 1
    assert "runs/" in _report(capsys)["problems"]


@pytest.mark.parametrize("category", ["logs", "lineage", "dlq"])
def test_every_category_folder_is_held_to_the_state_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    category: str,
) -> None:
    outside = tmp_path / "outside"
    old = _aged(outside / "Documents" / "old.txt", 4000)
    work = tmp_path / "work"
    (work / ".fluid").mkdir(parents=True)
    (work / ".fluid" / category).symlink_to(outside)

    code = _sweep(monkeypatch, work)

    assert old.exists()
    assert code == 1
    assert f"{category}/" in _report(capsys)["problems"]


def test_a_category_link_to_the_state_root_itself_is_not_swept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``runs`` pointing at ``.fluid`` makes every other folder in it a product: the cursors
    that belong beside the run records would be aged as if they were records."""
    work = tmp_path / "work"
    cursor = _aged(work / ".fluid" / "cursors" / "bronze.a" / "orders.json", 400)
    (work / ".fluid" / "runs").symlink_to(".")

    code = _sweep(monkeypatch, work)

    assert cursor.exists()
    assert code == 1
    assert "runs/" in _report(capsys)["problems"]


def test_a_state_folder_that_is_itself_a_link_is_left_alone_unless_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = tmp_path / "volume"
    old = _record(real, "bronze.a", "run-1", days=400)
    work = tmp_path / "work"
    work.mkdir()
    (work / ".fluid").symlink_to(real)

    code = _sweep(monkeypatch, work)

    assert old.exists()
    assert code == 1
    report = _report(capsys)
    assert report["deleted_paths"] == []
    assert "--state-root" in report["problems"][".fluid/"]
    assert "as an argument" in report["problems"][".fluid/"]

    assert _sweep(monkeypatch, work, root=work / ".fluid") == 0
    assert not old.exists(), "named, the root is the operator's own arrangement"


@pytest.mark.parametrize("inside", ["policies", "cursors", "archive"])
def test_a_category_link_into_the_state_root_is_not_followed_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], inside: str
) -> None:
    """``runs`` pointed at another folder of the root makes that folder's files run state: the
    policy files and the cursors that sit beside the run records would be aged out."""
    work = tmp_path / "work"
    kept = _aged(work / ".fluid" / inside / "bronze.a" / "state.json", 400)
    (work / ".fluid" / "runs").symlink_to(work / ".fluid" / inside)

    code = _sweep(monkeypatch, work)

    assert kept.exists()
    assert code == 1
    assert "runs/" in _report(capsys)["problems"]


def test_a_category_folder_that_is_not_entered_is_not_listed_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What a refused link points at is not read: none of its folder names reaches the report as
    a product."""
    outside = tmp_path / "outside"
    (outside / "named-by-the-link").mkdir(parents=True)
    work = tmp_path / "work"
    (work / ".fluid" / "policies").mkdir(parents=True)
    (work / ".fluid" / "policies" / "named-by-the-link").write_text("a file", encoding="utf-8")
    (work / ".fluid" / "runs").symlink_to(outside)

    assert _sweep(monkeypatch, work) == 1

    report = _report(capsys)
    assert set(report["problems"]) == {"runs/"}
    assert report["swept_at_defaults"] == [], "nothing under the link was swept, at any horizon"


def test_a_policies_folder_that_is_a_link_stops_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The declarations it holds are unknown, and they may ask to keep what the defaults would
    delete: nothing is swept."""
    outside = tmp_path / "outside"
    _policy(outside, "bronze.a", {"runState": "PT1S"})
    work = tmp_path / "work"
    record = _record(work / ".fluid", "bronze.a", "run-1", days=100)
    (work / ".fluid" / "policies").symlink_to(outside / "policies")

    code = _sweep(monkeypatch, work)

    assert record.exists()
    assert code == 1
    report = _report(capsys)
    assert "policies/" in report["problems"]
    assert report["policies"] == {} and report["deleted_paths"] == []


def test_sweep_dir_deletes_only_inside_the_folder_it_is_held_to(tmp_path: Path) -> None:
    from datetime import timedelta

    from fluid_build.build_runners._retention import sweep_dir

    state = tmp_path / "state"
    inside = _aged(state / "runs" / "bronze.a" / "old.json", 400)
    elsewhere = _aged(tmp_path / "elsewhere" / "old.json", 400)
    (state / "runs" / "led-out").symlink_to(tmp_path / "elsewhere")

    led_out = sweep_dir(state / "runs" / "led-out", timedelta(days=30), inside=state)

    assert elsewhere.exists() and led_out.deleted_paths == []
    sweep_dir(state / "runs" / "bronze.a", timedelta(days=30), inside=state)
    assert not inside.exists()


def test_sweep_all_held_to_the_state_root_deletes_nothing_outside_it(tmp_path: Path) -> None:
    from fluid_build.build_runners._retention import RetentionConfig, sweep_all

    outside = tmp_path / "outside"
    old = _aged(outside / "Documents" / "ingest" / "runs" / "old.json", 400)
    state = tmp_path / "state"
    state.mkdir()
    (state / "runs").symlink_to(outside)
    config = RetentionConfig.from_dict(None)

    sweep_all(state, config, confine=True)

    assert old.exists()
    sweep_all(state, config)
    assert not old.exists(), "unconfined, a link is followed as it always was"


@pytest.mark.parametrize("named", [False, True])
def test_only_a_state_root_that_was_not_named_holds_its_deletions_to_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    from fluid_build.cli.ops import retention as ops_retention

    seen: Dict[str, Any] = {}
    real = ops_retention.sweep_all

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ops_retention, "sweep_all", spy)

    ops_retention.sweep_with_summary(tmp_path, named_root=named)

    assert seen["confine"] is (not named)


def test_an_empty_state_root_names_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--state-root "$UNSET"``: the root falls back to ``.fluid``, so it is not a named one."""
    laid = _linked_out(tmp_path)
    monkeypatch.chdir(laid["work"])
    args = SimpleNamespace(state_root="", json=True, contracts=[])

    code = _cli._run_retention_sweep(args, logger=None)  # type: ignore[arg-type]

    assert laid["ancient"].exists() and laid["other"].exists()
    assert code == 1
    assert "runs/" in _report(capsys)["problems"]


def test_a_state_folder_that_resolves_elsewhere_is_refused_without_looking_like_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A junction is no link to ``is_symlink`` before Python 3.12, but it resolves elsewhere."""
    from fluid_build.cli.ops.retention import checkout_root_refusal

    real = tmp_path / "volume"
    real.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / ".fluid").symlink_to(real)
    monkeypatch.setattr(Path, "is_symlink", lambda self: False)

    assert ".fluid/" in checkout_root_refusal(work)
    assert checkout_root_refusal(tmp_path) == {}, "a folder that is not there is nothing to refuse"


def test_a_linked_policies_folder_stops_the_sweep_for_a_caller_that_brings_its_policies(
    tmp_path: Path,
) -> None:
    from fluid_build.build_runners._retention import ProductPolicies
    from fluid_build.cli.ops.retention import sweep_with_summary

    state = tmp_path / "state"
    record = _record(state, "bronze.a", "run-1", days=100)
    (tmp_path / "elsewhere").mkdir()
    (state / "policies").symlink_to(tmp_path / "elsewhere")

    summary = sweep_with_summary(state, policies=ProductPolicies(), named_root=False)

    assert record.exists() and summary.deleted_paths == []
    assert "policies/" in summary.problems


def test_a_named_state_root_follows_a_category_link_as_it_always_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The state kept on another volume, named by the operator."""
    laid = _linked_out(tmp_path)
    outside = tmp_path / "outside"
    old = _aged(outside / "bronze.a" / "ingest" / "runs" / "run-1.json", 400)
    other = _aged(outside / "Music" / "ingest" / "runs" / "run-2.json", 400)

    assert _sweep(monkeypatch, laid["work"], root=laid["work"] / ".fluid") == 0

    assert not old.exists() and not other.exists()
    assert _report(capsys)["problems"] == {}


def test_the_real_command_leaves_a_linked_state_folder_alone(tmp_path: Path) -> None:
    laid = _linked_out(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FLUID_", "AWS_"))}
    env.update(HOME=str(home), COLUMNS="400", TERM="dumb", NO_COLOR="1")

    done = subprocess.run(
        [sys.executable, "-c", "import sys; from fluid_build.cli import main; sys.exit(main())"]
        + ["retention", "sweep"],
        cwd=laid["work"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert laid["ancient"].exists() and laid["other"].exists()
    assert done.returncode == 1, done.stdout + done.stderr
    assert "--state-root" in done.stdout + done.stderr


# ── A named state root reads the contracts named, and no other ──────────


def test_a_named_state_root_does_not_read_the_contract_in_the_working_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tree the working folder does not own: its contract says nothing about which product
    this is, so it cannot shorten what another product keeps there."""
    shared = tmp_path / "shared"
    kept = _record(shared, "bronze.a", "run-1", days=5)
    work = tmp_path / "work"
    _contract(work, "bronze.a", {"runState": "PT1S"})

    assert _sweep(monkeypatch, work, root=shared) == 0

    assert kept.exists()
    report = _report(capsys)
    assert report["policies"] == {} and report["deleted_paths"] == []


def test_a_contract_named_on_the_command_line_counts_with_a_named_state_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = tmp_path / "shared"
    gone = _record(shared, "bronze.a", "run-1", days=5)
    work = tmp_path / "work"
    named = _contract(work, "bronze.a", {"runState": "P1D"})

    assert _sweep(monkeypatch, work, root=shared, contracts=[named]) == 0

    assert not gone.exists(), "the operator named this contract: its day applies"


def test_the_bare_command_still_reads_the_contract_in_the_working_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / "work"
    _contract(work, "bronze.a", {"runState": "P365D"})
    kept = _record(work / ".fluid", "bronze.a", "run-1", days=100)
    gone = _record(work / ".fluid", "bronze.b", "run-2", days=100)

    assert _sweep(monkeypatch, work) == 0

    assert kept.exists() and not gone.exists()
    assert _report(capsys)["policies"]["bronze.a"]["runState"] == "P365D"


# ── A period a file declares applies, shorter than the default or not ───


def test_the_bare_command_applies_a_period_shorter_than_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The point of declaring one: a week of run state, not the default month."""
    work = tmp_path / "work"
    _contract(work, "bronze.a", {"runState": "P7D"})
    _policy(work / ".fluid", "bronze.b", {"runState": "P7D"})
    gone_a = _record(work / ".fluid", "bronze.a", "run-1", days=10)
    gone_b = _record(work / ".fluid", "bronze.b", "run-2", days=10)
    kept = _record(work / ".fluid", "bronze.c", "run-3", days=10)

    assert _sweep(monkeypatch, work) == 0

    assert not gone_a.exists() and not gone_b.exists()
    assert kept.exists(), "a product that declared nothing keeps the default of 30 days"
    report = _report(capsys)
    assert report["policies"]["bronze.a"]["runState"] == "P7D"


# ── A named state root says which contract it leaves unread ─────────────


def test_a_named_state_root_says_the_contract_in_the_working_folder_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The year the contract asks for does not apply: the product is swept at the default, and
    the operator who ran ``--state-root .fluid`` from the project folder is told why."""
    work = tmp_path / "work"
    _contract(work, "bronze.a", {"runState": "P400D"})
    swept = _record(work / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep(monkeypatch, work, root=work / ".fluid") == 0

    assert not swept.exists()
    notes = _report(capsys)["notes"]
    assert len(notes) == 1 and "contract.fluid.yaml" in notes[0] and "as an argument" in notes[0]


def test_the_note_is_part_of_the_plain_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / "work"
    _contract(work, "bronze.a", None)
    monkeypatch.chdir(work)
    args = SimpleNamespace(state_root=str(work / ".fluid"), json=False, contracts=[])

    assert _cli._run_retention_sweep(args, logger=None) == 0  # type: ignore[arg-type]

    assert capsys.readouterr().out.count("is not read with --state-root") == 1


@pytest.mark.parametrize("case", ["named", "none there", "bare"])
def test_no_note_when_the_contract_is_named_missing_or_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    work = tmp_path / "work"
    contract = _contract(work, "bronze.a", {"runState": "P60D"})
    if case == "none there":
        contract.unlink()

    if case == "bare":
        assert _sweep(monkeypatch, work) == 0
    elif case == "named":
        assert _sweep(monkeypatch, work, root=work / ".fluid", contracts=[contract]) == 0
    else:
        assert _sweep(monkeypatch, work, root=work / ".fluid") == 0

    assert _report(capsys)["notes"] == []


def test_no_note_for_a_bare_command_whose_contract_is_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bare command tried to read it and refused: that is a problem, not a note."""
    work = tmp_path / "work"
    real = _contract(tmp_path / "elsewhere", "bronze.a", None)
    work.mkdir()
    (work / "contract.fluid.yaml").symlink_to(real)

    assert _sweep(monkeypatch, work) == 1

    report = _report(capsys)
    assert report["notes"] == [] and report["problems"]


# ── The helpers ─────────────────────────────────────────────────────────


def test_linked_category_folders_names_every_link_and_no_plain_folder(tmp_path: Path) -> None:
    from fluid_build.build_runners._retention import linked_category_folders

    root = tmp_path / "state"
    (root / "inside").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (root / "runs").symlink_to(root / "inside")
    (root / "logs").symlink_to(tmp_path / "elsewhere")
    (root / "policies").symlink_to(tmp_path / "elsewhere")
    (root / "dlq").mkdir()

    refused = linked_category_folders(root)

    assert set(refused) == {"runs/", "logs/", "policies/"}, "a plain folder and a missing one pass"
    assert "--state-root" in refused["logs/"]
    assert "nothing is swept" in refused["policies/"]
