# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the local provider does with ``policy.privacy.masking`` on a SQL build's expose.

An expose bound to ``platform: local`` that a SQL build writes (``pattern: embedded-logic``
with ``engine: sql`` or ``duckdb``, or a multi-stage build) is written as the SQL returns it.
The default ``fluid apply`` has no step that treats a column, so the rule is met only when the
build's own SQL treats it. The apply therefore checks the outcome: each masked column of the
file it is about to put in place must have the shape its strategy produces (the shape
``fluid verify`` checks), and nothing is put in place otherwise. A strategy with no value shape
(a distortion, ``k_anonymity``) is refused outright. Validate and plan say what the apply will
check, as a note. An acquisition build on DuckDB masks at landing and is left alone.
"""

from __future__ import annotations

import copy
import csv
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli._common import CLIError
from fluid_build.iac.iceberg_validation import local_masking_findings
from fluid_build.providers.local.local import LocalProvider
from fluid_build.providers.local.planner import LocalPlanError, plan_actions

pytestmark = pytest.mark.unit

#: Made-up addresses with a fullwidth at sign: no real-looking address sits in a fixture.
VALUE = "alice＠example.org"
OTHER_VALUES = ("bo＠example.org", "cy＠example.org")
CODE = "local_masking_unapplied"

PLAIN_SQL = "SELECT member_id, email FROM members_raw"
HASHED_SQL = "SELECT member_id, sha256(CAST(email AS VARCHAR)) AS email FROM members_raw"
MASKED_SQL = (
    "SELECT member_id, repeat('*', length(email) - 4) || right(email, 4) AS email "
    "FROM members_raw"
)
#: The SQL that treats the column, for each strategy a fixture declares.
TREATED = {"hash": HASHED_SQL, "mask": MASKED_SQL}
INPUTS = {"inputs": [{"name": "members_raw", "path": "members.csv", "format": "csv"}]}


def _sql_build(sql: str) -> Dict[str, Any]:
    return {
        "id": "members_build",
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": sql + "\n", "parameters": copy.deepcopy(INPUTS)},
        "outputs": ["members"],
    }


def _staged_build(sql: str) -> Dict[str, Any]:
    return {
        "id": "members_stages",
        "pattern": "multi-stage",
        "engine": "sql",
        "properties": {
            # A multi-stage build declares no inputs: its SQL reads the file itself.
            "stages": [
                {
                    "name": "pick",
                    "outputs": ["members"],
                    "properties": {
                        "sql": sql.replace("FROM members_raw", "FROM read_csv('members.csv')")
                    },
                }
            ],
        },
        "outputs": ["members"],
    }


BUILDERS = {"sql": _sql_build, "multi-stage": _staged_build}
ACQUISITION_BUILD: Dict[str, Any] = {
    "id": "members_ingest",
    "pattern": "acquisition",
    "engine": "duckdb",
    "properties": {
        "source": {
            "kind": "filesystem",
            "mode": "full_refresh",
            "connection": {"uri": "members.csv"},
            "reader": {"format": "csv", "options": {"all_varchar": True}},
            "streams": ["members"],
        },
        "sink": {"format": "csv"},
    },
    "outputs": ["members"],
}
FORMATS = ["csv", "parquet"]
STRATEGIES = ["mask", "hash"]
#: Strategies the written data cannot show.
NO_SHAPE = ["k_anonymity", "scale", "shift", "permute"]


def _rule(strategy: str) -> Dict[str, Any]:
    rule: Dict[str, Any] = {"column": "email", "strategy": strategy}
    if strategy == "mask":
        rule["params"] = {"keepLast": 4}
    return rule


def _contract(
    build: Dict[str, Any],
    *,
    fmt: str = "csv",
    platform: Optional[str] = "local",
    strategy: Optional[str] = "mask",
) -> Dict[str, Any]:
    """The library-members product; ``strategy=None`` declares no masking."""
    binding: Dict[str, Any] = {
        "format": fmt,
        "location": {"path": f"runtime/out/members.{'parquet' if fmt == 'parquet' else 'csv'}"},
    }
    if platform is not None:
        binding["platform"] = platform
    expose: Dict[str, Any] = {
        "exposeId": "members",
        "kind": "table",
        "binding": binding,
        "contract": {
            "schema": [
                {"name": "member_id", "type": "integer"},
                {"name": "email", "type": "string"},
            ]
        },
    }
    if strategy is not None:
        expose["policy"] = {"privacy": {"masking": [_rule(strategy)]}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.members_v1",
        "name": "Library members",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library-team"}},
        "builds": [copy.deepcopy(build)],
        "exposes": [expose],
    }


def _text(raised: LocalPlanError) -> str:
    return " ".join([raised.what, raised.why, raised.fix])


def _raised(call: Any) -> LocalPlanError:
    with pytest.raises(LocalPlanError) as raised:
        call()
    return raised.value


# ── validate and plan: a note for what the apply checks ────────────────────


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("builder", BUILDERS.values(), ids=list(BUILDERS))
def test_validate_notes_that_the_apply_checks_the_masked_column(
    builder: Any, fmt: str, strategy: str
) -> None:
    contract = _contract(builder(PLAIN_SQL), fmt=fmt, strategy=strategy)

    errors, notes = local_masking_findings(contract)

    assert errors == []
    assert len(notes) == 1, notes
    assert notes[0].startswith("exposes[0].policy.privacy.masking:")
    assert "'members'" in notes[0] and f"email ({strategy})" in notes[0]
    assert "local apply checks" in notes[0] and "refuses" in notes[0]
    assert "acquisition build on DuckDB, which masks at landing" in notes[0]
    assert "Treat the column in the build's SQL" in notes[0]
    # The check shows the shape of the values and not how they were made.
    assert "shows its shape and not how it was made" in notes[0]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_the_planner_plans_a_masked_expose_whose_column_the_apply_checks(strategy: str) -> None:
    assert plan_actions(_contract(_sql_build(PLAIN_SQL), strategy=strategy))


@pytest.mark.parametrize("strategy", NO_SHAPE)
@pytest.mark.parametrize("builder", BUILDERS.values(), ids=list(BUILDERS))
def test_a_strategy_with_no_value_shape_is_an_error_everywhere(
    builder: Any, strategy: str, tmp_path: Path
) -> None:
    from fluid_build.cli.plan import _refuse_local_masking

    contract = _contract(builder(PLAIN_SQL), strategy=strategy)
    contract["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": strategy}
    ]

    errors, _notes = local_masking_findings(contract)
    assert len(errors) == 1 and errors[0].startswith("exposes[0].policy.privacy.masking:")
    assert "email (" + strategy + ")" in errors[0]

    planned = _raised(lambda: plan_actions(contract))
    assert planned.code == CODE
    assert planned.extras == {"exposeIds": ["members"], "columns": ["email"]}

    with pytest.raises(CLIError) as gated:
        _refuse_local_masking(contract)
    assert gated.value.event == CODE
    assert "acquisition" in gated.value.context["hint"]

    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    assert _raised(lambda: provider._derive_actions_from_contract(contract)).code == CODE
    assert not (tmp_path / "runtime").exists()


def test_the_gate_refuses_what_has_no_shape_for_plan_and_apply_only() -> None:
    import logging

    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

    log = logging.getLogger(__name__)
    contract = _contract(_sql_build(PLAIN_SQL), strategy="k_anonymity")
    contract["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": "k_anonymity"}
    ]
    for command in ("plan", "apply"):
        with pytest.raises(CLIError) as gated:
            _gate_contract_for_plan_or_apply(contract, log, command=command)
        assert gated.value.event == CODE
    _gate_contract_for_plan_or_apply(contract, log, command="apply", local_masking=False)


def test_the_refusal_names_the_expose_and_column_and_the_two_ways_forward() -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy="k_anonymity")
    contract["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": "k_anonymity"}
    ]
    text = _text(_raised(lambda: plan_actions(contract)))

    assert "'members'" in text and "email (k_anonymity)" in text
    assert "default local apply does not apply that masking" in text
    assert "acquisition build on DuckDB, which masks at landing" in text
    assert "fluid apply --mode amend-and-build" in text
    assert "remove the rule" in text
    # The wording of the older refusals of this kind, which this one does not use.
    for word in (
        "clear" + "text",
        "un" + "treated",
        "silent" + "ly",
        "would " + "land",
        "lea" + "k",
    ):
        assert word not in text.lower()


# ── what is left alone ──────────────────────────────────────────────────────


def test_an_acquisition_build_on_duckdb_masks_at_landing_and_is_left_alone() -> None:
    from fluid_build.cli.plan import _refuse_local_masking

    contract = _contract(ACQUISITION_BUILD)
    assert local_masking_findings(contract) == ([], [])
    _refuse_local_masking(contract)
    plan_actions(contract)
    contract["exposes"][0]["policy"]["privacy"]["masking"][0]["strategy"] = "k_anonymity"
    assert local_masking_findings(contract) == ([], [])


@pytest.mark.parametrize("builder", BUILDERS.values(), ids=list(BUILDERS))
def test_an_expose_without_masking_is_not_asked_anything(builder: Any) -> None:
    contract = _contract(builder(PLAIN_SQL), strategy=None)
    assert local_masking_findings(contract) == ([], [])
    assert plan_actions(contract)


def test_an_empty_masking_list_is_not_asked_anything() -> None:
    contract = _contract(_sql_build(PLAIN_SQL))
    contract["exposes"][0]["policy"]["privacy"]["masking"] = []
    assert local_masking_findings(contract) == ([], [])


@pytest.mark.parametrize("platform", ["gcp", "aws", "snowflake"])
def test_a_non_local_platform_is_not_this_providers(platform: str) -> None:
    from fluid_build.cli.plan import _refuse_local_masking
    from fluid_build.providers.local.planner import local_masking_exposes

    contract = _contract(_sql_build(PLAIN_SQL), platform=platform, strategy="k_anonymity")
    assert local_masking_exposes(contract) == []
    _refuse_local_masking(contract)
    errors, notes = local_masking_findings(contract)
    assert not any("policy.privacy.masking" in m for m in [*errors, *notes])


def test_an_expose_with_no_binding_is_this_providers() -> None:
    contract = _contract(_sql_build(PLAIN_SQL), platform=None)
    del contract["exposes"][0]["binding"]
    _errors, notes = local_masking_findings(contract)
    assert len(notes) == 1


# ── the provider: the check of the file, before it is put in place ──────────


def _sql_action(sql: str, fmt: str = "csv") -> Dict[str, Any]:
    """An action a plan carries that writes the expose."""
    return {
        "op": "sql",
        "sql": sql,
        "inputs": [],
        "outputs": [{"path": f"runtime/out/members.{fmt}", "format": fmt}],
        "preview": True,
    }


def _abstract_actions() -> List[Dict[str, Any]]:
    """A plan.json of the 0.7.x lifecycle: abstract ops the provider derives its own from."""
    return [
        {
            "action_id": "provision_members",
            "action_type": "provisionDataset",
            "op": "provisionDataset",
            "params": {"exposeId": "members", "kind": "table"},
            "provider": "local",
            "step": 1,
        }
    ]


def _members_csv(root: Path) -> None:
    (root / "members.csv").write_text(
        "member_id,email\n" + f"1,{VALUE}\n2,{OTHER_VALUES[0]}\n3,{OTHER_VALUES[1]}\n",
        encoding="utf-8",
    )


OLD_TARGET = b"member_id,email\n9,previous-run\n"


def _put_old_target(root: Path, fmt: str) -> Path:
    target = root / "runtime" / "out" / f"members.{fmt}"
    target.parent.mkdir(parents=True)
    target.write_bytes(OLD_TARGET)
    return target


def _nothing_else_written(root: Path, target: Path) -> None:
    """Only the target is in ``runtime/out``: no temp sibling, no preview."""
    assert sorted(p.name for p in target.parent.iterdir()) == [target.name]


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("how", ["plan-contract", "contract-kwarg", "abstract-plan"])
def test_a_direct_apply_refuses_values_without_the_shape_and_leaves_the_target_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, fmt: str, strategy: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _members_csv(tmp_path)
    target = _put_old_target(tmp_path, fmt)
    contract = _contract(_sql_build(PLAIN_SQL), fmt=fmt, strategy=strategy)
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    sql = f"SELECT 1 AS member_id, '{VALUE}' AS email"

    def run() -> Any:
        if how == "plan-contract":
            return provider.apply(actions=[_sql_action(sql, fmt)], plan={"contract": contract})
        if how == "contract-kwarg":
            return provider.apply(actions=[_sql_action(sql, fmt)], contract=contract)
        return provider.apply(plan={"actions": _abstract_actions(), "contract": contract})

    raised = _raised(run)

    assert raised.code == CODE
    assert "'members'" in raised.what and f"email ({strategy})" in raised.what
    assert VALUE not in _text(raised) and "alice" not in _text(raised)
    assert target.read_bytes() == OLD_TARGET
    _nothing_else_written(tmp_path, target)


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_direct_apply_puts_a_treated_file_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strategy: str, fmt: str
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), fmt=fmt, strategy=strategy)
    sql = (
        f"SELECT 1 AS member_id, sha256('{VALUE}') AS email"
        if strategy == "hash"
        else f"SELECT 1 AS member_id, repeat('*', length('{VALUE}') - 4) || right('{VALUE}', 4) AS email"
    )

    result = LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
        actions=[_sql_action(sql, fmt)], plan={"contract": contract}
    )

    assert result["failed"] == 0
    target = tmp_path / "runtime" / "out" / f"members.{fmt}"
    assert target.is_file()
    assert not (target.parent / f"tmp_{target.name}").exists()


def test_a_direct_apply_of_an_expose_without_masking_writes_whatever_the_column_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), strategy=None)
    result = LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
        actions=[_sql_action(f"SELECT 1 AS member_id, '{VALUE}' AS email")],
        plan={"contract": contract},
    )
    assert result["failed"] == 0
    assert (tmp_path / "runtime" / "out" / "members.csv").is_file()


def test_a_masked_column_the_output_lacks_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    raised = _raised(
        lambda: LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
            actions=[_sql_action("SELECT 1 AS member_id")], plan={"contract": contract}
        )
    )
    assert "email (hash) is not in the output" in raised.what
    assert not (tmp_path / "runtime" / "out" / "members.csv").exists()


def test_a_null_has_no_shape_to_lack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    result = LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
        actions=[_sql_action("SELECT 1 AS member_id, CAST(NULL AS VARCHAR) AS email")],
        plan={"contract": contract},
    )
    assert result["failed"] == 0


def test_the_provider_refuses_a_masking_rule_with_no_shape_before_it_derives(
    tmp_path: Path,
) -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy="shift")
    contract["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": "shift"}
    ]
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    assert _raised(lambda: provider._derive_actions_from_contract(contract)).code == CODE
    assert not (tmp_path / "runtime").exists()


# ── the real CLI ────────────────────────────────────────────────────────────

#: Variables a CLI subprocess here must not inherit: API keys and debug switches.
_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION")


def _cli_env() -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and k not in _NOT_INHERITED
    }
    env["FLUID_PII_HASH_SECRET"] = "placeholder-secret-for-the-fixture"  # pragma: allowlist secret
    return env


def _fluid(cwd: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_cli_env(),
    )


def _product(root: Path, contract: Dict[str, Any]) -> None:
    _members_csv(root)
    (root / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, allow_unicode=True), encoding="utf-8"
    )


def _flat(output: str) -> str:
    return " ".join(output.split())


def _out_files(root: Path) -> List[str]:
    out = root / "runtime" / "out"
    found = sorted(p.name for p in out.rglob("*") if p.is_file()) if out.exists() else []
    return [name for name in found if name != "local_apply_log.jsonl"]


def _column(path: Path, name: str) -> List[str]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [row[name] for row in csv.DictReader(handle)]


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("builder", BUILDERS.values(), ids=list(BUILDERS))
def test_validate_and_plan_note_and_apply_refuses_and_writes_nothing(
    tmp_path: Path, builder: Any, fmt: str, strategy: str
) -> None:
    _product(tmp_path, _contract(builder(PLAIN_SQL), fmt=fmt, strategy=strategy))

    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
    ):
        run = _fluid(tmp_path, *argv)
        output = _flat(run.stdout + run.stderr)
        assert run.returncode == 0, f"{argv[0]}: {output}"
        assert "local apply checks" in output, f"{argv[0]}: {output}"
        assert f"email ({strategy})" in output
    assert (tmp_path / "plan.json").exists()

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert f"3 of 3 non-null value(s) of column email ({strategy}) do not have its shape" in output
    assert "default local apply does not apply" in output
    assert "alice" not in output and VALUE not in output
    assert _out_files(tmp_path) == []


def test_apply_refuses_with_the_old_file_in_place_and_leaves_it_as_it_was(tmp_path: Path) -> None:
    _product(tmp_path, _contract(_sql_build(PLAIN_SQL), strategy="hash"))
    target = _put_old_target(tmp_path, "csv")

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    assert run.returncode != 0, run.stdout + run.stderr
    assert target.read_bytes() == OLD_TARGET
    _nothing_else_written(tmp_path, target)


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("builder", BUILDERS.values(), ids=list(BUILDERS))
def test_a_build_whose_sql_treats_the_column_validates_plans_and_applies(
    tmp_path: Path, builder: Any, fmt: str, strategy: str
) -> None:
    _product(tmp_path, _contract(builder(TREATED[strategy]), fmt=fmt, strategy=strategy))

    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ):
        run = _fluid(tmp_path, *argv)
        assert run.returncode == 0, f"{argv[0]}: {run.stdout + run.stderr}"
    target = tmp_path / "runtime" / "out" / f"members.{fmt}"
    assert target.is_file()
    assert not (target.parent / f"tmp_{target.name}").exists()
    if fmt == "csv":
        shape = r"[0-9a-f]{64}" if strategy == "hash" else r"\*+.{4}"
        values = _column(target, "email")
        assert len(values) == 3 and all(re.fullmatch(shape, v) for v in values), values
        # The preview shows the rows of the file that was checked.
        previews = [n for n in _out_files(tmp_path) if n.startswith("preview_")]
        assert len(previews) == 1, _out_files(tmp_path)
        shown = _column(target.parent / previews[0], "email")
        assert shown == values


@pytest.mark.parametrize("strategy", ["k_anonymity", "scale"])
def test_validate_plan_and_apply_each_refuse_a_rule_with_no_value_shape(
    tmp_path: Path, strategy: str
) -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy=strategy)
    contract["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": strategy}
    ]
    _product(tmp_path, contract)
    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ):
        run = _fluid(tmp_path, *argv)
        output = _flat(run.stdout + run.stderr)
        assert run.returncode != 0, f"{argv[0]}: {output}"
        assert f"email ({strategy})" in output, f"{argv[0]}: {output}"
        assert VALUE not in output
    assert not (tmp_path / "plan.json").exists()
    assert _out_files(tmp_path) == []


def test_a_plan_json_replay_refuses_values_without_the_shape_and_writes_nothing(
    tmp_path: Path,
) -> None:
    _product(tmp_path, _contract(_sql_build(PLAIN_SQL), strategy="hash"))
    assert _fluid(tmp_path, "plan", "contract.fluid.yaml", "--out", "plan.json").returncode == 0

    run = _fluid(tmp_path, "apply", "plan.json", "--yes")

    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert "email (hash)" in output and VALUE not in output
    assert _out_files(tmp_path) == []


def test_amend_and_build_still_refuses_with_the_build_runners_own_error(tmp_path: Path) -> None:
    _product(tmp_path, _contract(_sql_build(TREATED["hash"]), strategy="hash"))

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")

    output = run.stdout + run.stderr
    assert run.returncode != 0, output
    assert "MaskingNotAppliedError" in output
    assert CODE not in output
    assert _out_files(tmp_path) == []


def test_an_acquisition_build_on_duckdb_is_unchanged(tmp_path: Path) -> None:
    contract = _contract(ACQUISITION_BUILD)
    contract["exposes"][0]["contract"]["schema"][0]["type"] = "string"  # read as text
    _product(tmp_path, contract)
    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ):
        run = _fluid(tmp_path, *argv)
        output = run.stdout + run.stderr
        assert run.returncode == 0, f"{argv[0]}: {output}"
        assert CODE not in output and "local apply checks" not in _flat(output)
    assert _out_files(tmp_path) == []

    landed = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert landed.returncode == 0, landed.stdout + landed.stderr
    values = _column(tmp_path / "runtime" / "out" / "members.csv", "email")
    assert values and all("*" in v and "alice" not in v for v in values)


def test_an_expose_without_masking_applies_as_before(tmp_path: Path) -> None:
    _product(tmp_path, _contract(_sql_build(PLAIN_SQL), strategy=None))
    for argv in (
        ["validate", "contract.fluid.yaml", "--offline"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ):
        run = _fluid(tmp_path, *argv)
        assert run.returncode == 0, f"{argv[0]}: {run.stdout + run.stderr}"
    assert (tmp_path / "runtime" / "out" / "members.csv").is_file()
    assert not re.search(
        r"warn", _flat(_fluid(tmp_path, "plan", "contract.fluid.yaml").stdout), re.I
    )


# ── a masked expose writes only the columns its schema declares ────────────

#: SQL whose output holds a column the expose does not declare, next to a treated ``email``.
#: The first two put the original values in the extra column; the third, a column of its own.
SOURCE = INPUTS["inputs"][0]["name"]
EXTRA_COLUMN_SQL = {
    "star": (
        f"SELECT member_id, sha256(CAST(email AS VARCHAR)) AS email, * FROM {SOURCE}",
        ["member_id_1", "email_1"],
    ),
    "same_name": (
        f"SELECT member_id, sha256(CAST(email AS VARCHAR)) AS email, email AS email "
        f"FROM {SOURCE}",
        ["email_1"],
    ),
    "same_name_case": (
        f"SELECT member_id, sha256(CAST(email AS VARCHAR)) AS email, email AS EMAIL "
        f"FROM {SOURCE}",
        ["EMAIL_1"],
    ),
    "other_name": (
        f"SELECT member_id, sha256(CAST(email AS VARCHAR)) AS email, email AS contact "
        f"FROM {SOURCE}",
        ["contact"],
    ),
}


def _extra_column_text(raised: LocalPlanError, undeclared: List[str]) -> None:
    text = _text(raised)
    assert raised.code == CODE
    assert "expose 'members' writes column(s)" in raised.what
    assert ", ".join(undeclared) in raised.what
    assert "its schema does not declare" in raised.what
    assert "an expose with masking writes only its declared columns" in raised.what
    assert (
        "Select only the declared columns in the build's SQL, or declare the column" in raised.fix
    )
    assert raised.extras == {"exposeIds": ["members"], "columns": undeclared}
    assert "alice" not in text and VALUE not in text


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("case", EXTRA_COLUMN_SQL)
def test_a_direct_apply_refuses_an_undeclared_column_and_puts_nothing_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, fmt: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _members_csv(tmp_path)
    target = _put_old_target(tmp_path, fmt)
    sql, undeclared = EXTRA_COLUMN_SQL[case]
    contract = _contract(_sql_build(sql), fmt=fmt, strategy="hash")
    provider = LocalProvider(project="t", region="local", anchor_dir=tmp_path)
    action = _sql_action(sql.replace(SOURCE, "read_csv('members.csv')"), fmt)

    raised = _raised(lambda: provider.apply(actions=[action], plan={"contract": contract}))

    _extra_column_text(raised, undeclared)
    assert target.read_bytes() == OLD_TARGET
    _nothing_else_written(tmp_path, target)


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_declared_column_in_other_case_is_not_an_extra_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), fmt=fmt, strategy="hash")
    sql = "SELECT 1 AS MEMBER_ID, sha256('x') AS Email"

    result = LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
        actions=[_sql_action(sql, fmt)], plan={"contract": contract}
    )

    assert result["failed"] == 0
    assert (tmp_path / "runtime" / "out" / f"members.{fmt}").is_file()


def test_every_undeclared_column_is_named_and_the_declared_ones_are_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    sql = "SELECT 1 AS member_id, sha256('x') AS email, 'a' AS note, 'b' AS Other"

    raised = _raised(
        lambda: LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
            actions=[_sql_action(sql)], plan={"contract": contract}
        )
    )

    assert raised.extras["columns"] == ["note", "Other"]
    assert "note, Other" in raised.what and "member_id" not in raised.what


def test_an_expose_with_no_declared_schema_has_no_columns_to_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    del contract["exposes"][0]["contract"]

    result = LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
        actions=[_sql_action("SELECT 1 AS member_id, sha256('x') AS email, 'a' AS note")],
        plan={"contract": contract},
    )

    assert result["failed"] == 0


@pytest.mark.parametrize("fmt", FORMATS)
def test_an_expose_without_masking_writes_its_extra_columns_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_sql_build(PLAIN_SQL), fmt=fmt, strategy=None)
    sql = f"SELECT 1 AS member_id, '{VALUE}' AS email, '{VALUE}' AS contact"

    result = LocalProvider(project="t", region="local", anchor_dir=tmp_path).apply(
        actions=[_sql_action(sql, fmt)], plan={"contract": contract}
    )

    assert result["failed"] == 0
    assert (tmp_path / "runtime" / "out" / f"members.{fmt}").is_file()


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("case", EXTRA_COLUMN_SQL)
def test_apply_refuses_an_undeclared_column_with_the_old_file_in_place(
    tmp_path: Path, case: str, fmt: str
) -> None:
    sql, undeclared = EXTRA_COLUMN_SQL[case]
    _product(tmp_path, _contract(_sql_build(sql), fmt=fmt, strategy="hash"))
    target = _put_old_target(tmp_path, fmt)

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    output = _flat(run.stdout + run.stderr)
    assert run.returncode != 0, output
    assert CODE in output and "its schema does not declare" in output
    assert ", ".join(undeclared) in output
    assert "alice" not in output and VALUE not in output
    assert target.read_bytes() == OLD_TARGET
    _nothing_else_written(tmp_path, target)


@pytest.mark.parametrize("fmt", FORMATS)
def test_apply_of_exactly_the_declared_columns_with_the_column_treated_still_applies(
    tmp_path: Path, fmt: str
) -> None:
    _product(tmp_path, _contract(_sql_build(HASHED_SQL), fmt=fmt, strategy="hash"))

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    assert run.returncode == 0, run.stdout + run.stderr
    target = tmp_path / "runtime" / "out" / f"members.{fmt}"
    assert target.is_file()
    assert not (target.parent / f"tmp_{target.name}").exists()


def test_apply_of_an_expose_without_masking_keeps_its_extra_columns(tmp_path: Path) -> None:
    sql = f"SELECT member_id, email, email AS contact FROM {SOURCE}"
    _product(tmp_path, _contract(_sql_build(sql), strategy=None))

    run = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")

    assert run.returncode == 0, run.stdout + run.stderr
    header = (
        (tmp_path / "runtime" / "out" / "members.csv").read_text(encoding="utf-8").splitlines()[0]
    )
    assert header == "member_id,email,contact"
