# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The distortion secret is the operator's: a project ``.env`` cannot supply it.

A ``scale``, ``shift`` or ``permute`` rule moves values with a key. A key the project's own file
supplies is known to whoever writes the project, which is not the trust position of a key the
operator holds. ``apply``, ``verify`` and ``publish`` load that file, so the name is protected
(skipped with one warning that says where to put it); ``profile`` loads none and reads the shell
and the keyring only.
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pytest

from fluid_build.credentials import dotenv_store
from fluid_build.credentials.protected_env import (
    DOTENV_LOADABLE,
    PROTECTED_ENV_PREFIXES,
    is_protected_env_key,
)

pytestmark = pytest.mark.unit

VALUE = "fixture-value-0123456789abcdef"  # pragma: allowlist secret
OPERATOR_VALUE = "operator-value-0123456789abcdef-0123"  # pragma: allowlist secret
NAMES = ("FLUID_DISTORTION_SECRET", "FLUID_DISTORTION_LIBRARY", "fluid_distortion_garden")


def _apply(root: Path) -> None:
    importlib.import_module("fluid_build.cli.apply").hydrate_dotenv(root, environment=None)


def _verify(root: Path) -> None:
    importlib.import_module("fluid_build.cli.verify")._hydrate_dotenv_into_environ(root, None)


def _publish(root: Path) -> None:
    importlib.import_module("fluid_build.cli.publish").hydrate_dotenv(root, environment=None)


COMMANDS = {"apply": _apply, "verify": _verify, "publish": _publish}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("FLUID_SECRETS_FILE", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    dotenv_store._WARNED_PROTECTED_KEYS.clear()
    (tmp_path / ".env").write_text("".join(f"{n}={VALUE}\n" for n in NAMES), encoding="utf-8")
    (tmp_path / ".env").chmod(0o600)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("name", NAMES)
def test_the_distortion_names_are_protected_and_not_loadable(name: str) -> None:
    assert is_protected_env_key(name)
    assert "FLUID_DISTORTION_" in PROTECTED_ENV_PREFIXES
    assert name.upper() not in DOTENV_LOADABLE
    assert "FLUID_DISTORTION_SECRET" not in DOTENV_LOADABLE


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_a_project_dotenv_does_not_set_the_secret_for_the_command(
    command: str,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import os

    with caplog.at_level(logging.WARNING, logger="fluid.credentials.dotenv_store"):
        COMMANDS[command](project)

    for name in NAMES:
        assert name not in os.environ, command
    text = caplog.text
    assert "FLUID_DISTORTION_SECRET" in text and ".env" in text
    assert "export" in text and "shell" in text
    assert VALUE not in text


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_a_secret_the_operator_exported_is_unchanged(
    command: str, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setenv("FLUID_DISTORTION_SECRET", OPERATOR_VALUE)
    COMMANDS[command](project)

    assert os.environ["FLUID_DISTORTION_SECRET"] == OPERATOR_VALUE


def test_a_secrets_file_the_operator_names_still_supplies_the_secret(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    import os

    (project / ".env").unlink()
    secrets = tmp_path_factory.mktemp("operator") / "secrets.env"
    secrets.write_text(f"FLUID_DISTORTION_SECRET={VALUE}\n", encoding="utf-8")
    secrets.chmod(0o600)
    monkeypatch.setenv("FLUID_SECRETS_FILE", str(secrets))

    _apply(project)

    assert os.environ["FLUID_DISTORTION_SECRET"] == VALUE


def test_profile_loads_no_dotenv_and_says_so() -> None:
    from fluid_build.cli import profile_cmd

    source = Path(profile_cmd.__file__).read_text(encoding="utf-8")
    assert "hydrate_dotenv" not in source
    text = " ".join(profile_cmd._EPILOG.replace("# ", "").split())
    assert "reads no project .env" in text and "shell or the keyring" in text
