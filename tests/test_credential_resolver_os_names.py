# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The credential resolver never reads a setting from a variable the operating system sets.

It reads a key under ``<PROVIDER>_<KEY>``, ``<PROVIDER>__<KEY>`` and the bare ``<KEY>``. For the
key ``user`` the bare name is ``USER``, which the operating system sets to the login name, so a
machine with no Snowflake user configured signed in as its login name.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fluid_build.credentials.adapters import SnowflakeCredentialAdapter
from fluid_build.credentials.resolver import CredentialConfig

pytestmark = pytest.mark.unit

LOGIN = "gardener-login"


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SnowflakeCredentialAdapter:
    for name in ("SNOWFLAKE_USER", "SF_USER", "SNOWFLAKE__USER"):
        monkeypatch.delenv(name, raising=False)
    for name in ("USER", "LOGNAME", "LOGIN", "USERNAME"):
        monkeypatch.setenv(name, LOGIN)
    return SnowflakeCredentialAdapter(config=CredentialConfig(project_root=tmp_path))


def test_the_login_name_is_not_the_snowflake_user(adapter: SnowflakeCredentialAdapter) -> None:
    assert adapter._get_from_env("user") is None


def test_a_project_file_s_login_name_is_not_the_snowflake_user(
    adapter: SnowflakeCredentialAdapter, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(f"USER={LOGIN}\n")

    assert adapter._get_from_dotenv("user") is None


def test_the_snowflake_user_is_still_read(
    adapter: SnowflakeCredentialAdapter, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNOWFLAKE_USER", "GARDENER")
    (tmp_path / ".env").write_text("SNOWFLAKE_USER=PLANTER\n")

    assert adapter._get_from_env("user") == "GARDENER"
    assert adapter._get_from_dotenv("user") == "PLANTER"


def test_the_resolved_settings_have_no_user(
    adapter: SnowflakeCredentialAdapter, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fluid_build.providers.snowflake.util import config

    monkeypatch.setattr(config, "_resolve_with_adapter", _only_the_environment(adapter))

    settings = config.resolve_snowflake_settings(account="garden-shed", project_root=tmp_path)

    assert "user" not in settings


def _only_the_environment(adapter: SnowflakeCredentialAdapter):
    def resolve(key, _value, **_kwargs):
        return adapter._get_from_env(key), "credential_resolver"

    return resolve
