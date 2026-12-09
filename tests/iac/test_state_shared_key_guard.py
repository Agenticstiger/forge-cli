# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The check before state at the shared key is copied to one environment.

The shared key (``fluid/terraform.tfstate``, or a gcs bucket's root) is where every
contract without a ``packaging`` block kept state, so it may hold another contract's
resources, which the first plan after a copy would destroy.
``state_migration.refuse_undeclared_resources`` plans this run's module against it,
reading only, and refuses a copy whose plan would destroy or replace anything.

Real ``tofu`` on local state, with OpenTofu's built-in ``terraform_data``, so nothing is
downloaded. Skipped without ``tofu`` on PATH.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.iac import runner
from fluid_build.iac import state_migration as mig

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH"),
]


@pytest.fixture(autouse=True)
def _default_workspace(monkeypatch):
    monkeypatch.delenv("TF_WORKSPACE", raising=False)


def _module(
    directory: Path,
    state: Path,
    resources: Dict[str, Any],
    removed: Optional[list] = None,
) -> Dict[str, Any]:
    backend = {"local": {"path": str(state)}}
    doc: Dict[str, Any] = {"terraform": {"backend": backend}}
    if resources:
        doc["resource"] = {"terraform_data": resources}
    if removed:
        doc["removed"] = removed
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "main.tf.json").write_text(json.dumps(doc), encoding="utf-8")
    return backend


def _shared_state(tmp_path: Path, resources: Dict[str, Any]) -> Dict[str, Any]:
    """The shared location, written by an apply of ``resources``."""
    maker = tmp_path / "maker"
    backend = _module(maker, tmp_path / "shared.tfstate", resources)
    env = dict(os.environ)
    assert runner.tofu_init(str(maker), env=env).ok
    assert runner.tofu_plan(str(maker), env=env).ok
    assert runner.tofu_apply(str(maker), env=env).ok
    return backend


def _check(tmp_path: Path, source: Dict[str, Any], resources: Dict[str, Any], removed=None):
    """The check as an apply calls it: from the environment's workdir, whose module names
    the environment's own location."""
    workdir = tmp_path / "env-workdir"
    current = _module(workdir, tmp_path / "env.tfstate", resources, removed)
    found = mig.StateReconciliation(mig.NOTHING, source, current, env="dev")
    mig.refuse_undeclared_resources(workdir, found, dict(os.environ))
    return workdir


def _refusal(tmp_path: Path, source, resources, removed=None) -> mig.StateMigrationError:
    with pytest.raises(mig.StateMigrationError) as raised:
        _check(tmp_path, source, resources, removed)
    return raised.value


def test_a_state_this_module_declares_whole_passes_and_writes_nothing(tmp_path):
    source = _shared_state(tmp_path, {"loans": {"input": "a"}, "returns": {"input": "b"}})
    before = Path(source["local"]["path"]).read_bytes()
    # An update, and a resource the state does not hold yet, destroy nothing.
    workdir = _check(
        tmp_path,
        source,
        {"loans": {"input": "a2"}, "returns": {"input": "b"}, "holds": {"input": "c"}},
    )
    assert Path(source["local"]["path"]).read_bytes() == before
    assert sorted(p.name for p in workdir.iterdir()) == ["main.tf.json"]
    assert not (tmp_path / "env.tfstate").exists()


def test_a_resource_this_module_does_not_declare_refuses_the_copy(tmp_path):
    source = _shared_state(tmp_path, {"loans": {"input": "a"}, "gym_passes": {"input": "b"}})
    refused = _refusal(tmp_path, source, {"loans": {"input": "a"}})
    assert refused.code == "state_env_shared_undeclared"
    assert "1 resource(s) this contract does not declare" in str(refused)
    assert "another contract's, another environment's, or ones it removed" in str(refused)
    assert refused.data["undeclared"] == 1 and refused.data["replaced"] == 0
    # Counts only: no address reaches the message or its data.
    assert "gym_passes" not in str(refused) + json.dumps(dict(refused.data))


def test_a_resource_this_module_would_replace_refuses_the_copy(tmp_path):
    source = _shared_state(tmp_path, {"loans": {"triggers_replace": "1"}})
    refused = _refusal(tmp_path, source, {"loans": {"triggers_replace": "2"}})
    assert refused.code == "state_env_shared_undeclared"
    assert "1 resource(s) that a plan of this contract would replace" in str(refused)
    assert "does not declare" not in str(refused)
    assert refused.data["replaced"] == 1 and refused.data["undeclared"] == 0


def test_a_resource_the_module_only_forgets_passes(tmp_path):
    """A ``removed`` block that keeps the object (``destroy = false``) destroys nothing."""
    source = _shared_state(tmp_path, {"loans": {"input": "a"}, "returns": {"input": "b"}})
    forget = [{"from": "terraform_data.returns", "lifecycle": {"destroy": False}}]
    _check(tmp_path, source, {"loans": {"input": "a"}}, removed=forget)


def test_a_plan_that_fails_refuses_without_naming_a_resource(tmp_path):
    source = _shared_state(tmp_path, {"loans": {"input": "a"}, "gym_passes": {"input": "b"}})
    refused = _refusal(tmp_path, source, {"loans": {"input": "${var.undeclared}"}})
    assert refused.code == "state_env_shared_unchecked"
    assert "could not be checked" in str(refused)
    assert "gym_passes" not in str(refused)
    assert "terraform_data" not in str(refused)


def test_an_init_that_fails_refuses_without_what_tofu_printed(monkeypatch, tmp_path):
    source = _shared_state(tmp_path, {"loans": {"input": "a"}})
    failed = runner.TofuResult(
        command="init", returncode=1, stdout="", stderr="gym_passes", events=[]
    )
    monkeypatch.setattr(runner, "tofu_init", lambda *a, **k: failed)
    refused = _refusal(tmp_path, source, {"loans": {"input": "a"}})
    assert refused.code == "state_env_shared_unchecked"
    assert str(refused).endswith("`tofu init` exited 1")
    assert "gym_passes" not in str(refused)


def test_the_check_reads_without_a_refresh_or_a_lock_and_saves_no_plan(monkeypatch, tmp_path):
    seen = []

    def _run(args, **kwargs):
        seen.append(list(args))
        return runner.TofuResult(command=args[0], returncode=0, stdout="", stderr="", events=[])

    monkeypatch.setattr(runner, "_run", _run)
    assert runner.tofu_plan_check(str(tmp_path), env={}).ok
    (args,) = seen
    assert args[0] == "plan"
    assert "-refresh=false" in args and "-lock=false" in args and "-json" in args
    assert not [a for a in args if a.startswith("-out")]
