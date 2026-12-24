# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Ctrl-C exits 130 (128 + SIGINT) from every command, as the shell reports a cancelled one.

``fluid ship`` reads it as an attempt whose outcome is not known; an exit of 1 said that the
stage failed.
"""

from __future__ import annotations

import pytest

from fluid_build.cli import main, policy_apply, schedule_sync

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("module", "argv"),
    [
        (policy_apply, ["policy-apply", "runtime/policy/bindings.json"]),
        (schedule_sync, ["schedule-sync", "--scheduler", "airflow", "--dags-dir", "dags"]),
    ],
)
def test_an_interrupted_command_exits_130(module, argv, tmp_path, monkeypatch, capfd) -> None:
    def interrupted(*_args: object, **_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "run", interrupted)

    assert main(argv) == 130
    assert "cancelled by user" in capfd.readouterr().out
