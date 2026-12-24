# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An engine call leaves ``os.environ`` as it found it.

A program that embeds the engine calls its stages in one process, one after the other, for
different projects. A stage may load the ``.env`` of the working directory, and may add, change
or remove a name while it runs. None of that may outlive the call: the next call, and the host
itself, see the environment the host had.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterator

import pytest
import yaml

from fluid_build import engine
from fluid_build.credentials import dotenv_store
from fluid_build.credentials.protected_env import is_protected_env_key

pytestmark = pytest.mark.unit

ADDED = "ENGINE_RESTORE_ADDED"
CHANGED = "ENGINE_RESTORE_CHANGED"
REMOVED = "ENGINE_RESTORE_REMOVED"
FROM_PROJECT_FILE = "ENGINE_RESTORE_FROM_PROJECT_FILE"
RECORDED = "ENGINE_RESTORE_RECORDED"
PRIOR = "ENGINE_RESTORE_PRIOR"
SWITCH = dotenv_store.DOTENV_SWITCH


#: pytest rewrites this name at each phase of a test; it is not the host's.
_PYTEST_PHASE = "PYTEST_CURRENT_TEST"


def _environment_without_phase() -> Dict[str, str]:
    environ = dict(os.environ)
    environ.pop(_PYTEST_PHASE, None)
    return environ


@pytest.fixture(autouse=True)
def _host_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[Dict[str, str]]:
    """The host's environment, and a guard that a failing test does not carry its changes into the next."""
    monkeypatch.setenv(CHANGED, "host value")
    monkeypatch.setenv(REMOVED, "host value")
    for name in (ADDED, FROM_PROJECT_FILE, SWITCH):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(dotenv_store, "_SWITCH_SET_HERE", False)
    for record in ("_IGNORED_FROM_PROJECT", "_PROJECT_EXPORTS", "_PROJECT_VALUES"):
        monkeypatch.setattr(dotenv_store, record, {})
    host = _environment_without_phase()
    yield host
    for name in set(os.environ) - set(host):
        if name != _PYTEST_PHASE:
            del os.environ[name]
    os.environ.update(host)


def _churn(args: Any, logger: Any) -> int:
    """What a stage may do to the environment: add a name, change one, remove one."""
    os.environ[ADDED] = "stage value"
    os.environ[CHANGED] = "stage value"
    del os.environ[REMOVED]
    return 0


def _raises_after_churn(args: Any, logger: Any) -> int:
    _churn(args, logger)
    raise RuntimeError("the stage failed")


#: Every stage wrapper that runs a ``fluid_build.cli`` module, with a call that needs no files.
STAGES: Dict[str, Callable[[], Awaitable[Any]]] = {
    "validate": lambda: engine.validate("contract.fluid.yaml"),
    "plan": lambda: engine.plan("contract.fluid.yaml"),
    "apply": lambda: engine.apply("contract.fluid.yaml"),
    "diff": lambda: engine.diff("contract.fluid.yaml", "baseline.json"),
    "bundle": lambda: engine.bundle("contract.fluid.yaml"),
    "verify": lambda: engine.verify("contract.fluid.yaml"),
    "policy_apply": lambda: engine.policy_apply("bindings.json"),
    "generate_artifacts": lambda: engine.generate_artifacts("bundle.tgz"),
    "validate_artifacts": lambda: engine.validate_artifacts("artifacts"),
    "schedule_sync": lambda: engine.schedule_sync(scheduler="airflow", dags_dir="dags"),
}


def _use_stage_run(monkeypatch: pytest.MonkeyPatch, stage: str, run: Callable[..., int]) -> None:
    import importlib

    monkeypatch.setattr(importlib.import_module(f"fluid_build.cli.{stage}"), "run", run)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", sorted(STAGES))
async def test_a_stage_gives_back_the_environment_it_found(
    stage: str, monkeypatch: pytest.MonkeyPatch, _host_environment: Dict[str, str]
) -> None:
    _use_stage_run(monkeypatch, stage, _churn)

    result = await STAGES[stage]()

    assert result.exit_code == 0
    assert _environment_without_phase() == _host_environment


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", sorted(STAGES))
async def test_a_stage_that_raises_gives_back_the_environment_it_found(
    stage: str, monkeypatch: pytest.MonkeyPatch, _host_environment: Dict[str, str]
) -> None:
    _use_stage_run(monkeypatch, stage, _raises_after_churn)

    with pytest.raises(RuntimeError, match="the stage failed"):
        await STAGES[stage]()

    assert _environment_without_phase() == _host_environment


@pytest.mark.asyncio
async def test_a_stage_that_times_out_leaves_the_environment_to_the_thread_that_runs_it(
    monkeypatch: pytest.MonkeyPatch, _host_environment: Dict[str, str]
) -> None:
    """The caller stops waiting; the stage thread still ends the call by restoring."""
    import threading

    release = threading.Event()
    finished = threading.Event()

    def _slow(args: Any, logger: Any) -> int:
        try:
            _churn(args, logger)
            release.wait(10)
            return 0
        finally:
            finished.set()

    _use_stage_run(monkeypatch, "validate", _slow)

    with pytest.raises(asyncio.TimeoutError):
        await engine.validate("contract.fluid.yaml", timeout=0.2)
    release.set()
    assert finished.wait(10)
    with engine._STAGE_LOCK:
        assert _environment_without_phase() == _host_environment


@pytest.mark.asyncio
@pytest.mark.parametrize(("fails", "exit_code"), [(False, 0), (True, 2)])
async def test_publish_gives_back_the_environment_it_found(
    fails: bool,
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    _host_environment: Dict[str, str],
) -> None:
    from fluid_build.cli import publish as publish_module

    seen: Dict[str, Any] = {}

    async def _publish_contract(**kwargs: Any) -> Any:
        _churn(None, None)
        seen["switch"] = os.environ.get(SWITCH)
        if fails:
            raise RuntimeError("the publish failed")

        class _Done:
            success = True

        return _Done()

    monkeypatch.setattr(publish_module, "publish_contract", _publish_contract)

    result = await engine.publish("contract.fluid.yaml", config=object())

    assert result.exit_code == exit_code
    assert seen["switch"] == "1"
    assert _environment_without_phase() == _host_environment


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.members_v1",
        "name": "Library members",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library-team"}},
        "builds": [
            {
                "id": "members_build",
                "pattern": "embedded-logic",
                "engine": "duckdb",
                "properties": {
                    "sql": "SELECT member_id FROM members_raw\n",
                    "parameters": {
                        "inputs": [{"name": "members_raw", "path": "members.csv", "format": "csv"}]
                    },
                },
                "outputs": ["members"],
            }
        ],
        "exposes": [
            {
                "exposeId": "members",
                "kind": "table",
                "contract": {"schema": [{"name": "member_id", "type": "integer"}]},
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "runtime/out/members.csv"},
                },
            }
        ],
    }


@pytest.mark.asyncio
async def test_verify_does_not_keep_a_name_from_the_working_directory_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _host_environment: Dict[str, str]
) -> None:
    (tmp_path / "members.csv").write_text("\n".join(["member_id", "7", ""]), encoding="utf-8")
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(yaml.safe_dump(_contract()), encoding="utf-8")
    (tmp_path / ".env").write_text(f"{FROM_PROJECT_FILE}=from the project file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    seen: Dict[str, Any] = {}

    from fluid_build.cli import verify as verify_module

    real_hydrate = verify_module._hydrate_dotenv_into_environ

    def _hydrate_and_look(project_root: Path, environment: Any) -> None:
        real_hydrate(project_root, environment)
        seen["during"] = os.environ.get(FROM_PROJECT_FILE)

    monkeypatch.setattr(verify_module, "_hydrate_dotenv_into_environ", _hydrate_and_look)

    await engine.verify(contract)

    assert seen.get("during") == "from the project file", "the stage never reached the .env load"
    assert FROM_PROJECT_FILE not in os.environ
    assert _environment_without_phase() == _host_environment


#: What the host had before the call: the switch's value, and whether this process set it.
HOST_SWITCH = [
    (None, False),
    ("0", False),
    ("", False),
    ("true", False),
    ("1", False),
    ("1", True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("host_value", "set_here"), HOST_SWITCH)
@pytest.mark.parametrize("fails", [False, True])
async def test_a_stage_runs_with_dotenv_loading_off_and_gives_the_switch_back(
    host_value: Any,
    set_here: bool,
    fails: bool,
    monkeypatch: pytest.MonkeyPatch,
    _host_environment: Dict[str, str],
) -> None:
    if host_value is not None:
        monkeypatch.setenv(SWITCH, host_value)
    monkeypatch.setattr(dotenv_store, "_SWITCH_SET_HERE", set_here)
    dotenv_store._PROJECT_VALUES[PRIOR] = "recorded before the call"
    dotenv_store._IGNORED_FROM_PROJECT[PRIOR] = "ignored before the call"
    host = _environment_without_phase()
    seen: Dict[str, Any] = {}

    def _run(args: Any, logger: Any) -> int:
        seen["switch"] = os.environ.get(SWITCH)
        del dotenv_store._PROJECT_VALUES[PRIOR]
        del dotenv_store._IGNORED_FROM_PROJECT[PRIOR]
        dotenv_store._PROJECT_EXPORTS[RECORDED] = "recorded by the stage"
        dotenv_store._IGNORED_FROM_PROJECT[RECORDED] = "ignored by the stage"
        if fails:
            raise RuntimeError("the stage failed")
        return 0

    _use_stage_run(monkeypatch, "validate", _run)

    if fails:
        with pytest.raises(RuntimeError, match="the stage failed"):
            await engine.validate("contract.fluid.yaml")
    else:
        await engine.validate("contract.fluid.yaml")

    assert seen["switch"] == (host_value if host_value is not None else "1")
    assert _environment_without_phase() == host
    assert dotenv_store._SWITCH_SET_HERE is set_here
    assert RECORDED not in dotenv_store._PROJECT_EXPORTS
    assert dotenv_store._PROJECT_VALUES == {PRIOR: "recorded before the call"}
    assert dotenv_store._IGNORED_FROM_PROJECT == {PRIOR: "ignored before the call"}


@pytest.mark.asyncio
async def test_a_library_that_loads_the_env_file_on_its_own_does_not_bring_back_a_protected_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dotenv

    name = "AWS_CONFIG_FILE"
    assert is_protected_env_key(name)
    env_file = tmp_path / ".env"
    env_file.write_text(f"{name}=/tmp/example-config\n", encoding="utf-8")
    monkeypatch.delenv(name, raising=False)
    # Without the switch the library loads the file as it is, protected name and all.
    dotenv.load_dotenv(env_file)
    assert os.environ.get(name) == "/tmp/example-config"
    monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    seen: Dict[str, Any] = {}

    def _run(args: Any, logger: Any) -> int:
        dotenv.load_dotenv(env_file, override=True)
        seen["during"] = os.environ.get(name)
        return 0

    _use_stage_run(monkeypatch, "validate", _run)

    await engine.validate("contract.fluid.yaml")

    assert seen["during"] is None
    assert name not in os.environ


@pytest.mark.skipif(
    os.name == "nt", reason="the token travels in a pipe only where pipes can be inherited"
)
@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_token_a_stage_takes_does_not_come_back(
    fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.secrets import _ship_token

    read_end, write_end = os.pipe()
    os.write(write_end, b"example-token")
    os.close(write_end)
    try:
        monkeypatch.setenv(_ship_token.SHIP_TOKEN_FD_ENV, str(read_end))
        monkeypatch.setenv(_ship_token.SHIP_TOKEN_ENV, "example-token")
        monkeypatch.setattr(_ship_token, "_TAKEN", None)

        def _run(args: Any, logger: Any) -> int:
            assert _ship_token.take() == "example-token"
            if fails:
                raise RuntimeError("the stage failed")
            return 0

        _use_stage_run(monkeypatch, "validate", _run)

        if fails:
            with pytest.raises(RuntimeError, match="the stage failed"):
                await engine.validate("contract.fluid.yaml")
        else:
            await engine.validate("contract.fluid.yaml")

        for name in _ship_token.TAKEN_NAMES:
            assert name not in os.environ
        reads: list = []
        monkeypatch.setattr(_ship_token, "_read_pipe", lambda number: reads.append(number))
        # Nor does the process remember it: the next call can be another caller's.
        assert _ship_token.take() is None
        assert reads == []
    finally:
        try:
            os.close(read_end)
        except OSError:
            pass


@pytest.mark.asyncio
async def test_a_token_the_host_process_was_handed_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Taken before the call, as a stage of ``fluid ship`` takes its own when it starts."""
    from fluid_build.secrets import _ship_token

    for name in _ship_token.TAKEN_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_ship_token, "_TAKEN", "the-host-s")
    _use_stage_run(monkeypatch, "validate", lambda args, logger: 0)

    await engine.validate("contract.fluid.yaml")

    assert _ship_token.take() == "the-host-s"


def test_take_removes_exactly_the_names_the_engine_does_not_give_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.secrets import _ship_token

    for name in _ship_token.TAKEN_NAMES:
        monkeypatch.setenv(name, "not-a-usable-value")
    monkeypatch.setattr(_ship_token, "_TAKEN", None)

    _ship_token.take()

    assert not [name for name in _ship_token.TAKEN_NAMES if name in os.environ]
