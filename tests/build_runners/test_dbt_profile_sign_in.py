# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The generated dbt profile names every secret by ``env_var`` and never writes one.

dbt reads the variable when it runs, in the environment the build runs in, so the file in the
temporary profiles directory holds the account, the user and a key path, but no password,
token, key or passphrase. A Snowflake profile signs in one way, in the order the provider's
own connection prefers: a key pair (the key file, else the key itself), an OAuth token,
another authenticator, a password.

Every secret is assembled at run time.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners.dbt.profiles import (
    DbtProfileError,
    DuckDBSite,
    _build_generated_dbt_profile,
    _create_temp_dbt_profiles_dir,
)

pytestmark = [pytest.mark.unit]

SECRET = "Qz7" + "lib" + "rary" + "9x"  # pragma: allowlist secret
#: A PEM header, assembled so no line holds one: the key after it is the fake secret.
PEM_HEAD = "-----BEGIN " + "PRIVATE KEY-----\n"
SIGN_IN = (
    "SNOWFLAKE_PASSWORD",
    "SNOWFLAKE_PRIVATE_KEY",
    "SNOWFLAKE_PRIVATE_KEY_PATH",
    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
    "SNOWFLAKE_OAUTH_TOKEN",
    "SNOWFLAKE_AUTHENTICATOR",
)


@pytest.fixture(autouse=True)
def _snowflake_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SIGN_IN:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "library-xy12345")
    monkeypatch.setenv("SNOWFLAKE_USER", "LIBRARIAN_SVC")
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "READING_WH")
    monkeypatch.setenv("SNOWFLAKE_DATABASE", "LOANS")


def _build(platform: str = "snowflake") -> Dict[str, Any]:
    return {
        "id": "loans",
        "execution": {"runtime": {"platform": platform, "resources": {}}},
        "properties": {},
    }


def _output(platform: str = "snowflake", site: Any = None) -> Dict[str, Any]:
    profile = _build_generated_dbt_profile(_build(platform), {"profile": "loans"}, site=site)
    assert profile is not None
    return profile["loans"]["outputs"]["dev"]


def _output_base() -> Dict[str, Any]:
    """The fields every Snowflake profile carries, before its sign-in."""
    return {key: value for key, value in _output().items() if key in _BASE_FIELDS}


_BASE_FIELDS = ("type", "account", "user", "database", "warehouse", "schema", "threads", "role")


def _site(tmp_path: Path, *, in_container: bool) -> DuckDBSite:
    return DuckDBSite(tmp_path, tmp_path, tmp_path, lambda: in_container, False)


def _reference(name: str) -> str:
    return "{{ env_var('" + name + "') }}"


def test_a_password_is_named_not_written(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET)
    output = _output()
    assert output["password"] == _reference("SNOWFLAKE_PASSWORD")
    assert SECRET not in str(output)
    assert "authenticator" not in output


def test_a_key_file_signs_in_with_its_passphrase_named(monkeypatch, tmp_path):
    key = tmp_path / "librarian.p8"
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(key))
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", SECRET)
    # the connection prefers the key pair, so neither of these reaches the profile
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET + "pw")
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "SNOWFLAKE_JWT")
    output = _output()
    assert output["private_key_path"] == str(key)
    assert output["private_key_passphrase"] == _reference("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
    assert "password" not in output and "authenticator" not in output
    assert "private_key" not in output
    assert SECRET not in str(output)


def test_the_key_text_alone_is_no_sign_in_since_the_provider_makes_none_with_it(monkeypatch):
    # forge's own connection signs in with the key file; dbt does the same, so one run uses one
    # identity: with the key text alone both go on to the password
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY", PEM_HEAD + SECRET)
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET + "pw")
    output = _output()
    assert output["password"] == _reference("SNOWFLAKE_PASSWORD")
    assert "private_key" not in output and "private_key_path" not in output


def test_a_workload_identity_comes_first_as_in_the_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "WORKLOAD_IDENTITY")
    monkeypatch.setenv("SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER", "AWS")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(tmp_path / "librarian.p8"))
    assert _output() == {
        **_output_base(),
        "authenticator": "workload_identity",
        "workload_identity_provider": "AWS",
    }


def test_a_blank_variable_is_unset(monkeypatch, tmp_path):
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", "   ")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET)
    output = _output()
    assert "private_key_path" not in output
    assert output["password"] == _reference("SNOWFLAKE_PASSWORD")


def test_a_key_file_wins_over_the_key_itself_since_dbt_refuses_both(monkeypatch, tmp_path):
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY", SECRET)
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(tmp_path / "librarian.p8"))
    output = _output()
    assert "private_key_path" in output and "private_key" not in output


def test_an_oauth_token_is_named(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_OAUTH_TOKEN", SECRET)
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET + "pw")
    # the provider signs in with an OAuth token as oauth, whatever else is set
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "externalbrowser")
    output = _output()
    assert output["authenticator"] == "oauth"
    assert output["token"] == _reference("SNOWFLAKE_OAUTH_TOKEN")
    assert "password" not in output


def test_another_authenticator_keeps_the_password_it_takes(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "username_password_mfa")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET)
    output = _output()
    assert output["authenticator"] == "username_password_mfa"
    assert output["password"] == _reference("SNOWFLAKE_PASSWORD")


def test_the_default_authenticator_is_not_written(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "SNOWFLAKE")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET)
    assert "authenticator" not in _output()


@pytest.mark.parametrize(
    "platform, variable, field",
    [
        ("redshift", "REDSHIFT_PASSWORD", "password"),
        ("postgres", "PGPASSWORD", "password"),
        ("databricks", "DATABRICKS_TOKEN", "token"),
    ],
)
def test_the_other_platforms_name_their_secret_too(monkeypatch, platform, variable, field):
    monkeypatch.setenv(variable, SECRET)
    monkeypatch.setenv("REDSHIFT_HOST", "warehouse.library.example")
    monkeypatch.setenv("PGHOST", "db.library.example")
    monkeypatch.setenv("DATABRICKS_HOST", "https://dbc-library.cloud.databricks.com")
    output = _output(platform)
    assert output[field] == "{{ env_var('" + variable + "', '') }}"
    assert SECRET not in str(output)


def test_the_written_profile_holds_no_secret_and_dbt_reads_each_from_the_environment(
    monkeypatch,
):
    dbt_renderer = pytest.importorskip("dbt.config.renderer")
    dbt_context = pytest.importorskip("dbt_common.context")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", "/keys/librarian.p8")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", SECRET + "pp")
    directory, temporary = _create_temp_dbt_profiles_dir(_build(), {"profile": "loans"})
    assert directory is not None and temporary is not None
    try:
        written = (Path(directory) / "profiles.yml").read_text(encoding="utf-8")
        assert SECRET not in written
        assert (os.stat(Path(directory) / "profiles.yml").st_mode & 0o777) == 0o600
        dbt_context.set_invocation_context(os.environ)
        rendered = dbt_renderer.ProfileRenderer({}).render_data(yaml.safe_load(written))
        output = rendered["loans"]["outputs"]["dev"]
        assert output["private_key_path"] == "/keys/librarian.p8"
        assert output["private_key_passphrase"] == SECRET + "pp"
    finally:
        temporary.cleanup()


def test_in_a_container_the_key_itself_is_named_since_the_key_file_is_not_there(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(tmp_path / "librarian.p8"))
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY", PEM_HEAD + SECRET)
    output = _output(site=_site(tmp_path, in_container=True))
    assert output["private_key"] == _reference("SNOWFLAKE_PRIVATE_KEY")
    assert "private_key_path" not in output
    # on this machine the key file is what the provider's own connection reads
    output = _output(site=_site(tmp_path, in_container=False))
    assert "private_key_path" in output and "private_key" not in output


def test_in_a_container_a_key_file_alone_is_refused_with_what_to_set(monkeypatch, tmp_path):
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(tmp_path / "librarian.p8"))
    with pytest.raises(DbtProfileError) as refused:
        _output(site=_site(tmp_path, in_container=True))
    shown = f"{refused.value.what} {refused.value.why} {refused.value.fix}"
    assert "SNOWFLAKE_PRIVATE_KEY_PATH" in shown and "SNOWFLAKE_PRIVATE_KEY " in shown
    assert str(tmp_path) not in shown


def test_the_container_is_asked_only_for_a_key_file(monkeypatch, tmp_path):
    asked = []
    site = DuckDBSite(tmp_path, tmp_path, tmp_path, lambda: asked.append(1) or True, False)
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", SECRET)
    _output(site=site)
    assert asked == []


@pytest.mark.parametrize(
    "environment, signs_in_with",
    [
        ({"SNOWFLAKE_PASSWORD": SECRET}, "password"),
        ({"SNOWFLAKE_PRIVATE_KEY_PATH": "/keys/librarian.p8"}, "private_key_path"),
        ({"SNOWFLAKE_PRIVATE_KEY": SECRET}, "private_key"),
        # dbt-snowflake refuses both: the key file wins, as in the provider's own connection
        (
            {"SNOWFLAKE_PRIVATE_KEY_PATH": "/keys/librarian.p8", "SNOWFLAKE_PRIVATE_KEY": SECRET},
            "private_key_path",
        ),
    ],
)
def test_the_generated_template_signs_in_with_what_the_environment_holds(
    monkeypatch, environment, signs_in_with
):
    """``fluid generate``'s profiles.yml, rendered by dbt itself: one sign-in, no secret in it."""
    dbt_renderer = pytest.importorskip("dbt.config.renderer")
    dbt_context = pytest.importorskip("dbt_common.context")
    from fluid_build.engines.dbt.profiles import generate_profiles

    monkeypatch.setenv("SNOWFLAKE_ROLE", "LIBRARIAN")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    build = _build()
    text = generate_profiles({"id": "loans", "builds": [build]}, build)
    assert SECRET not in text
    dbt_context.set_invocation_context(os.environ)
    (block,) = dbt_renderer.ProfileRenderer({}).render_data(yaml.safe_load(text)).values()
    output = block["outputs"]["dev"]
    fields = ("password", "private_key_path", "private_key")
    assert [field for field in fields if output.get(field)] == [signs_in_with]
