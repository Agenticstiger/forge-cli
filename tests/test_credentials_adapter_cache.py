# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One credential adapter per provider and configuration.

A library caller that serves several projects asks for the adapter of each project's root and
environment, and gets that project's own adapter and cached values, never the first caller's.
"""

from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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


def test_a_path_and_a_string_of_one_root_are_one_adapter(tmp_path) -> None:
    root = tmp_path / "library"
    by_path = get_snowflake_adapter(CredentialConfig(project_root=root))
    by_string = get_snowflake_adapter(CredentialConfig(project_root=str(root)))
    assert by_path is by_string


def test_many_threads_asking_for_many_roots_raise_nothing(tmp_path) -> None:
    roots = [str(tmp_path / f"p{index}") for index in range(100)]
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = [
                pool.submit(get_snowflake_adapter, CredentialConfig(project_root=root))
                for root in roots * 4
            ]
            results = [future.result() for future in futures]
    finally:
        sys.setswitchinterval(previous)
    assert all(result is not None for result in results)
    assert len(credentials._adapters) <= credentials._MAX_ADAPTERS


def test_concurrent_first_calls_for_one_config_return_one_adapter(tmp_path) -> None:
    root = Path(tmp_path / "library")
    barrier = threading.Barrier(16)

    def ask() -> object:
        barrier.wait()
        return get_snowflake_adapter(CredentialConfig(project_root=root))

    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = [future.result() for future in [pool.submit(ask) for _ in range(16)]]
    finally:
        sys.setswitchinterval(previous)
    assert len({id(result) for result in results}) == 1
