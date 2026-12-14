# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One credential adapter per provider and configuration.

A library caller that serves several projects asks for the adapter of each project's root and
environment, and gets that project's own adapter and cached values, never the first caller's.
"""

from __future__ import annotations

import pytest

from fluid_build import credentials
from fluid_build.credentials import (
    CredentialConfig,
    get_aws_adapter,
    get_gcp_adapter,
    get_snowflake_adapter,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _no_cached_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "_adapters", {})


@pytest.mark.parametrize("get", [get_snowflake_adapter, get_gcp_adapter, get_aws_adapter])
def test_each_project_gets_its_own_adapter(get, tmp_path) -> None:
    library = CredentialConfig(project_root=str(tmp_path / "library"), environment="dev")
    garden = CredentialConfig(project_root=str(tmp_path / "garden"), environment="dev")
    first = get(library)
    assert get(garden) is not first
    assert (
        get(CredentialConfig(project_root=str(tmp_path / "library"), environment="prod"))
        is not first
    )
    assert get(CredentialConfig(project_root=str(tmp_path / "library"), environment="dev")) is first
    assert first.config.project_root == str(tmp_path / "library")


def test_the_cache_is_bounded(tmp_path) -> None:
    for index in range(credentials._MAX_ADAPTERS + 5):
        get_snowflake_adapter(CredentialConfig(project_root=str(tmp_path / f"p{index}")))
    assert len(credentials._adapters) == credentials._MAX_ADAPTERS


def test_a_config_with_its_own_callback_gets_its_own_adapter(tmp_path) -> None:
    root = str(tmp_path / "library")
    first = get_snowflake_adapter(CredentialConfig(project_root=root, on_keyring_save=print))
    second = get_snowflake_adapter(CredentialConfig(project_root=root, on_keyring_save=repr))
    assert first is not second and second.config.on_keyring_save is repr


def test_a_config_changed_after_the_call_does_not_change_the_cached_adapter(tmp_path) -> None:
    config = CredentialConfig(project_root=str(tmp_path / "library"))
    first = get_snowflake_adapter(config)
    config.project_root = str(tmp_path / "garden")
    again = get_snowflake_adapter(CredentialConfig(project_root=str(tmp_path / "library")))
    assert again is first and again.config.project_root == str(tmp_path / "library")
