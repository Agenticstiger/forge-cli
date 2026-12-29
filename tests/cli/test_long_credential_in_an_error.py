# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A credential of more than 256 characters in the error of a command is masked whole."""

from __future__ import annotations

from pathlib import Path

import pytest

from fluid_build.cli import main

pytestmark = pytest.mark.unit

LONG = "Hs5vX2nB8cF1jD4g/+T6" * 20 + "=="  # pragma: allowlist secret


@pytest.mark.parametrize("name", ["password", "session_token", "AWS_SESSION_TOKEN", "clientSecret"])
@pytest.mark.parametrize("sign", ["=", ": "])
@pytest.mark.parametrize("command", ["bundle", "validate", "plan"])
def test_it_is_in_no_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd, command: str, name: str, sign: str
) -> None:
    import fluid_build.loader as loader

    def refuse(*_args: object, **_more: object) -> None:
        raise RuntimeError(f"the store refused {name}{sign}{LONG} at db.garden.example")

    monkeypatch.setattr(loader, "_parse_file", refuse)
    monkeypatch.chdir(tmp_path)
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text("id: garden.beds\n")
    assert main([command, str(contract)]) != 0
    shown = capfd.readouterr()
    text = shown.out + shown.err
    assert "the store refused" in text and "db.garden.example" in text
    assert "nB8cF1jD4g" not in text
