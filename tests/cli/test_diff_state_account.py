# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff``'s state pass and the Snowflake account a contract names.

An ``<organization>-<account>`` name can be compared only from the settings, not by ``tofu``,
so the pass makes the comparison ``fluid plan --tofu`` and ``fluid apply`` make. Another
account means the contract's objects were never looked for, so no drift is reported.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from fluid_build.cli import _diff_state
from fluid_build.iac import drift as state_drift
from fluid_build.iac.naming import safe_ident
from tests.cli.test_diff_state_drift import _contract, _Tofu, _write

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.diff_state_account")


#: A plan over a state that holds the table, with nothing to change.
_TABLE = {"address": "snowflake_table.loans", "mode": "managed", "type": "snowflake_table"}
_PLAN = {
    "prior_state": {"values": {"root_module": {"resources": [dict(_TABLE, values={})]}}},
    "resource_drift": [],
    "resource_changes": [dict(_TABLE, change={"actions": ["no-op"], "before": {}, "after": {}})],
}


#: Long enough that a detail cut at 500 characters would lose the field.
_LONG_ID = "loans_by_branch_and_reader_category_" * 4 + "daily"


def _snowflake(account: str) -> Any:
    return _contract(
        {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {
                "account": account,
                "database": "SHELF_DB",
                "schema": "LENDING",
                "table": "LOANS",
            },
        }
    )


def _applied(root: Path, monkeypatch: pytest.MonkeyPatch, account: str, settings: Any):
    """An applied contract that names ``account``, the settings, and the stand-in ``tofu``."""
    monkeypatch.chdir(root)
    for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_PROFILE", "FLUID_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SNOWFLAKE_HOME", str(root / "no-profile"))
    monkeypatch.setenv("HOME", str(root))  # no profile of the machine's user
    for name, value in zip(
        ("SNOWFLAKE_ORGANIZATION_NAME", "SNOWFLAKE_ACCOUNT_NAME"), settings, strict=True
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    contract = _snowflake(account)
    contract["exposes"][0]["exposeId"] = _LONG_ID
    workdir = root / ".fluid" / "iac" / "snowflake" / safe_ident(contract["id"])
    workdir.mkdir(parents=True)
    (workdir / "main.tf.json").write_text('{"applied": true}', encoding="utf-8")
    (workdir / "terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    tofu = _Tofu(monkeypatch, doc=_PLAN)
    return contract, _write(root, contract), tofu, workdir


def _check(root: Path, monkeypatch: pytest.MonkeyPatch, account: str, settings: Any):
    """The state pass as ``fluid diff`` runs it."""
    from fluid_build.cli import build_parser

    contract, path, tofu, workdir = _applied(root, monkeypatch, account, settings)
    args = build_parser().parse_args(["diff", str(path)])
    return _diff_state.check_state_drift(contract, args, LOG), tofu, workdir


def test_another_account_in_the_settings_is_could_not_look_and_runs_no_tofu(tmp_path, monkeypatch):
    report, tofu, workdir = _check(tmp_path, monkeypatch, "MYORG-LIBRARY", ("MYORG", "GARDEN"))

    assert report.status == state_drift.ERROR, report.detail
    assert f"exposes[{_LONG_ID}].binding.location.account" in report.detail  # the field
    assert "or correct binding.location.account in the contract." in report.detail  # the fix
    assert "The state was not compared." in report.detail
    assert "Nothing was applied" not in report.detail
    for account in ("LIBRARY", "GARDEN", "MYORG"):  # neither the declared one nor the session's
        assert account not in report.detail.replace("SNOWFLAKE_", "").upper()
    assert tofu.calls == []
    assert (workdir / "main.tf.json").read_text(encoding="utf-8") == '{"applied": true}'


def test_the_locator_refusal_of_the_plan_is_worded_the_same(tmp_path, monkeypatch):
    from fluid_build.iac import runner

    contract, path, tofu, workdir = _applied(tmp_path, monkeypatch, "xy12345", (None, None))
    failed = (
        "Error: Resource postcondition failed\n\nThe contract declares a binding.location.account "
        "(not written in this module), but the Snowflake session is connected to a different "
        "account (ZZ99999)."
    )
    monkeypatch.setattr(
        runner,
        "tofu_plan_detailed",
        lambda *a, **k: runner.TofuResult("plan-detailed", 1, "", failed),
    )
    from fluid_build.cli import build_parser

    args = build_parser().parse_args(["diff", str(path)])
    report = _diff_state.check_state_drift(contract, args, LOG)

    assert report.status == state_drift.ERROR, report.detail
    assert "connected to a different account. The state was not compared." in report.detail
    assert "Nothing was applied" not in report.detail
    assert "ZZ99999" not in report.detail and "XY12345" not in report.detail.upper()
    assert (workdir / "main.tf.json").read_text(encoding="utf-8") == '{"applied": true}'


def test_the_apply_keeps_its_own_sentence(tmp_path, monkeypatch):
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers import snowflake_account

    with pytest.raises(UnsupportedBindingError) as refused:
        snowflake_account.check_session(
            _snowflake("MYORG-LIBRARY"),
            {"SNOWFLAKE_ORGANIZATION_NAME": "MYORG", "SNOWFLAKE_ACCOUNT_NAME": "GARDEN"},
        )
    assert "and SNOWFLAKE_ACCOUNT_NAME) name. Nothing was applied." in str(refused.value)


def test_the_same_account_in_another_spelling_is_compared(tmp_path, monkeypatch):
    report, tofu, _ = _check(tmp_path, monkeypatch, "myorg-library", ("MYORG", "LIBRARY"))

    assert report.status == state_drift.CHECKED, report.detail
    assert report.note is None and "note" not in report.to_dict()
    assert any(call.startswith("plan ") for call in tofu.calls)


def test_no_declared_account_is_read_as_before(tmp_path, monkeypatch):
    report, tofu, _ = _check(tmp_path, monkeypatch, "", ("MYORG", "GARDEN"))

    assert report.status == state_drift.CHECKED, report.detail
    assert "note" not in report.to_dict()


def test_a_name_that_cannot_be_compared_is_noted_and_the_state_is_read(tmp_path, monkeypatch):
    from fluid_build.cli import _apply_opentofu_engine as engine

    events: list = []
    monkeypatch.setattr(engine, "info", lambda logger, event, **kw: events.append(event))
    report, tofu, _ = _check(tmp_path, monkeypatch, "MYORG-LIBRARY", (None, None))

    assert report.status == state_drift.CHECKED, report.detail
    assert any(call.startswith("plan ") for call in tofu.calls)
    assert "was not checked against the account the provider is given" in report.note
    assert report.to_dict()["note"] == report.note
    lines: list = []
    _diff_state.render(report, lines.append)
    assert lines[0] == f"  Note: {report.note}"
    assert "opentofu_account_not_compared" in events


def test_diff_with_exit_on_drift_exits_as_could_not_look(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import diff as diff_mod
    from tests.cli.test_diff_state_drift import _invoke

    class _PlanOnly:
        def plan(self, contract):
            return []

    monkeypatch.setattr(diff_mod, "build_provider", lambda *a, **k: _PlanOnly())
    _, path, tofu, _ = _applied(tmp_path, monkeypatch, "MYORG-LIBRARY", ("MYORG", "GARDEN"))

    code, _ = _invoke(["diff", str(path), "--exit-on-drift", "--out", "drift.json"])

    assert code == diff_mod.EXIT_INSPECTION_FAILED == 2
    assert tofu.calls == []
    assert "The state was not compared." in " ".join(capsys.readouterr().out.split())


def test_verify_state_drift_makes_the_same_comparison(tmp_path, monkeypatch, capsys):
    from fluid_build.cli import build_parser
    from fluid_build.cli import verify as verify_mod

    contract, path, tofu, _ = _applied(tmp_path, monkeypatch, "MYORG-LIBRARY", ("MYORG", "GARDEN"))
    args = build_parser().parse_args(["verify", str(path), "--state-drift", "--warn-only"])

    report = verify_mod._state_drift_section(contract, args, LOG)

    assert report.status == state_drift.ERROR, report.detail
    assert verify_mod._state_drift_fails(report, args)  # --warn-only or not
    assert tofu.calls == []
