# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate iac --env X`` runs inside X's scope, so the emitted keys name it."""

from __future__ import annotations

import argparse
import logging

import pytest

from fluid_build.attribution.keys import resolve_environment
from fluid_build.cli import generate_iac


def test_the_command_runs_in_the_scope_of_its_environment(monkeypatch, tmp_path):
    seen = []

    def fake_load(path, env, logger):
        seen.append(resolve_environment())  # read while the command's body runs
        raise RuntimeError("stop after the scope was read")

    monkeypatch.setattr(generate_iac, "load_contract_with_overlay", fake_load)
    args = argparse.Namespace(contract=str(tmp_path / "c.yaml"), env="prod")
    with pytest.raises(Exception, match="generate_iac_failed"):
        generate_iac.run(args, logging.getLogger("test"))
    assert seen == ["prod"]
    assert resolve_environment() is None  # and the scope ends with the command
