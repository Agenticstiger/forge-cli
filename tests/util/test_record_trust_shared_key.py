# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key file placed at ``<FLUID_USER_HOME>/trust/record.key`` is the key of that home.

Two homes that hold the same key file trust each other's records; two that hold different
keys do not. This is how a verify on another machine (a CI runner) reads records an apply
wrote: the same key, provisioned before both.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from fluid_build.util import record_trust

RECORD = {"run_id": "0101M30000000000A1", "facets": {"bed": "tomatoes"}}
posix = pytest.mark.skipif(os.name == "nt", reason="uid and mode checks are POSIX only")


def _use(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    monkeypatch.setenv("FLUID_USER_HOME", str(home))
    return home / "trust"


def _provision(folder: Path, key_file: Path) -> None:
    """What a CI job does: the key from a secret, mode 0600 in a folder of mode 0700."""
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    target = folder / "record.key"
    shutil.copyfile(key_file, target)
    target.chmod(0o600)


@posix
def test_a_record_signed_under_one_home_is_trusted_under_another_with_the_same_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _use(monkeypatch, tmp_path / "apply-host")
    signed = record_trust.sign(RECORD)
    assert record_trust.is_trusted(signed)

    _provision(_use(monkeypatch, tmp_path / "ci-runner"), folder / "record.key")

    assert record_trust.is_trusted(signed)


@posix
def test_a_record_signed_under_one_home_is_not_trusted_under_another_with_a_different_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, tmp_path / "apply-host")
    signed = record_trust.sign(RECORD)

    _use(monkeypatch, tmp_path / "ci-runner")
    record_trust.sign(RECORD)  # this home makes a key of its own

    assert not record_trust.is_trusted(signed)
