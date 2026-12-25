# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The checks of the session's account and region run before anything is imported.

``tofu import`` reports a data source's failed postcondition as a warning and goes on, so a
session on another account would take over, or have refused as another product's, an object that
is not the contract's. The engine therefore plans the data source that holds those checks first.
``tofu`` is faked here; ``test_snowflake_account_live.py`` runs the case against Snowflake.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests
from fluid_build.iac import build_module, runner
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

from .test_snowflake_ownership_engine import (  # noqa: F401  (``tofu`` is a fixture)
    CONTRACT,
    DATABASE,
    SCHEMA,
    TABLE,
    _args,
    _behind_the_container,
    _marked,
    tofu,
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_LOG = logging.getLogger("test.iac.snowflake_account_before_import")
_ACCOUNT = {"account": "xy12345"}
_REGION = {"region": "eu-central-1"}


def _contract(**location: str) -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    contract["exposes"][0]["binding"]["location"].update(location)
    return contract


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(SnowflakeIacPlugin(), contract))


def _checked_sources(contract: Dict[str, Any]) -> Dict[str, List[str]]:
    """The data sources of the module that carry a postcondition: address -> its messages."""
    found: Dict[str, List[str]] = {}
    for kind, blocks in (_module(contract).get("data") or {}).items():
        for name, block in blocks.items():
            checks = (block.get("lifecycle") or {}).get("postcondition") or []
            if checks:
                found[f"data.{kind}.{name}"] = [check["error_message"] for check in checks]
    return found


def _failed(message: str, summary: str = "Resource postcondition failed") -> Any:
    """What ``tofu plan -json`` returns for one error, a failed postcondition by default."""
    event = {
        "@level": "error",
        "type": "diagnostic",
        "diagnostic": {"severity": "error", "summary": summary, "detail": message},
    }
    line = json.dumps(event, separators=(",", ":"))
    return engine.runner.TofuResult("plan", 1, line + "\n", "", events=[event])


@pytest.fixture
def check_plan(tofu, monkeypatch) -> Dict[str, Any]:
    """The plan of the checked data sources: records its targets and how many imports had run;
    ``result`` is what it returns."""
    seen: Dict[str, Any] = {
        "calls": [],
        "result": engine.runner.TofuResult("plan", 0, "", "", events=[]),
    }

    def plan_check(workdir, *, env=None, targets=()):
        seen["calls"].append((list(targets), len(tofu["import"])))
        return seen["result"]

    monkeypatch.setattr(engine.runner, "tofu_plan_check", plan_check)
    return seen


def _run(path: str, contract: Dict[str, Any], tmp_path: Path) -> int:
    if path == "plan-tofu":
        args = _args(tmp_path, contract=contract)
        engine.plan_with_opentofu(args, _LOG, contract, str(tmp_path / "out" / "plan.json"))
        return 0
    args = _args(tmp_path, contract=contract, dry_run=path == "dry-run")
    return engine.apply_via_opentofu(args, _LOG)


@pytest.mark.parametrize("path", ["apply", "dry-run", "plan-tofu"])
@pytest.mark.parametrize(
    "location, kind",
    [(_ACCOUNT, "snowflake-account"), (_REGION, "snowflake-region")],
    ids=["account", "region"],
)
def test_a_failed_check_stops_the_run_before_anything_is_imported(
    path, location, kind, tofu, check_plan, tmp_path
):
    """The names exist and nobody marked them: the run says the account or region is wrong, not
    that the objects need the flag or a comment."""
    tofu["exists"] = {DATABASE, SCHEMA, TABLE}
    contract = _contract(**location)
    (messages,) = _checked_sources(contract).values()
    check_plan["result"] = _failed(messages[0])

    with pytest.raises(CLIError) as raised:
        _run(path, contract, tmp_path)

    error = raised.value
    assert error.event == "opentofu_plan_failed", error.context
    assert error.context["kind"] == kind
    assert "SET COMMENT" not in json.dumps(error.context)
    assert tofu["import"] == [] and tofu["plans"] == [] and tofu["apply"] == 0


@pytest.mark.parametrize("containers_in_state", [False, True], ids=["new", "in-state"])
@pytest.mark.parametrize("path", ["apply", "dry-run", "plan-tofu"])
@pytest.mark.parametrize(
    "location, kind",
    [(_ACCOUNT, "snowflake-account"), (_REGION, "snowflake-region")],
    ids=["account", "region"],
)
@pytest.mark.parametrize("behind", ["policy", "task"])
def test_a_failed_check_stops_the_run_before_a_policy_or_a_task_is_looked_up(
    behind, location, kind, path, containers_in_state, tofu, check_plan, monkeypatch, tmp_path
):
    """A policy and a task are taken over like a table: the run says the account or region is
    wrong before it asks about either, also when the state holds the database and schema."""
    contract, address = _behind_the_container(behind, monkeypatch)
    contract["exposes"][0]["binding"]["location"].update(location)
    if containers_in_state:
        tofu["in_state"] = [DATABASE, SCHEMA]
        tofu["exists"] = {address}
    else:
        tofu["exists"] = {DATABASE, SCHEMA, address}
    # A row filter names a role, whose own look-up carries a check too: fail the session's.
    key = f"binding.location.{kind.rpartition('-')[2]}"
    (message,) = [m for found in _checked_sources(contract).values() for m in found if key in m]
    check_plan["result"] = _failed(message)

    with pytest.raises(CLIError) as raised:
        _run(path, contract, tmp_path)

    error = raised.value
    assert error.event == "opentofu_plan_failed", error.context
    assert error.context["kind"] == kind
    assert "SET COMMENT" not in json.dumps(error.context)
    assert tofu["import"] == [] and tofu["state_rm"] == []
    assert tofu["plans"] == [] and tofu["apply"] == 0


def _both_failed(messages: List[str]) -> Any:
    """Both checks of the data source failing, as ``tofu plan -json`` reports them: each
    diagnostic holds the values its condition read, the session's account among them."""
    events = []
    for message in messages:
        account = "binding.location.account" in message
        value = {
            "traversal": "self.account" if account else "self.region",
            "statement": 'is "DEVLOC99"' if account else 'is "AWS_US_EAST_2"',
        }
        diagnostic = {
            "severity": "error",
            "summary": "Resource postcondition failed",
            "detail": message,
            "snippet": {"values": [value]},
        }
        events.append({"@level": "error", "type": "diagnostic", "diagnostic": diagnostic})
    stdout = "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)
    return engine.runner.TofuResult("plan", 1, stdout, "", events=events)


@pytest.mark.parametrize("objects_exist", [True, False], ids=["before-import", "full-plan"])
def test_both_checks_failing_shows_no_account_of_the_session(
    objects_exist, tofu, check_plan, monkeypatch, tmp_path
):
    contract = _contract(**_ACCOUNT, **_REGION)
    (messages,) = _checked_sources(contract).values()
    assert len(messages) == 2
    failed = _both_failed(messages)
    if objects_exist:
        tofu["exists"] = {DATABASE, SCHEMA, TABLE}
        check_plan["result"] = failed
    else:  # nothing to take over, so the run reaches its own plan
        tofu["exists"] = set()
        monkeypatch.setattr(engine.runner, "tofu_plan", lambda *_a, **_k: failed)

    with pytest.raises(CLIError) as raised:
        _run("apply", contract, tmp_path)

    assert raised.value.context["kind"] == "snowflake-account"
    assert "DEVLOC99" not in json.dumps(raised.value.context)
    assert tofu["apply"] == 0


def test_a_check_that_cannot_run_stops_the_run_before_any_import(tofu, check_plan, tmp_path):
    """A sign-in or network failure is the run's error, not a reason to go on to the look-up."""
    tofu["exists"] = {DATABASE, SCHEMA, TABLE}
    check_plan["result"] = _failed(
        "390100 (08004): Incorrect username or password was specified.", summary="Error: 390100"
    )

    with pytest.raises(CLIError) as raised:
        _run("apply", _contract(**_ACCOUNT), tmp_path)

    assert raised.value.event == "opentofu_plan_failed"
    assert "Incorrect username or password" in raised.value.context["error"]
    assert tofu["import"] == [] and tofu["plans"] == [] and tofu["apply"] == 0


def test_a_passing_check_is_run_once_before_the_first_import(tofu, check_plan, tmp_path):
    tofu["exists"] = {DATABASE, SCHEMA, TABLE}
    _marked(tofu, DATABASE, SCHEMA, TABLE)
    contract = _contract(**_ACCOUNT)

    assert _run("apply", contract, tmp_path) == 0

    ((targets, imported_before),) = check_plan["calls"]
    assert targets == sorted(_checked_sources(contract))
    assert imported_before == 0 and tofu["import"]
    assert tofu["apply"] == 1


def test_nothing_to_import_runs_no_check(tofu, check_plan, tmp_path):
    contract = _contract(**_ACCOUNT)
    tofu["in_state"] = [
        f"{kind}.{name}" for kind, items in _module(contract)["resource"].items() for name in items
    ]

    assert _run("apply", contract, tmp_path) == 0

    assert check_plan["calls"] == [] and tofu["import"] == []


def test_a_contract_with_no_account_or_region_runs_no_check(tofu, check_plan, tmp_path):
    _marked(tofu, TABLE)

    assert _run("apply", CONTRACT, tmp_path) == 0

    assert check_plan["calls"] == [] and tofu["import"]


@pytest.fixture
def commands(tofu, check_plan, monkeypatch) -> List[str]:
    """The ``tofu`` commands a run makes, in order."""
    ran: List[str] = []

    def recorder(name: str, real: Any) -> Any:
        def recorded(*args: Any, **kwargs: Any) -> Any:
            ran.append(name)
            return real(*args, **kwargs)

        return recorded

    for name in (
        "tofu_init",
        "tofu_state_list",
        "tofu_state_resources",
        "tofu_import",
        "tofu_state_rm",
        "tofu_plan",
        "tofu_plan_check",
        "tofu_show_plan",
        "tofu_apply",
    ):
        monkeypatch.setattr(engine.runner, name, recorder(name, getattr(engine.runner, name)))
    return ran


@pytest.mark.parametrize("case", ["nothing-to-import", "no-account-or-region"])
def test_a_run_with_nothing_to_check_keeps_the_same_tofu_commands(
    case, commands, tofu, monkeypatch, tmp_path
):
    """The same commands in the same order as with the plugin's hook taken away."""
    if case == "nothing-to-import":
        contract = _contract(**_ACCOUNT)
        tofu["in_state"] = [
            f"{kind}.{name}"
            for kind, items in _module(contract)["resource"].items()
            for name in items
        ]
    else:
        contract = CONTRACT
        _marked(tofu, TABLE)

    assert _run("apply", contract, tmp_path) == 0
    with_hook = list(commands)
    commands.clear()
    monkeypatch.delattr(SnowflakeIacPlugin, "session_check_targets")
    again = tmp_path / "without-the-hook"  # its own plan file and workdir
    again.mkdir()
    assert _run("apply", contract, again) == 0

    assert commands == with_hook
    assert "tofu_plan_check" not in commands
    assert "tofu_plan" in commands and "tofu_apply" in commands


def test_only_snowflake_has_checks_to_run_first(monkeypatch):
    """The other providers' runs are unchanged: none has the hook, and the engine then runs
    nothing for it."""
    from fluid_build.iac.registry import IAC_PLUGINS

    with_checks = [
        name
        for name, plugin in IAC_PLUGINS.items()
        if callable(getattr(plugin, "session_check_targets", None))
    ]
    assert with_checks == ["snowflake"]

    def never(*_args, **_kwargs):
        raise AssertionError("tofu ran")

    monkeypatch.setattr(engine.runner, "tofu_plan_check", never)
    engine._check_session(object(), CONTRACT, "", {})


def _saved_plan(contract: Dict[str, Any], tofu: Dict[str, Any], tmp_path: Path) -> Path:
    """The plan.json ``fluid plan --tofu`` writes for ``contract`` when nothing is there yet."""
    tofu["exists"] = set()
    tofu["shown"] = {"resource_changes": []}
    out = tmp_path / "out" / "plan.json"
    record = engine.plan_with_opentofu(_args(tmp_path, contract=contract), _LOG, contract, str(out))
    plan = {"contract": contract, "actions": [], TOFU_PLAN_FIELD: record}
    out.write_text(json.dumps(inject_digests(plan)), encoding="utf-8")
    return out


def _apply_saved(out: Path, tmp_path: Path, **over: Any) -> int:
    args = _args(tmp_path, contract=str(out), no_verify_plan_binding=False, **over)
    return engine.apply_via_opentofu(args, _LOG)


def _files(folder: Path) -> Dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir()) if path.is_file()}


@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
@pytest.mark.parametrize(
    "location, kind",
    [(_ACCOUNT, "snowflake-account"), (_REGION, "snowflake-region")],
    ids=["account", "region"],
)
def test_a_saved_plan_is_checked_again_before_anything_is_applied(
    location, kind, dry_run, tofu, check_plan, tmp_path
):
    """An apply of a saved plan plans the check first: the refusal is the plan's, and the saved
    plan stays as it was."""
    contract = _contract(**location)
    out = _saved_plan(contract, tofu, tmp_path)
    check_plan["calls"].clear()  # the plan itself checks before it looks up what to import
    saved = _files(out.parent)
    (messages,) = _checked_sources(contract).values()
    check_plan["result"] = _failed(messages[0])

    with pytest.raises(CLIError) as raised:
        _apply_saved(out, tmp_path, dry_run=dry_run)

    assert raised.value.event == "opentofu_plan_failed", raised.value.context
    assert raised.value.context["kind"] == kind
    assert tofu["apply"] == 0
    ((targets, _),) = check_plan["calls"]
    assert targets == sorted(_checked_sources(contract))
    assert _files(out.parent) == saved


@pytest.mark.parametrize("wrong", [True, False], ids=["wrong-session", "right-session"])
def test_a_wrong_session_stops_a_saved_plan_before_the_workdir_and_the_state(
    wrong, tofu, check_plan, monkeypatch, tmp_path
):
    """On the wrong session the saved plan is not written into the work folder and no state is
    moved; on the right one both happen."""
    contract = _contract(**_ACCOUNT)
    out = _saved_plan(contract, tofu, tmp_path)
    if wrong:
        (messages,) = _checked_sources(contract).values()
        check_plan["result"] = _failed(messages[0])
    done: List[str] = []
    write, move = engine._write_private, engine.reconcile_state_key

    def written(path: Path, data: bytes) -> None:
        if path.name == engine._WORKDIR_PLAN:
            done.append("plan written")
        write(path, data)

    def moved(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("migrate"):
            done.append("state move")
        return move(*args, **kwargs)

    monkeypatch.setattr(engine, "_write_private", written)
    monkeypatch.setattr(engine, "reconcile_state_key", moved)

    if wrong:
        with pytest.raises(CLIError):
            _apply_saved(out, tmp_path)
        assert done == []
    else:
        assert _apply_saved(out, tmp_path) == 0
        assert done == ["plan written", "state move"]


def test_a_refused_saved_plan_shows_no_account_of_the_session(tofu, check_plan, tmp_path):
    contract = _contract(**_ACCOUNT, **_REGION)
    out = _saved_plan(contract, tofu, tmp_path)
    (messages,) = _checked_sources(contract).values()
    check_plan["result"] = _both_failed(messages)

    with pytest.raises(CLIError) as raised:
        _apply_saved(out, tmp_path)

    assert raised.value.context["kind"] == "snowflake-account"
    assert "DEVLOC99" not in json.dumps(raised.value.context)
    assert tofu["apply"] == 0


def test_a_saved_plan_is_applied_after_its_checks_pass(commands, tofu, check_plan, tmp_path):
    contract = _contract(**_ACCOUNT)
    out = _saved_plan(contract, tofu, tmp_path)
    commands.clear()
    check_plan["calls"].clear()

    assert _apply_saved(out, tmp_path) == 0

    assert commands.index("tofu_plan_check") < commands.index("tofu_apply")
    assert len(check_plan["calls"]) == 1 and tofu["apply"] == 1


@pytest.mark.parametrize(
    "location", [{}, {"account": "shelforg-main"}], ids=["none", "organization-account"]
)
def test_a_saved_plan_with_no_check_keeps_the_same_tofu_commands(
    location, commands, tofu, monkeypatch, tmp_path
):
    # No profile of this machine names an account to compare with the declared one.
    monkeypatch.setenv("SNOWFLAKE_CONFIG_PATH", str(tmp_path / "no-profile"))
    for name in ("SNOWFLAKE_ORGANIZATION_NAME", "SNOWFLAKE_ACCOUNT_NAME", "SNOWFLAKE_ACCOUNT"):
        monkeypatch.delenv(name, raising=False)
    contract = _contract(**location)
    out = _saved_plan(contract, tofu, tmp_path)
    commands.clear()
    assert _apply_saved(out, tmp_path) == 0
    with_hook = list(commands)
    commands.clear()
    monkeypatch.delattr(SnowflakeIacPlugin, "session_check_targets")

    assert _apply_saved(out, tmp_path) == 0

    assert commands == with_hook
    assert "tofu_plan_check" not in commands and "tofu_apply" in commands


def test_the_check_plan_writes_no_plan_and_no_state(tofu_binary, tmp_path):
    """Run with the real ``tofu`` on its built-in providers, so nothing is downloaded and no
    account is needed. A check that holds and one that fails both leave nothing for the run to
    read."""
    env = dict(os.environ)
    (tmp_path / "other.tfstate").write_text(
        json.dumps({"version": 4, "serial": 1, "lineage": "x", "outputs": {}, "resources": []}),
        encoding="utf-8",
    )

    def module(holds: str) -> None:
        checks = [{"condition": holds, "error_message": "connected to a different account"}]
        document = {
            "data": {
                "terraform_remote_state": {
                    "account": {
                        "backend": "local",
                        "config": {"path": "${path.module}/other.tfstate"},
                        "lifecycle": {"postcondition": checks},
                    }
                }
            },
            "resource": {"terraform_data": {"db": {}}},
        }
        (tmp_path / "main.tf.json").write_text(json.dumps(document), encoding="utf-8")

    module("${length(self.outputs) == 0}")
    assert runner.tofu_init(str(tmp_path), backend=False, env=env).ok
    target = ["data.terraform_remote_state.account"]
    assert runner.tofu_plan_check(str(tmp_path), env=env, targets=target).ok
    module("${length(self.outputs) > 0}")
    failed = runner.tofu_plan_check(str(tmp_path), env=env, targets=target)

    assert not failed.ok
    assert "connected to a different account" in failed.stdout
    assert not list(tmp_path.glob("terraform.tfstate*"))
    assert not list(tmp_path.glob("tfplan*"))


@pytest.mark.parametrize(
    "location",
    [_ACCOUNT, _REGION, {**_ACCOUNT, **_REGION}, {"account": "shelforg-main"}, {}],
    ids=["account", "region", "both", "organization-account", "none"],
)
def test_the_targets_are_the_data_sources_that_hold_the_checks(location):
    contract = _contract(**location)
    assert SnowflakeIacPlugin().session_check_targets(contract) == sorted(
        _checked_sources(contract)
    )


def test_a_check_plan_is_limited_to_its_targets(monkeypatch, tmp_path):
    ran: List[List[str]] = []

    def run(args, **_kwargs):
        ran.append(list(args))
        return engine.runner.TofuResult("plan", 0, "", "", events=[])

    monkeypatch.setattr(engine.runner, "_run", run)

    engine.runner.tofu_plan_check(str(tmp_path), env={}, targets=["data.a.b"])

    assert ran[0][-1] == "-target=data.a.b"
    assert "-refresh=false" in ran[0] and "-lock=false" in ran[0]
