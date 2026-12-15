# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid retention sweep`` keeps each product to the retention its contract declares.

``fluid policy-apply`` writes a contract's top-level ``retention`` block to
``<state root>/policies/<product>/retention.json``. The sweep used to ignore it and delete
everything older than the fixed defaults (30 days of run state, 90 of logs, 365 of lineage,
180 of dead letters) in every product, so a product that declared a longer period lost its
records early and one that declared a shorter period kept them.

Every test seeds a state root, ages the files with ``os.utime`` and runs the real sweep.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional, Union

import pytest

from fluid_build.build_runners._retention import RetentionConfig, sweep_all
from fluid_build.cli.ops import _cli
from fluid_build.cli.ops.retention import sweep_with_summary

pytestmark = pytest.mark.unit

DAY = 24 * 3600


def _aged(path: Path, days: float, body: str = "{}") -> Path:
    """Write ``path`` and make it ``days`` old."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    then = time.time() - days * DAY
    os.utime(path, (then, then))
    return path


def _policy(state: Path, product: str, body: Union[Dict[str, Any], str]) -> None:
    folder = state / "policies" / product
    folder.mkdir(parents=True, exist_ok=True)
    text = body if isinstance(body, str) else json.dumps(body)
    (folder / "retention.json").write_text(text, encoding="utf-8")


def _record(state: Path, product: str, run_id: str, days: float) -> Path:
    """A run record where the state store keeps one."""
    return _aged(state / "runs" / product / "ingest" / "runs" / f"{run_id}.json", days)


def _log(state: Path, product: str, days: float) -> Path:
    return _aged(state / "logs" / product / "ingest" / "build.log", days, "line\n")


def _dead_letters(state: Path, run_id: str, days: float) -> Path:
    return _aged(state / "dlq" / run_id / "orders.ndjson", days, "{}\n")


# ── What the policy file changes ────────────────────────────────────────


def test_a_declared_period_shorter_than_the_default_deletes_sooner(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.short", {"runState": "P7D"})
    short = _record(tmp_path, "bronze.short", "run-1", days=10)
    other = _record(tmp_path, "bronze.plain", "run-2", days=10)

    summary = sweep_with_summary(tmp_path)

    assert not short.exists()
    assert other.exists(), "a product with no policy keeps the default of 30 days"
    assert summary.by_category["run_state"] == 1


def test_a_declared_period_longer_than_the_default_keeps_the_record(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.long", {"runState": "P365D"})
    kept = _record(tmp_path, "bronze.long", "run-1", days=60)
    dropped = _record(tmp_path, "bronze.plain", "run-2", days=60)

    sweep_with_summary(tmp_path)

    assert kept.exists(), "the contract asked for a year; 30 days is not what it declared"
    assert not dropped.exists()


def test_a_field_the_policy_leaves_out_keeps_its_default(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.logs", {"runLogs": "P7D"})
    run = _record(tmp_path, "bronze.logs", "run-1", days=20)
    log = _log(tmp_path, "bronze.logs", days=10)

    sweep_with_summary(tmp_path)

    assert run.exists(), "runState was not declared: the default of 30 days holds"
    assert not log.exists(), "runLogs P7D"


def test_a_policy_never_reaches_another_products_files(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"runState": "PT1H", "runLogs": "PT1H"})
    mine_run = _record(tmp_path, "bronze.a", "run-1", days=1)
    mine_log = _log(tmp_path, "bronze.a", days=1)
    theirs_run = _record(tmp_path, "bronze.b", "run-2", days=1)
    theirs_log = _log(tmp_path, "bronze.b", days=1)

    sweep_with_summary(tmp_path)

    assert not mine_run.exists() and not mine_log.exists()
    assert theirs_run.exists() and theirs_log.exists()


def test_lineage_is_read_per_product_where_the_layout_has_a_product_folder(
    tmp_path: Path,
) -> None:
    _policy(tmp_path, "bronze.a", {"lineage": "P10D"})
    a = _aged(tmp_path / "lineage" / "bronze.a" / "events.ndjson", days=20)
    b = _aged(tmp_path / "lineage" / "bronze.b" / "events.ndjson", days=20)
    stray = _aged(tmp_path / "lineage" / "loose.ndjson", days=20)

    sweep_with_summary(tmp_path)

    assert not a.exists()
    assert b.exists() and stray.exists(), "no policy: 365 days"


def test_the_summary_says_which_horizons_each_product_got(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"runState": "P7D"})

    summary = sweep_with_summary(tmp_path)

    assert summary.policies["bronze.a"] == {
        "runState": "P7D",
        "runLogs": "P90D",
        "lineage": "P365D",
        "dlq": "P180D",
    }
    assert summary.problems == {}


# ── Dead letters are keyed by run id, not by product ────────────────────


def test_a_dead_letter_folder_follows_the_product_of_its_run(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"dlq": "P7D", "runState": "P365D"})
    _record(tmp_path, "bronze.a", "run-a", days=10)
    _record(tmp_path, "bronze.b", "run-b", days=10)
    a = _dead_letters(tmp_path, "run-a", days=10)
    b = _dead_letters(tmp_path, "run-b", days=10)

    sweep_with_summary(tmp_path)

    assert not a.exists()
    assert b.exists(), "bronze.b declared nothing: 180 days"


def test_a_dead_letter_folder_with_no_run_record_is_never_swept_earlier_than_a_declaration(
    tmp_path: Path,
) -> None:
    """Its run record is gone (run state is swept sooner than dead letters), so the owner is
    unknown: any product might have asked for the longest period, and a deletion cannot be
    taken back."""
    _policy(tmp_path, "bronze.a", {"dlq": "P365D"})
    orphan = _dead_letters(tmp_path, "run-gone", days=200)
    older = _dead_letters(tmp_path, "run-ancient", days=400)

    sweep_with_summary(tmp_path)

    assert orphan.exists(), "200 days is inside the 365 a product declared"
    assert not older.exists()


def test_an_unattributed_dead_letter_folder_keeps_the_default_when_nothing_is_longer(
    tmp_path: Path,
) -> None:
    _policy(tmp_path, "bronze.a", {"dlq": "P7D"})
    orphan = _dead_letters(tmp_path, "run-gone", days=200)

    sweep_with_summary(tmp_path)

    assert not orphan.exists(), "the default of 180 days is the longest period there is"


# ── A policy that cannot be read ────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("{not json", id="not-json"),
        pytest.param("[]", id="not-an-object"),
        pytest.param('{"runState": "30 days"}', id="bad-duration"),
        pytest.param('{"runState": 30}', id="duration-not-a-string"),
        pytest.param('{"runstate": "P365D"}', id="misspelt-key"),
        pytest.param('{"runState": "P7D", "ttl": "P1D"}', id="unknown-key"),
    ],
)
def test_an_unreadable_policy_sweeps_nothing_of_that_product(tmp_path: Path, body: str) -> None:
    """Falling back to the defaults would delete what the contract may have asked to keep."""
    _policy(tmp_path, "bronze.broken", body)
    broken_run = _record(tmp_path, "bronze.broken", "run-1", days=400)
    broken_log = _log(tmp_path, "bronze.broken", days=400)
    fine = _record(tmp_path, "bronze.plain", "run-2", days=400)

    summary = sweep_with_summary(tmp_path)

    assert broken_run.exists() and broken_log.exists()
    assert not fine.exists(), "the other products are still swept"
    assert set(summary.problems) == {"bronze.broken"}
    assert "retention.json" in summary.problems["bronze.broken"]


def test_dead_letters_of_an_unknown_owner_are_kept_while_a_policy_is_unreadable(
    tmp_path: Path,
) -> None:
    """The broken policy may be the owner's, and may name a period longer than any default."""
    _policy(tmp_path, "bronze.broken", "{not json")
    orphan = _dead_letters(tmp_path, "run-gone", days=400)

    sweep_with_summary(tmp_path)

    assert orphan.exists()


def test_a_policy_bigger_than_any_retention_block_is_refused(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.big", '{"runState": "P7D"}' + " " * 70_000)
    record = _record(tmp_path, "bronze.big", "run-1", days=400)

    summary = sweep_with_summary(tmp_path)

    assert record.exists()
    assert "bronze.big" in summary.problems


# ── A link is aged by its own time ──────────────────────────────────────

needs_link_times = pytest.mark.skipif(
    os.utime not in os.supports_follow_symlinks,
    reason="this platform cannot set the time of a link itself",
)


def _link_to(target: Path, link: Path, *, days: float) -> Path:
    """``link`` -> ``target``, with the link's own modification time ``days`` ago."""
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    then = time.time() - days * DAY
    os.utime(link, (then, then), follow_symlinks=False)
    return link


@needs_link_times
def test_a_new_link_to_an_old_file_is_kept(tmp_path: Path) -> None:
    """The link was made yesterday; the file it points at is a year old. Aged by its target the
    link went at once."""
    target = _aged(tmp_path / "elsewhere" / "old.json", days=400)
    link = _link_to(
        target, tmp_path / "state" / "runs" / "bronze.a" / "ingest" / "runs" / "run-1.json", days=1
    )

    sweep_with_summary(tmp_path / "state")

    assert link.is_symlink()
    assert target.exists()


@needs_link_times
def test_an_old_link_goes_and_the_file_it_points_at_stays(tmp_path: Path) -> None:
    target = _aged(tmp_path / "elsewhere" / "new.json", days=1)
    link = _link_to(
        target, tmp_path / "state" / "runs" / "bronze.a" / "ingest" / "runs" / "run-1.json", days=90
    )
    freed = os.lstat(link).st_size

    summary = sweep_with_summary(tmp_path / "state")

    assert not link.is_symlink()
    assert target.exists()
    assert summary.deleted_paths == [str(link)]
    assert summary.bytes_freed == freed, "the link's own size, not the size of what it points at"


def test_a_category_folder_that_is_a_link_is_followed_and_the_report_names_it(
    tmp_path: Path,
) -> None:
    """State kept on another volume is the operator's own arrangement, so the sweep follows it.
    A link planted in its place would be followed the same way, so the report says so."""
    elsewhere = tmp_path / "volume" / "runs"
    record = _aged(elsewhere / "bronze.a" / "ingest" / "runs" / "run-1.json", days=40)
    state = tmp_path / "state"
    state.mkdir()
    (state / "runs").symlink_to(elsewhere, target_is_directory=True)

    summary = sweep_with_summary(state)

    assert not record.exists()
    assert summary.followed_links == {"runs": str(elsewhere)}


def test_a_state_root_with_no_links_reports_none(tmp_path: Path) -> None:
    _record(tmp_path, "bronze.a", "run-1", days=40)

    assert sweep_with_summary(tmp_path).followed_links == {}


# ── Never leave the product's own folder ────────────────────────────────


def test_a_product_folder_that_is_a_link_is_not_entered(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    victim = _aged(outside / "keep.json", days=900)
    state = tmp_path / "state"
    (state / "runs").mkdir(parents=True)
    (state / "runs" / "bronze.linked").symlink_to(outside, target_is_directory=True)
    (state / "logs").mkdir()
    (state / "logs" / "bronze.linked").symlink_to(outside, target_is_directory=True)
    _policy(state, "bronze.linked", {"runState": "PT1H", "runLogs": "PT1H"})

    sweep_with_summary(state)

    assert victim.exists()


def test_a_policy_folder_that_is_a_link_is_read_through(tmp_path: Path) -> None:
    """Reading a period reaches no file the sweep deletes, so a link there is followed: a
    declaration kept behind a link must not be mistaken for none, and its product swept at the
    defaults."""
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "retention.json").write_text('{"runState": "P365D"}', encoding="utf-8")
    state = tmp_path / "state"
    (state / "policies").mkdir(parents=True)
    (state / "policies" / "bronze.linked").symlink_to(other, target_is_directory=True)
    record = _record(state, "bronze.linked", "run-1", days=100)

    summary = sweep_with_summary(state)

    assert summary.policies["bronze.linked"]["runState"] == "P365D"
    assert record.exists(), "the contract asked for a year; the default of 30 days is not it"


def test_a_policies_folder_that_is_a_link_is_read_through(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    _policy(shared.parent, "shared", {})  # makes shared/policies; unused
    real = tmp_path / "real-policies" / "bronze.a"
    real.mkdir(parents=True)
    (real / "retention.json").write_text('{"runState": "P365D"}', encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    (state / "policies").symlink_to(tmp_path / "real-policies", target_is_directory=True)
    record = _record(state, "bronze.a", "run-1", days=100)

    summary = sweep_with_summary(state)

    assert summary.policies["bronze.a"]["runState"] == "P365D"
    assert record.exists()


def test_a_policy_that_is_a_link_to_nothing_is_a_problem(tmp_path: Path) -> None:
    folder = tmp_path / "policies" / "bronze.a"
    folder.mkdir(parents=True)
    (folder / "retention.json").symlink_to(tmp_path / "gone.json")
    record = _record(tmp_path, "bronze.a", "run-1", days=400)

    summary = sweep_with_summary(tmp_path)

    assert record.exists()
    assert "link to nothing" in summary.problems["bronze.a"]


def test_a_stray_file_where_a_products_policy_folder_should_be_is_a_problem(
    tmp_path: Path,
) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "bronze.a").write_text("not a folder", encoding="utf-8")
    (tmp_path / "policies" / "README.md").write_text("unrelated", encoding="utf-8")
    (tmp_path / "policies" / ".DS_Store").write_bytes(b"\x00")
    record = _record(tmp_path, "bronze.a", "run-1", days=400)

    summary = sweep_with_summary(tmp_path)

    assert record.exists(), "a product whose declaration may be hidden is not swept"
    assert set(summary.problems) == {
        "bronze.a"
    }, "a file no product's folder shares a name with is not one"


@pytest.mark.parametrize("period", ["P99999999999Y", "P999999999999D", "P3000000Y"])
def test_a_period_no_timedelta_holds_is_a_problem_and_not_a_crash(
    tmp_path: Path, period: str
) -> None:
    _policy(tmp_path, "bronze.huge", {"runState": period})
    huge = _record(tmp_path, "bronze.huge", "run-1", days=400)
    fine = _record(tmp_path, "bronze.plain", "run-2", days=400)

    summary = sweep_with_summary(tmp_path)

    assert huge.exists() and not fine.exists(), "the other products are still swept"
    assert "out of range" in summary.problems["bronze.huge"]


def test_parse_iso_duration_names_a_period_out_of_range_as_a_value_error() -> None:
    from fluid_build.build_runners._retention import parse_iso_duration

    with pytest.raises(ValueError, match="out of range"):
        parse_iso_duration("P99999999999Y")


needs_permissions = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="a folder mode keeps nobody out on Windows, or from root",
)


@needs_permissions
def test_a_policy_folder_the_sweep_may_not_open_is_a_problem(tmp_path: Path) -> None:
    """``os.path.lexists`` answers False when the folder cannot be searched, which read as "the
    product has no policy" and swept it at the defaults."""
    _policy(tmp_path, "bronze.locked", {"runState": "P9000D"})
    record = _record(tmp_path, "bronze.locked", "run-1", days=400)
    (tmp_path / "policies" / "bronze.locked").chmod(0)
    try:
        summary = sweep_with_summary(tmp_path)
    finally:
        (tmp_path / "policies" / "bronze.locked").chmod(0o755)

    assert record.exists()
    assert "cannot be read" in summary.problems["bronze.locked"]
    assert "bronze.locked" not in summary.swept_at_defaults


@needs_permissions
def test_policies_that_cannot_be_listed_stop_the_whole_sweep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Which product declared what is unknown, so no deletion is safe."""
    _policy(tmp_path, "bronze.a", {"runState": "P9000D"})
    old = _record(tmp_path, "bronze.a", "run-1", days=400)
    other = _record(tmp_path, "bronze.b", "run-2", days=400)
    (tmp_path / "policies").chmod(0)
    try:
        code = _sweep(tmp_path)
    finally:
        (tmp_path / "policies").chmod(0o755)

    assert code == 1
    assert old.exists() and other.exists()
    report = json.loads(capsys.readouterr().out)
    assert list(report["problems"]) == ["policies/"]
    assert report["deleted_paths"] == []


@needs_permissions
def test_a_product_folder_the_sweep_may_not_list_does_not_stop_the_others(
    tmp_path: Path,
) -> None:
    locked = _record(tmp_path, "bronze.a", "run-1", days=400)
    other = _record(tmp_path, "bronze.z", "run-2", days=400)
    (tmp_path / "runs" / "bronze.a").chmod(0)
    try:
        sweep_with_summary(tmp_path)
    finally:
        (tmp_path / "runs" / "bronze.a").chmod(0o755)

    assert locked.exists(), "what cannot be listed is not swept"
    assert not other.exists()


def test_run_records_are_not_indexed_when_there_are_no_dead_letters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners import _retention

    calls: list = []
    monkeypatch.setattr(_retention, "run_owners", lambda root: calls.append(root) or {})
    _record(tmp_path, "bronze.a", "run-1", days=400)

    sweep_with_summary(tmp_path)
    assert calls == []

    _dead_letters(tmp_path, "run-1", days=1)
    sweep_with_summary(tmp_path)
    assert len(calls) == 1


# ── What policy-apply writes is what the sweep reads ────────────────────


def test_the_file_policy_apply_writes_is_the_one_the_sweep_reads(tmp_path: Path) -> None:
    from fluid_build.cli._acquisition_stage_ext import policy_apply_acquisition

    contract = {
        "id": "bronze.orders",
        "retention": {"runState": "P5D", "dlq": "P400D"},
        "builds": [{"id": "ingest", "pattern": "acquisition", "engine": "duckdb"}],
    }
    policy_apply_acquisition(contract, tmp_path)
    state = tmp_path / ".fluid"
    old = _record(state, "bronze.orders", "run-1", days=6)
    fresh = _record(state, "bronze.orders", "run-2", days=2)

    summary = sweep_with_summary(state)

    assert not old.exists() and fresh.exists()
    assert summary.policies["bronze.orders"]["dlq"] == "P400D"


# ── The sweep a script calls without a policy keeps working ─────────────


def test_sweep_all_without_policies_is_the_old_fixed_sweep(tmp_path: Path) -> None:
    old = _record(tmp_path, "bronze.a", "run-1", days=31)
    fresh = _record(tmp_path, "bronze.a", "run-2", days=29)

    results = sweep_all(tmp_path, RetentionConfig.from_dict(None))

    assert not old.exists() and fresh.exists()
    assert set(results) == {"run_state", "run_logs", "lineage", "dlq"}


# ── The command ─────────────────────────────────────────────────────────


def _sweep(state: Path, *, as_json: bool = True) -> int:
    args = SimpleNamespace(state_root=str(state), json=as_json)
    return _cli._run_retention_sweep(args, logger=None)  # type: ignore[arg-type]


def test_the_command_prints_the_policies_and_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _policy(tmp_path, "bronze.a", {"runState": "P7D"})
    _record(tmp_path, "bronze.a", "run-1", days=10)

    assert _sweep(tmp_path) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["policies"]["bronze.a"]["runState"] == "P7D"
    assert report["by_category"]["run_state"] == 1
    assert report["problems"] == {}


def test_the_command_exits_1_and_names_the_product_of_an_unreadable_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _policy(tmp_path, "bronze.broken", "{not json")
    plain = _record(tmp_path, "bronze.plain", "run-1", days=400)

    assert _sweep(tmp_path) == 1

    report = json.loads(capsys.readouterr().out)
    assert list(report["problems"]) == ["bronze.broken"]
    assert not plain.exists(), "the sweep still ran for the products it could read"


def test_the_command_names_the_products_it_swept_at_the_defaults(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A contract that declared a retention but never ran ``fluid policy-apply`` has no policy
    file: the output says which products had none, so that is visible and not a silent default."""
    _policy(tmp_path, "bronze.a", {"runState": "P7D"})
    _record(tmp_path, "bronze.a", "run-1", days=1)
    _record(tmp_path, "bronze.b", "run-2", days=1)
    _log(tmp_path, "bronze.c", days=1)

    assert _sweep(tmp_path) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["swept_at_defaults"] == ["bronze.b", "bronze.c"]


def test_an_empty_state_root_is_not_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _sweep(tmp_path / "missing") == 0
    report: Optional[Dict[str, Any]] = json.loads(capsys.readouterr().out)
    assert report is not None and report["deleted_paths"] == []


# ── The contract is the declaration: `fluid policy-apply` is not in every flow ──


def _contract_file(
    folder: Path, product: str, retention: Any, *, name: str = "contract.fluid.yaml"
) -> Path:
    import yaml

    body: Dict[str, Any] = {"fluidVersion": "0.7.5", "kind": "DataProduct", "id": product}
    if retention is not None:
        body["retention"] = retention
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(yaml.safe_dump(body), encoding="utf-8")
    return path


def _sweep_in(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, *contracts: Path, bare: bool = False
) -> int:
    """The command, run in ``workspace``. ``bare`` leaves ``--state-root`` out: the root is the
    workspace's own ``.fluid`` and the contract there is read. Otherwise the root is named, and
    only the contracts named here are read."""
    monkeypatch.chdir(workspace)
    args = SimpleNamespace(
        state_root=None if bare else str(workspace / ".fluid"),
        json=True,
        contracts=[str(c) for c in contracts],
    )
    return _cli._run_retention_sweep(args, logger=None)  # type: ignore[arg-type]


def test_a_state_root_with_no_policies_folder_is_swept(tmp_path: Path) -> None:
    old = _record(tmp_path, "bronze.a", "run-1", days=400)

    summary = sweep_with_summary(tmp_path)

    assert not old.exists() and summary.problems == {}


def test_the_contract_in_the_working_folder_sets_the_retention_of_its_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bare command, run where the contract is: nothing wrote a policy file, because
    `fluid generate artifacts` + `fluid policy-apply` carry no contract."""
    _contract_file(tmp_path, "bronze.a", {"runState": "P365D"})
    kept = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)
    gone = _record(tmp_path / ".fluid", "bronze.b", "run-2", days=100)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 0

    assert kept.exists(), "the contract asked for a year"
    assert not gone.exists(), "a product with no declaration keeps the default of 30 days"
    report = json.loads(capsys.readouterr().out)
    assert report["policies"]["bronze.a"]["runState"] == "P365D"
    assert report["policy_sources"]["bronze.a"].endswith("contract.fluid.yaml")


def test_a_contract_with_a_refused_retention_block_sweeps_nothing_of_its_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_file(tmp_path, "bronze.a", {"runState": "a year"})
    broken = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=400)
    fine = _record(tmp_path / ".fluid", "bronze.b", "run-2", days=400)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    assert broken.exists() and not fine.exists()
    assert "bronze.a" in json.loads(capsys.readouterr().out)["problems"]


@pytest.mark.parametrize(
    "text",
    ["id: [unclosed", "kind: DataProduct\n", "- just\n- a list\n"],
    ids=["yaml", "no-id", "list"],
)
def test_a_contract_that_cannot_be_read_stops_the_whole_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    """Which product it declares, and what, is unknown: no deletion is safe."""
    (tmp_path / "contract.fluid.yaml").write_text(text, encoding="utf-8")
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=400)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    assert record.exists()
    assert json.loads(capsys.readouterr().out)["deleted_paths"] == []


# ── A contract and its policy file are two copies of one declaration ────


def test_a_contract_and_a_policy_file_that_agree_are_one_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = _contract_file(tmp_path / "elsewhere", "bronze.a", {"runState": "P365D"})
    _policy(tmp_path / ".fluid", "bronze.a", {"runState": "P365D"})
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, named) == 0

    assert record.exists()


def test_a_named_contract_and_a_policy_file_that_disagree_leave_the_product_unswept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Which is stale (a file written before the contract changed, or a contract read without
    its overlays) is not for the sweep to guess: it deletes."""
    named = _contract_file(tmp_path / "elsewhere", "bronze.a", {"runState": "P365D"})
    _policy(tmp_path / ".fluid", "bronze.a", {"runState": "P7D"})
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, named) == 1

    assert record.exists()
    why = json.loads(capsys.readouterr().out)["problems"]["bronze.a"]
    assert "runState P365D" in why and "runState P7D" in why and "fluid policy-apply" in why


def test_a_contract_that_declares_nothing_beside_a_policy_file_that_does_is_a_disagreement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contract that dropped its block, while the file an earlier policy-apply wrote goes on
    holding the product to the old period."""
    named = _contract_file(tmp_path / "elsewhere", "bronze.a", None)
    _policy(tmp_path / ".fluid", "bronze.a", {"runState": "P3650D"})
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, named) == 1

    assert record.exists()


def test_two_contracts_for_one_product_leave_it_unswept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    one = _contract_file(tmp_path / "one", "bronze.a", {"runState": "P3650D"})
    two = _contract_file(tmp_path / "two", "bronze.a", None)
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, one, two) == 1

    assert record.exists()
    assert (
        "declared by two contracts" in json.loads(capsys.readouterr().out)["problems"]["bronze.a"]
    )


def test_a_key_given_twice_in_a_contract_stops_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YAML takes the last of two ``retention`` keys silently; which one was meant is unknown."""
    (tmp_path / "contract.fluid.yaml").write_text(
        "id: bronze.a\nretention:\n  runState: P3650D\nretention:\n  runState: P1D\n",
        encoding="utf-8",
    )
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    assert record.exists()


def test_the_report_survives_a_key_that_looks_like_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_file(tmp_path, "bronze.a", {"[/x]": "P1D"})
    monkeypatch.chdir(tmp_path)
    args = SimpleNamespace(state_root=None, json=False, contracts=[])

    assert _cli._run_retention_sweep(args, logger=None) == 1  # type: ignore[arg-type]

    out = capsys.readouterr().out
    assert "Not swept" in out and "[/x]" in out


# ── What cannot be read or aged is kept, and the rest is still swept ────


def test_a_folder_that_differs_from_a_declared_product_only_in_case_is_not_swept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a case-insensitive file system ``runs/Foo`` is ``runs/foo``: matching the name
    exactly swept it at the defaults, sooner than the contract of ``foo`` declared."""
    _contract_file(tmp_path, "foo", {"runState": "P3650D"})
    record = _record(tmp_path / ".fluid", "Foo", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    assert record.exists()
    assert "except for case" in json.loads(capsys.readouterr().out)["problems"]["Foo"]


def test_a_policy_for_a_name_that_differs_only_in_case_from_a_folder_is_not_swept(
    tmp_path: Path,
) -> None:
    _policy(tmp_path, "Foo", {"runState": "P3650D"})
    record = _record(tmp_path, "foo", "run-1", days=100)

    summary = sweep_with_summary(tmp_path)

    assert record.exists() and "except for case" in summary.problems["foo"]


@needs_permissions
def test_a_link_into_a_place_nobody_may_enter_does_not_stop_the_sweep(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "x").write_text("x", encoding="utf-8")
    (tmp_path / "runs" / "bronze.a" / "ingest" / "runs").mkdir(parents=True)
    (tmp_path / "runs" / "bronze.a" / "ingest" / "runs" / "lnk").symlink_to(locked / "x")
    (tmp_path / "runs" / "lnk").symlink_to(locked / "x")
    locked.chmod(0)
    other = _record(tmp_path, "bronze.z", "run-1", days=400)
    try:
        sweep_with_summary(tmp_path)
    finally:
        locked.chmod(0o755)

    assert not other.exists(), "the products after the link are still swept"


def test_a_path_that_cannot_be_followed_does_not_stop_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    poison = _aged(tmp_path / "runs" / "bronze.a" / "ingest" / "runs" / "poison", days=400)
    kept = _record(tmp_path, "bronze.a", "run-1", days=400)
    other = _record(tmp_path, "bronze.z", "run-2", days=400)
    real = Path.is_file

    def is_file(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self.name == "poison":
            raise OSError(errno.ENAMETOOLONG, "File name too long")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)

    sweep_with_summary(tmp_path)

    assert poison.exists(), "what cannot be followed is kept"
    assert not kept.exists() and not other.exists()


def test_a_time_no_datetime_holds_keeps_the_file() -> None:
    from datetime import datetime, timedelta, timezone

    from fluid_build.build_runners._retention import _is_older_than

    class Far:
        def __init__(self, mtime: float) -> None:
            self.mtime = mtime

        def lstat(self) -> Any:
            return SimpleNamespace(st_mtime=self.mtime)

    now = datetime.now(timezone.utc)
    for mtime in (2**40, -(2**40), 1e300):
        assert _is_older_than(Far(mtime), timedelta(days=1), now) is False  # type: ignore[arg-type]


def test_a_contract_picked_up_from_the_working_folder_must_agree_with_the_policy_file_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Named or picked up, a contract and a policy file that differ are not settled by
    guessing which one is stale."""
    _contract_file(tmp_path, "bronze.a", {"runState": "P400D"})
    _policy(tmp_path / ".fluid", "bronze.a", {"runState": "P10D"})
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=40)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    assert record.exists(), "P10D would have deleted it, P400D keeps it: neither is taken"


def test_a_contract_that_is_a_link_stops_the_sweep_until_it_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It is not read on its own, and what is not read cannot be declared: its product would
    fall to the defaults without anyone being told."""
    real = _contract_file(tmp_path / "elsewhere", "bronze.a", {"runState": "P3650D"})
    (tmp_path / "contract.fluid.yaml").symlink_to(real)
    record = _record(tmp_path / ".fluid", "bronze.a", "run-1", days=100)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    report = json.loads(capsys.readouterr().out)
    assert record.exists() and report["deleted_paths"] == []
    assert (
        report["swept_at_defaults"] == []
    ), "nothing was swept, so nothing was swept at the defaults"
    assert "is a link" in " ".join(report["problems"].values())

    assert _sweep_in(tmp_path, monkeypatch, tmp_path / "contract.fluid.yaml") == 0
    assert record.exists(), "named, it is read: the year it declares holds"


# ── A product whose declaration cannot be settled has no case variant that can be ──


@pytest.mark.parametrize(
    "why",
    ["a refused block", "a policy file that is not JSON", "two contracts"],
)
def test_a_case_variant_folder_of_a_product_whose_declaration_is_refused_is_not_swept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], why: str
) -> None:
    contracts: list = []
    if why == "a refused block":
        contracts = [_contract_file(tmp_path / "one", "foo", {"runState": "garbage"})]
    elif why == "a policy file that is not JSON":
        _policy(tmp_path / ".fluid", "foo", "{not json")
    else:
        contracts = [
            _contract_file(tmp_path / "one", "foo", {"runState": "P3650D"}),
            _contract_file(tmp_path / "two", "foo", None),
        ]
    record = _record(tmp_path / ".fluid", "Foo", "run-1", days=40)
    letters = _dead_letters(tmp_path / ".fluid", "run-1", days=400)

    assert _sweep_in(tmp_path, monkeypatch, *contracts) == 1

    assert record.exists() and letters.exists()
    report = json.loads(capsys.readouterr().out)
    assert "except for case" in report["problems"]["Foo"]
    assert "Foo" not in report["swept_at_defaults"]


def test_a_stray_file_named_like_a_product_up_to_case_is_a_problem(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "Foo").write_text("not a folder", encoding="utf-8")
    record = _record(tmp_path, "foo", "run-1", days=400)

    summary = sweep_with_summary(tmp_path)

    assert record.exists() and "Foo" in summary.problems


def test_two_declarations_that_differ_only_in_case_leave_the_product_unswept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One product on a case-insensitive file system, and nothing says which spelling is meant."""
    _contract_file(tmp_path, "Foo", {"runState": "P5D"})
    _policy(tmp_path / ".fluid", "foo", {"runState": "P90D"})
    record = _record(tmp_path / ".fluid", "Foo", "run-1", days=20)

    assert _sweep_in(tmp_path, monkeypatch, bare=True) == 1

    assert record.exists(), "P5D would have deleted it, P90D keeps it: neither is taken"


def test_a_blocked_sweep_reports_no_horizon_as_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_file(tmp_path / "ok", "bronze.a", {"runState": "P365D"})
    broken = tmp_path / "broken.yaml"
    broken.write_text("id: [unclosed", encoding="utf-8")

    assert _sweep_in(tmp_path, monkeypatch, tmp_path / "ok" / "contract.fluid.yaml", broken) == 1

    report = json.loads(capsys.readouterr().out)
    assert report["policies"] == {} and report["policy_sources"] == {}
    assert report["deleted_paths"] == [] and report["problems"]
