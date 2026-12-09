# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The check of a masked expose follows the write, not a path derived from the binding.

``test_local_masking_refusal`` pins the main shape: a SQL build writes the expose at its
declared path. These tests pin what the first version of that check missed, and what the
provider promises beyond it:

* the file checked is the one the write puts in place: a parquet binding whose path ends in
  ``.csv`` or has no suffix is written at that path as it is declared;
* every masked local expose the provider writes is checked, whatever backs it: a SQL build's
  output, a copy of an input table that is named like the expose, or an explicit
  ``source_table``;
* a refusal leaves every masked target as it was, and writes no preview;
* the direct API (a contract as the plan, ``render``, actions with no contract) is checked too;
* validate and plan say what the apply checks as a note, which ``--strict`` never counts.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.providers.local.local import LocalProvider
from fluid_build.providers.local.planner import (
    LocalPlanError,
    local_masking_exposes,
    plan_actions,
)
from tests.providers.test_local_masking_refusal import (
    CODE,
    HASHED_SQL,
    OLD_TARGET,
    PLAIN_SQL,
    VALUE,
    _contract,
    _flat,
    _fluid,
    _members_csv,
    _out_files,
    _product,
    _raised,
    _sql_build,
)

pytestmark = pytest.mark.unit


def _second_expose(contract: Dict[str, Any], expose_id: str, path: str, **extra: Any) -> None:
    expose = copy.deepcopy(contract["exposes"][0])
    expose["exposeId"] = expose_id
    expose["binding"] = {"platform": "local", "format": "csv", "location": {"path": path}}
    expose.update(extra)
    contract["exposes"].append(expose)


def _parquet_declared_at(path: str) -> Dict[str, Any]:
    """A parquet binding whose path is not a ``.parquet`` one; the SQL does not treat the column."""
    contract = _contract(_sql_build(PLAIN_SQL), fmt="parquet", strategy="hash")
    contract["exposes"][0]["binding"]["location"]["path"] = path
    return contract


def _named_like_input() -> Dict[str, Any]:
    """The build is treated and writes ``members``; ``members_raw`` is no build's output, but it
    is the name of the build's input table, so the planner copies the raw table to its file."""
    contract = _contract(_sql_build(HASHED_SQL), strategy="hash")
    _second_expose(contract, "members_raw", "runtime/out/raw_copy.csv")
    return contract


def _two_masked_second_unshaped() -> Dict[str, Any]:
    contract = _contract(_sql_build(HASHED_SQL), strategy="hash")
    second = copy.deepcopy(contract["builds"][0])
    second["id"] = "members_two"
    second["properties"]["sql"] = PLAIN_SQL + "\n"
    second["outputs"] = ["members2"]
    contract["builds"].append(second)
    _second_expose(contract, "members2", "runtime/out/members2.csv")
    return contract


# ── the checked file is the one the write puts in place ─────────────────────


@pytest.mark.parametrize("path", ["runtime/out/members.csv", "runtime/out/members"])
def test_a_parquet_binding_at_a_path_that_is_not_parquet_is_checked_where_it_is_written(
    tmp_path: Path, path: str
) -> None:
    _product(tmp_path, _parquet_declared_at(path))

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert "deployed successfully" not in output
    assert "email (hash)" in output and VALUE not in output
    assert _out_files(tmp_path) == []


def test_a_plan_json_replay_of_that_contract_is_checked_too(tmp_path: Path) -> None:
    _product(tmp_path, _parquet_declared_at("runtime/out/members.csv"))
    assert _fluid(tmp_path, "plan", "contract.fluid.yaml", "--out", "plan.json").returncode == 0

    run = _fluid(tmp_path, "apply", "plan.json", "--yes")

    assert run.returncode != 0, run.stdout + run.stderr
    assert _out_files(tmp_path) == []


def test_a_parquet_binding_whose_sql_treats_the_column_still_applies(tmp_path: Path) -> None:
    contract = _parquet_declared_at("runtime/out/members.csv")
    contract["builds"][0]["properties"]["sql"] = HASHED_SQL + "\n"
    _product(tmp_path, contract)

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    assert run.returncode == 0, run.stdout + run.stderr
    assert (tmp_path / "runtime" / "out" / "members.csv").is_file()


# ── every masked expose the provider writes ─────────────────────────────────


def _all_out_text(root: Path) -> str:
    out = root / "runtime" / "out"
    return (
        " ".join(
            p.read_text(encoding="utf-8", errors="replace") for p in out.rglob("*") if p.is_file()
        )
        if out.exists()
        else ""
    )


def test_an_expose_named_like_an_input_table_is_checked(tmp_path: Path) -> None:
    # The expose id is the name of the build's input table, so the planner copies the raw table
    # to its file.
    _product(tmp_path, _named_like_input())

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert "deployed successfully" not in output
    assert "raw_copy.csv" not in _out_files(tmp_path)
    assert VALUE not in _all_out_text(tmp_path) and VALUE not in output


def _copy_of_an_input(masked: bool) -> Dict[str, Any]:
    """The treated build, and a second expose copied from the build's input table by name of
    its ``source_table`` (not schema-valid in a contract file: the provider is called directly)."""
    contract = _contract(_sql_build(HASHED_SQL), strategy="hash")
    _second_expose(contract, "members_copy", "runtime/out/copy.csv", source_table="members_raw")
    if not masked:
        del contract["exposes"][1]["policy"]
    return contract


def test_a_copy_from_a_source_table_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _copy_of_an_input(masked=True)
    provider = _direct(tmp_path, monkeypatch, contract)

    for run in (
        lambda: provider.apply(actions=provider.plan(contract)),
        lambda: provider.apply(actions=provider.plan(contract), contract=contract),
    ):
        raised = _raised(run)
        assert raised.code == CODE and "'members_copy'" in raised.what
        assert _out_files(tmp_path) == []


def test_a_copy_from_a_source_table_that_declares_no_masking_applies_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _copy_of_an_input(masked=False)
    provider = _direct(tmp_path, monkeypatch, contract)

    result = provider.apply(actions=provider.plan(contract))

    assert result["failed"] == 0
    assert (tmp_path / "runtime" / "out" / "copy.csv").is_file()


def test_the_planner_decision_covers_an_expose_copied_from_an_input_table() -> None:
    found = local_masking_exposes(_named_like_input())
    assert [item.expose_id for item in found] == ["members", "members_raw"]


def test_a_copied_input_with_a_rule_that_has_no_shape_is_refused_everywhere(
    tmp_path: Path,
) -> None:
    contract = _named_like_input()
    contract["exposes"][1]["policy"]["privacy"]["masking"] = [
        {"column": "member_id", "strategy": "scale"}
    ]
    assert _raised(lambda: plan_actions(contract)).code == CODE
    _product(tmp_path, contract)
    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ):
        run = _fluid(tmp_path, *argv)
        assert run.returncode != 0, f"{argv[0]}: {run.stdout + run.stderr}"
    assert _out_files(tmp_path) == []


def test_a_materialize_action_carries_the_masking_of_its_expose() -> None:
    actions = plan_actions(_named_like_input())
    by_id = {a["resource_id"]: a for a in actions if a["op"] == "materialize"}
    # The expose is named like the build's input table: its action has an id of its own.
    assert by_id["members_raw__expose"]["payload"]["expose_id"] == "members_raw"
    assert by_id["members_raw__expose"]["payload"]["masking"] == [
        {"column": "email", "strategy": "hash"}
    ]
    assert by_id["members"]["payload"]["masking"] == [{"column": "email", "strategy": "hash"}]


# ── a refusal leaves every masked target as it was ──────────────────────────


def test_a_second_masked_expose_that_fails_leaves_the_first_where_it_was(tmp_path: Path) -> None:
    _product(tmp_path, _two_masked_second_unshaped())
    old = tmp_path / "runtime" / "out" / "members.csv"
    old.parent.mkdir(parents=True)
    old.write_bytes(OLD_TARGET)

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert "expose 'members2'" in output
    assert old.read_bytes() == OLD_TARGET
    assert _out_files(tmp_path) == ["members.csv"]  # no second file, no preview, no temp sibling


def test_two_masked_exposes_that_pass_are_both_put_in_place_with_their_previews(
    tmp_path: Path,
) -> None:
    contract = _two_masked_second_unshaped()
    contract["builds"][1]["properties"]["sql"] = HASHED_SQL + "\n"
    _product(tmp_path, contract)

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    assert run.returncode == 0, run.stdout + run.stderr
    names = _out_files(tmp_path)
    assert {"members.csv", "members2.csv"} <= set(names)
    assert len([n for n in names if n.startswith("preview_")]) == 2, names
    assert not [n for n in names if n.startswith("tmp_")]


# ── an Iceberg expose that declares masking ─────────────────────────────────


def _masked_iceberg_beside_a_masked_file() -> Dict[str, Any]:
    """A publishable Iceberg expose that declares masking, then a masked file expose."""
    contract = _two_masked_second_unshaped()
    contract["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "iceberg",
        "location": {
            "catalog": "rest",
            "uri": "http://127.0.0.1:8181",
            "warehouse": "library",
            "database": "iceberg",
            "schema": "library",
            "table": "members",
        },
    }
    return contract


def test_a_masked_iceberg_expose_is_refused_before_any_file_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers.local import iceberg_publish

    monkeypatch.setattr(iceberg_publish.importlib.util, "find_spec", lambda name: object())
    contract = _masked_iceberg_beside_a_masked_file()
    _product(tmp_path, contract)

    with pytest.raises(LocalPlanError) as planned:
        plan_actions(contract)
    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    assert "policy.privacy.masking" in planned.value.what + planned.value.why
    assert run.returncode != 0, run.stdout + run.stderr
    assert _out_files(tmp_path) == []


# ── the direct API ──────────────────────────────────────────────────────────


def _direct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contract: Dict[str, Any]) -> Any:
    monkeypatch.chdir(tmp_path)
    _members_csv(tmp_path)
    return LocalProvider(project="t", region="local", anchor_dir=tmp_path)


@pytest.mark.parametrize("how", ["plan-is-contract", "render", "actions-only"])
def test_the_direct_api_checks_a_masked_expose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    provider = _direct(tmp_path, monkeypatch, contract)

    def run() -> Any:
        if how == "plan-is-contract":
            return provider.apply(plan=contract)
        if how == "render":
            return provider.render(contract)
        return provider.apply(actions=provider.plan(contract))

    raised = _raised(run)

    assert raised.code == CODE and "email (hash)" in raised.what
    assert _out_files(tmp_path) == []


def _edited_materialize_masking(provider: LocalProvider, contract: Dict[str, Any]) -> Any:
    actions = provider.plan(contract)
    for action in actions:
        if action.get("op") == "materialize" and "masking" in (action.get("payload") or {}):
            action["payload"]["masking"] = [{"column": "email", "strategy": "hash"}]
    return actions


def test_the_direct_api_uses_the_contract_rules_over_an_edited_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(_sql_build(HASHED_SQL), strategy="mask")  # SQL hashes; rule says mask
    provider = _direct(tmp_path, monkeypatch, contract)
    actions = _edited_materialize_masking(provider, contract)

    raised = _raised(lambda: provider.apply(actions=actions, plan={"contract": contract}))

    assert raised.code == CODE
    assert _out_files(tmp_path) == []


def test_the_direct_api_applies_an_unedited_action_with_a_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(_sql_build(HASHED_SQL), strategy="hash")
    provider = _direct(tmp_path, monkeypatch, contract)

    result = provider.apply(actions=provider.plan(contract), plan={"contract": contract})

    assert result["failed"] == 0
    assert (tmp_path / "runtime" / "out" / "members.csv").is_file()


def test_the_direct_api_still_writes_a_treated_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(_sql_build(HASHED_SQL), strategy="hash")
    provider = _direct(tmp_path, monkeypatch, contract)

    for result in (
        provider.apply(plan=contract),
        provider.render(contract),
        provider.apply(actions=provider.plan(contract)),
    ):
        assert result["failed"] == 0
    assert (tmp_path / "runtime" / "out" / "members.csv").is_file()


# ── validate and plan: a note, never a warning ──────────────────────────────


def _validate_json(tmp_path: Path, *extra: str) -> Any:
    run = _fluid(
        tmp_path, "validate", "contract.fluid.yaml", "--offline", "--format", "json", *extra
    )
    return run, json.loads(run.stdout[run.stdout.index("{") :])


@pytest.mark.parametrize("strategy", ["hash", "mask"])
def test_validate_gives_a_note_and_strict_validate_exits_zero(
    tmp_path: Path, strategy: str
) -> None:
    _product(tmp_path, _contract(_sql_build(PLAIN_SQL), strategy=strategy))

    run, report = _validate_json(tmp_path, "--strict")

    assert run.returncode == 0, run.stdout + run.stderr
    assert report["valid"] is True
    assert not any("policy.privacy.masking" in w for w in report.get("warnings") or [])
    notes = [n for n in report.get("notes") or [] if "policy.privacy.masking" in n]
    assert (
        len(notes) == 1 and f"email ({strategy})" in notes[0] and "local apply checks" in notes[0]
    )
    assert "warn" not in notes[0].lower()


def test_validate_still_errors_on_a_rule_with_no_shape(tmp_path: Path) -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy="shift")
    contract["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": "shift"}
    ]
    _product(tmp_path, contract)

    run, report = _validate_json(tmp_path)

    assert run.returncode != 0 and report["valid"] is False
    assert any("email (shift)" in e for e in report["errors"])


def test_the_note_names_an_input_copy_too(tmp_path: Path) -> None:
    _product(tmp_path, _named_like_input())

    _run, report = _validate_json(tmp_path)

    notes = " ".join(report.get("notes") or [])
    assert "'members_raw'" in notes and "'members'" in notes


# ── the build mode's refusal points at what works ───────────────────────────


def test_the_amend_and_build_refusal_does_not_send_the_user_to_the_sql(tmp_path: Path) -> None:
    _product(tmp_path, _contract(_sql_build(HASHED_SQL), strategy="hash"))

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")

    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert "MaskingNotAppliedError" in output
    assert "default fluid apply" in output and "remove the masking rule" in output
    assert "Write the masking into the build's SQL" not in output


def test_a_masked_expose_declared_at_a_path_that_cannot_be_read_is_refused_by_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    contract["exposes"][0]["binding"]["location"]["path"] = "runtime/out/a\x00b.csv"
    provider = _direct(tmp_path, monkeypatch, contract)
    actions = [
        {"op": "execute_sql", "sql": "SELECT 1 AS email", "output_table": "t1"},
        {
            "op": "materialize",
            "resource_id": "members",
            "path": "runtime/out/a\x00b.csv",
            "source_table": "t1",
        },
    ]

    result = provider.apply(actions=actions, plan={"contract": contract})

    # The masking planning skips a path it cannot resolve; the path refusal of the write
    # decides, and it fires before the masking check, so nothing is written.
    assert result["failed"] >= 1
    error = result["results"][-1]["error"]
    assert "cannot be read as a path" in error
    assert "Traceback" not in error
    assert _out_files(tmp_path) == []
