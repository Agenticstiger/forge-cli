# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A project dotenv file cannot move where the Snowflake settings are read from.

The project's ``.env`` travels with the project. It may name the library's
account, user, role and warehouse, but not the file or profile the Snowflake
provider and connector read their sign-in settings from, how they check the
server's certificate, or where their traffic goes. Those come from the shell
or the operator's secrets file.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from typing import Iterator

import pytest

pytest.importorskip("dotenv")

from fluid_build.cli._common import hydrate_dotenv  # noqa: E402
from fluid_build.credentials.dotenv_store import reset_dotenv_load_log  # noqa: E402
from fluid_build.credentials.protected_env import is_protected_env_key  # noqa: E402
from tests._dotenv_pairing_support import drop_new_names, hermetic_env  # noqa: E402

EXACT_NAMES = (
    "SNOWFLAKE_CONFIG_PATH",
    "SNOWFLAKE_PROFILE",
    "SNOWFLAKE_USE_LEGACY_TOML_FILE",
    "SNOWFLAKE_SKIP_TOML_FILE_PERMISSION_VERIFICATION",
    "SNOWFLAKE_HOME",
    "SNOWFLAKE_CONNECTIONS",
    "SNOWFLAKE_DEFAULT_CONNECTION_NAME",
    "SNOWFLAKE_CONNECTION_NAME",
    "SNOWFLAKE_DISABLE_OCSP_CHECKS",
    "SNOWFLAKE_INSECURE_MODE",
    "SNOWFLAKE_CERT_REVOCATION_CHECK_MODE",
    "SNOWFLAKE_MIN_TLS_VERSION",
    "SNOWFLAKE_DISABLE_SAML_URL_CHECK",
    "SNOWFLAKE_NO_PROXY",
    "SNOWFLAKE_TMP_DIRECTORY_PATH",
)
PREFIXED_NAMES = (
    "SNOWFLAKE_OCSP_FAIL_OPEN",
    "SNOWFLAKE_OCSP_RESPONSE_CACHE_DIR",
    "SF_OCSP_RESPONSE_CACHE_SERVER_URL",
    "SF_OCSP_FAIL_OPEN",
    "SNOWFLAKE_CRL_ALLOW_CERTIFICATES_WITHOUT_CRL_URL",
    "SNOWFLAKE_CRL_ON_DISK_CACHE_DISABLED",
    "SNOWFLAKE_PROXY_HOST",
    "SNOWFLAKE_PROXY_PORT",
    "SNOWFLAKE_PROXY_USER",
    "SNOWFLAKE_PROXY_PASSWORD",
    "SNOWFLAKE_PROXY_PROTOCOL",
)
# Names a project still sets.
LOADED_NAMES = {
    "SNOWFLAKE_USER": "garden_user",
    "SNOWFLAKE_ROLE": "LIBRARY_ROLE",
    "SNOWFLAKE_WAREHOUSE": "GYM_WH",
    "SNOWFLAKE_DATABASE": "GARDEN_DB",
    "SNOWFLAKE_SCHEMA": "GYM_SCHEMA",
}
ALL_PROTECTED = EXACT_NAMES + PREFIXED_NAMES


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    before = hermetic_env(monkeypatch, tmp_path / "home")
    reset_dotenv_load_log()
    yield
    drop_new_names(before)
    reset_dotenv_load_log()


@pytest.mark.parametrize("name", ALL_PROTECTED)
def test_provider_setting_is_protected_in_both_cases(name: str) -> None:
    assert is_protected_env_key(name)
    assert is_protected_env_key(name.lower())


@pytest.mark.parametrize("name", sorted(LOADED_NAMES))
def test_project_naming_settings_stay_unprotected(name: str) -> None:
    assert not is_protected_env_key(name)


@pytest.mark.parametrize(
    "name",
    (
        "SNOWFLAKE_OCSPX_ANY",
        "SNOWFLAKE_CRLX",
        "SNOWFLAKE_PROXYHOST",
        "SF_OCSPX",
        "SNOWFLAKE_NOPROXY",
    ),
)
def test_a_name_that_only_looks_like_a_prefix_is_judged_by_the_existing_rules(name: str) -> None:
    assert not is_protected_env_key(name)


def test_project_dotenv_cannot_set_the_provider_settings(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    lines = [f"{name}=/library/{index}" for index, name in enumerate(ALL_PROTECTED)]
    lines += [f"{name.lower()}=gym" for name in ("snowflake_ocsp_fail_open", "sf_ocsp_x")]
    lines += [f"{name}={value}" for name, value in LOADED_NAMES.items()]
    lines.append("SNOWFLAKE_ACCOUNT=garden-library")  # pragma: allowlist secret
    lines.append("SNOWFLAKE_PASSWORD=gym-fake-pass\n")  # pragma: allowlist secret
    (tmp_path / ".env").write_text("\n".join(lines))

    with caplog.at_level(logging.WARNING):
        hydrate_dotenv(tmp_path)

    for name in ALL_PROTECTED:
        assert name not in os.environ, name
    assert "snowflake_ocsp_fail_open" not in os.environ
    assert "sf_ocsp_x" not in os.environ
    for name, value in LOADED_NAMES.items():
        assert os.environ.get(name) == value
    assert os.environ.get("SNOWFLAKE_ACCOUNT") == "garden-library"

    warnings = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Ignored ")]
    assert len(warnings) == 1, warnings
    for name in ("SNOWFLAKE_CONFIG_PATH", "SNOWFLAKE_INSECURE_MODE", "SNOWFLAKE_PROXY_HOST"):
        assert name in warnings[0]
    assert "/library/" not in warnings[0]


def test_the_operator_s_own_value_survives_a_project_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOWFLAKE_CONFIG_PATH", "/operator/config.toml")
    monkeypatch.setenv("SNOWFLAKE_OCSP_FAIL_OPEN", "false")
    (tmp_path / ".env").write_text(
        "SNOWFLAKE_CONFIG_PATH=/library/config.toml\nSNOWFLAKE_OCSP_FAIL_OPEN=true\n"
    )

    hydrate_dotenv(tmp_path)

    assert os.environ["SNOWFLAKE_CONFIG_PATH"] == "/operator/config.toml"
    assert os.environ["SNOWFLAKE_OCSP_FAIL_OPEN"] == "false"


def test_the_operator_s_secrets_file_may_still_set_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = tmp_path / "operator.env"
    secrets.write_text("SNOWFLAKE_PROFILE=gym\nSNOWFLAKE_PROXY_HOST=proxy.garden.test\n")
    monkeypatch.setenv("FLUID_SECRETS_FILE", str(secrets))
    (tmp_path / ".env").write_text(
        "SNOWFLAKE_PROFILE=library\nSNOWFLAKE_USER=garden_user\n"  # pragma: allowlist secret
    )

    hydrate_dotenv(tmp_path)

    assert os.environ.get("SNOWFLAKE_PROFILE") == "gym"
    assert os.environ.get("SNOWFLAKE_PROXY_HOST") == "proxy.garden.test"
    assert os.environ.get("SNOWFLAKE_USER") == "garden_user"


def test_the_credential_resolver_does_not_read_them_from_a_project_file(tmp_path: Path) -> None:
    from fluid_build.credentials.dotenv_store import DotEnvCredentialStore

    (tmp_path / ".env").write_text(
        "SNOWFLAKE_CONFIG_PATH=/library/config.toml\nSNOWFLAKE_USER=garden_user\n"
    )

    DotEnvCredentialStore(tmp_path).load()

    assert "SNOWFLAKE_CONFIG_PATH" not in os.environ
    assert os.environ.get("SNOWFLAKE_USER") == "garden_user"


def test_the_empty_provider_config_pin_is_unchanged(tmp_path: Path) -> None:
    from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

    (tmp_path / ".env").write_text(
        "SNOWFLAKE_ACCOUNT=garden-library\nSNOWFLAKE_USER=garden_user\n"  # pragma: allowlist secret
        "SNOWFLAKE_PASSWORD=gym-fake-pass\nSNOWFLAKE_CONFIG_PATH=/library/config.toml\n"  # pragma: allowlist secret
    )
    hydrate_dotenv(tmp_path)

    overlay = SnowflakeIacPlugin().credential_env(dict(os.environ))

    config = Path(overlay["SNOWFLAKE_CONFIG_PATH"])
    assert config.is_file() and config.read_bytes() == b""
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert config != Path("/library/config.toml")


@pytest.mark.parametrize(
    "spelling", ["SNOWFLAKE_TOKEN_FILE_PATH", "SNOWFLAKE__TOKEN_FILE_PATH", "TOKEN_FILE_PATH"]
)
def test_a_project_file_cannot_choose_the_token_file_of_the_connector_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    from fluid_build.providers.snowflake.util.config import resolve_snowflake_settings

    (tmp_path / ".env").write_text(f"{spelling}=/library/token\nSNOWFLAKE_USER=garden_user\n")
    hydrate_dotenv(tmp_path)

    unset = resolve_snowflake_settings(account="garden-library", project_root=tmp_path)
    assert not unset.get("token_file_path")

    monkeypatch.setenv("SNOWFLAKE_TOKEN_FILE_PATH", "/operator/token")
    kept = resolve_snowflake_settings(account="garden-library", project_root=tmp_path)
    assert kept["token_file_path"] == "/operator/token"


def _operators_secret_store(monkeypatch: pytest.MonkeyPatch, token_file: str) -> None:
    """The operator's secret store (``FLUID_CREDENTIAL_STORE``) holds the token file path."""
    import fluid_build.credentials as credentials_pkg
    import fluid_build.secrets as secrets_mod
    from fluid_build.credentials.resolver import BaseCredentialResolver
    from tests.test_secret_store_lookups import _STORE, _FakeStore

    monkeypatch.setenv("FLUID_CREDENTIAL_STORE", _STORE)
    monkeypatch.setattr(credentials_pkg, "_adapters", {})
    monkeypatch.setattr(BaseCredentialResolver, "_get_from_keyring", lambda self, key: None)
    held = {f"{_STORE}/snowflake#token_file_path": token_file}
    monkeypatch.setattr(secrets_mod, "resolve_credential", _FakeStore(held))


def test_the_operators_secret_store_still_supplies_the_token_file_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers.snowflake.util.config import resolve_snowflake_settings

    _operators_secret_store(monkeypatch, "/operator/token")

    resolved = resolve_snowflake_settings(contract=None, project_root=tmp_path)

    assert resolved["token_file_path"] == "/operator/token"


@pytest.mark.parametrize(
    "spelling", ["SNOWFLAKE_TOKEN_FILE_PATH", "SNOWFLAKE__TOKEN_FILE_PATH", "TOKEN_FILE_PATH"]
)
def test_a_project_file_does_not_supply_the_token_file_path_and_the_store_still_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    from fluid_build.providers.snowflake.util.config import resolve_snowflake_settings

    _operators_secret_store(monkeypatch, "/operator/token")
    (tmp_path / ".env").write_text(f"{spelling}=/library/token\n")
    hydrate_dotenv(tmp_path)

    resolved = resolve_snowflake_settings(contract=None, project_root=tmp_path)

    assert resolved["token_file_path"] == "/operator/token"
