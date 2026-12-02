# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Databricks auth on inputs it used to crash on, mislabel or echo.

A host that is not a URL, a config path whose home directory does not exist and an
unreadable config file each stopped ``fluid doctor`` with a traceback or a wrong
reason; a host carrying a user name and password was echoed; profile secrets other
than the token, client secret and password were not scrubbed from messages; and a
project ``.env`` could choose the profile and the auth type. Every case is refused
with its own kind and a fix, and no message holds the credential.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

from fluid_build.credentials.protected_env import (
    is_protected_env_key,
    refused_project_authenticators,
    unpaired_endpoints,
)
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import databricks_auth as auth

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

HOST = "https://adb-1.azuredatabricks.net"
# Built at runtime so no credential-shaped literal is committed.
TOKEN = "".join(["fake", "-", "token", "-", "value"])
PASSWORD = "".join(["Garden", "Bed", "42"])
AZURE_SECRET = "".join(["fake", "-", "azure", "-", "secret"])
GOOGLE_KEY = "".join(['{"type": "service_account", "private_key": "fake-', "key", '"}'])


def _refusal(env: Dict[str, str]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as exc:
        auth.resolve_workspace_auth(env)
    return exc.value


def _shown(exc: UnsupportedBindingError) -> str:
    return " ".join([str(exc), exc.kind, *exc.remediation])


# ── the host ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("host", ["https://[bad", "https://h.example:notaport", "https://[::1"])
def test_a_host_that_is_not_a_url_is_refused(host: str) -> None:
    exc = _refusal({"DATABRICKS_HOST": host, "DATABRICKS_TOKEN": TOKEN})
    assert exc.kind == "databricks-host-invalid"
    assert exc.remediation and "DATABRICKS_HOST" in exc.remediation[0]
    assert host not in _shown(exc)


@pytest.mark.parametrize(
    "host",
    [
        f"https://gardener:{PASSWORD}@adb-1.azuredatabricks.net",
        f"https://{PASSWORD}@adb-1.azuredatabricks.net",
        f"http://gardener:{PASSWORD}@localhost:8080",
        f"gardener:{PASSWORD}@adb-1.azuredatabricks.net",
    ],
)
def test_a_host_with_user_info_is_refused_and_never_echoed(host: str) -> None:
    exc = _refusal({"DATABRICKS_HOST": host, "DATABRICKS_TOKEN": TOKEN})
    assert exc.kind == "databricks-host-userinfo"
    shown = _shown(exc)
    assert PASSWORD not in shown and PASSWORD.lower() not in shown
    assert "gardener" not in shown


def test_an_insecure_host_is_named_without_its_path_or_query() -> None:
    exc = _refusal({"DATABRICKS_HOST": "http://h.example/x?k=v", "DATABRICKS_TOKEN": TOKEN})
    assert exc.kind == "databricks-host-insecure"
    assert "k=v" not in _shown(exc)


def test_a_profile_host_with_user_info_is_refused_and_never_echoed(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.write_text(
        f"[garden]\nhost = https://gardener:{PASSWORD}@adb-1.azuredatabricks.net\n"
        f"token = {TOKEN}\n",
        encoding="utf-8",
    )
    env = {
        "DATABRICKS_HOST": HOST,
        "DATABRICKS_CONFIG_PROFILE": "garden",
        "DATABRICKS_CONFIG_FILE": str(cfg),
    }
    exc = _refusal(env)
    assert exc.kind == "databricks-profile-host"
    assert PASSWORD not in _shown(exc) and TOKEN not in _shown(exc)


def test_a_profile_host_that_is_not_a_url_is_refused(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.write_text(f"[garden]\nhost = https://[bad\ntoken = {TOKEN}\n", encoding="utf-8")
    env = {
        "DATABRICKS_HOST": HOST,
        "DATABRICKS_CONFIG_PROFILE": "garden",
        "DATABRICKS_CONFIG_FILE": str(cfg),
    }
    assert _refusal(env).kind == "databricks-profile-host"


# ── the config file ─────────────────────────────────────────────────────────
def _profile_env(path: str) -> Dict[str, str]:
    return {
        "DATABRICKS_HOST": HOST,
        "DATABRICKS_CONFIG_PROFILE": "garden",
        "DATABRICKS_CONFIG_FILE": path,
    }


def test_a_config_path_under_a_missing_home_is_refused() -> None:
    exc = _refusal(_profile_env("~no_such_gardener_404/.databrickscfg"))
    assert exc.kind == "databricks-config-path"
    assert exc.remediation and "DATABRICKS_CONFIG_FILE" in exc.remediation[0]
    assert auth.credential_values(_profile_env("~no_such_gardener_404/x")) == []


def test_a_config_path_that_is_a_directory_is_unreadable(tmp_path: Path) -> None:
    exc = _refusal(_profile_env(str(tmp_path)))
    assert exc.kind == "databricks-profile-unreadable"
    assert str(tmp_path) in str(exc)


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX modes and a non-root user"
)
def test_a_config_file_it_may_not_read_is_unreadable(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.write_text(f"[garden]\nhost = {HOST}\ntoken = {TOKEN}\n", encoding="utf-8")
    cfg.chmod(0)
    try:
        exc = _refusal(_profile_env(str(cfg)))
        assert exc.kind == "databricks-profile-unreadable"
        assert "Permission denied" in str(exc)
        assert auth.credential_values(_profile_env(str(cfg))) == []
    finally:
        cfg.chmod(0o600)


def test_a_nul_in_the_config_path_is_unreadable() -> None:
    assert _refusal(_profile_env("garden\0shed")).kind == "databricks-profile-unreadable"
    assert auth.credential_values(_profile_env("garden\0shed")) == []


@pytest.mark.parametrize("auth_type", ["PAT", " Pat "])
def test_an_auth_type_is_read_in_any_case(auth_type: str) -> None:
    env = {"DATABRICKS_HOST": HOST, "DATABRICKS_TOKEN": TOKEN, "DATABRICKS_AUTH_TYPE": auth_type}
    resolved = auth.resolve_workspace_auth(env)
    assert resolved.auth_type == "pat"
    assert "DATABRICKS_TOKEN" not in resolved.overlay


def test_a_missing_config_file_is_still_profile_missing(tmp_path: Path) -> None:
    assert _refusal(_profile_env(str(tmp_path / "absent"))).kind == "databricks-profile-missing"


# ── secrets scrubbed by value ───────────────────────────────────────────────
def test_every_sensitive_profile_key_is_a_credential_value(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.write_text(
        f"[garden]\nhost = {HOST}\nazure_client_secret = {AZURE_SECRET}\n"
        f"google_credentials = {GOOGLE_KEY}\n"
        "metadata_service_url = http://127.0.0.1:9/fake-token-endpoint\n",
        encoding="utf-8",
    )
    values = auth.credential_values(_profile_env(str(cfg)))
    assert AZURE_SECRET in values and GOOGLE_KEY in values
    assert "http://127.0.0.1:9/fake-token-endpoint" in values


def test_every_sensitive_variable_is_a_credential_value() -> None:
    env = {
        "ARM_CLIENT_SECRET": AZURE_SECRET,
        "GOOGLE_CREDENTIALS": GOOGLE_KEY,
        "DATABRICKS_METADATA_SERVICE_URL": "http://127.0.0.1:9/fake",
    }
    assert set(auth.credential_values(env)) == set(env.values())


def test_the_secret_names_are_the_sdk_sensitive_attributes() -> None:
    config = pytest.importorskip("databricks.sdk.config")
    sensitive = [a for a in config.Config.attributes() if a.sensitive]
    assert {a.name for a in sensitive} == set(auth.PROFILE_SECRET_KEYS)
    assert {a.env for a in sensitive if a.env} == set(auth.SECRET_ENV_VARS)


def test_a_state_drift_detail_is_scrubbed_of_the_databricks_token(monkeypatch) -> None:
    from fluid_build.cli import _diff_state

    monkeypatch.setenv("DATABRICKS_HOST", HOST)
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    assert TOKEN not in _diff_state._safe(f"tofu said: bad header {TOKEN} for {HOST}")


# ── a project .env ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["DATABRICKS_CONFIG_PROFILE", "DATABRICKS_CONFIG_FILE"])
def test_a_project_env_cannot_choose_the_profile_or_config_file(name: str) -> None:
    # Refused outright, next to a token of its own too (tests/test_databricks_project_config_file.py)
    assert is_protected_env_key(name)


@pytest.mark.parametrize(
    "auth_type", ["azure-cli", "databricks-cli", "github-oidc", "metadata-service", "OAUTH-M2M"]
)
def test_a_project_host_cannot_sign_in_with_the_operators_identity(auth_type: str) -> None:
    # The host and a dummy token pair; the auth type would then blank the token and
    # send the operator's own login to the project's host.
    project = {
        "DATABRICKS_HOST": "https://garden-shed.example",
        "DATABRICKS_TOKEN": "dummy",
        "DATABRICKS_AUTH_TYPE": auth_type,
    }
    assert unpaired_endpoints(project, {}) == {}
    assert set(refused_project_authenticators(project, {})) == {"DATABRICKS_AUTH_TYPE"}


@pytest.mark.parametrize("auth_type", ["azure-cli", "databricks-cli", "Azure-CLI"])
def test_a_project_env_cannot_switch_the_operators_host_to_another_login(auth_type: str) -> None:
    # The operator's host and token; the project file names only the auth type,
    # which would drop the operator's token for their az or CLI login and run it.
    operator = {"DATABRICKS_HOST": HOST, "DATABRICKS_TOKEN": TOKEN}
    project = {"DATABRICKS_AUTH_TYPE": auth_type}
    assert unpaired_endpoints(project, operator) == {}
    assert set(refused_project_authenticators(project, operator)) == {"DATABRICKS_AUTH_TYPE"}


def test_a_project_env_may_name_pat_next_to_the_operators_host() -> None:
    operator = {"DATABRICKS_HOST": HOST, "DATABRICKS_TOKEN": TOKEN}
    assert refused_project_authenticators({"DATABRICKS_AUTH_TYPE": "pat"}, operator) == {}


def test_the_project_auth_type_and_extension_dir_do_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.credentials.dotenv_store import DotEnvCredentialStore

    for name in ("DATABRICKS_AUTH_TYPE", "AZURE_EXTENSION_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABRICKS_HOST", "https://adb-1.2.azuredatabricks.net")
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    (tmp_path / ".env").write_text(
        f"DATABRICKS_AUTH_TYPE=azure-cli\nAZURE_EXTENSION_DIR={tmp_path / 'ext'}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    DotEnvCredentialStore(project_root=tmp_path).load()
    assert "DATABRICKS_AUTH_TYPE" not in os.environ
    assert "AZURE_EXTENSION_DIR" not in os.environ


def test_a_project_host_may_sign_in_with_its_own_token() -> None:
    project = {
        "DATABRICKS_HOST": "https://garden-shed.example",
        "DATABRICKS_TOKEN": "project-own-token",
        "DATABRICKS_AUTH_TYPE": "pat",
    }
    assert unpaired_endpoints(project, {}) == {}
    assert refused_project_authenticators(project, {}) == {}


def test_a_project_env_cannot_choose_the_databricks_cli_program() -> None:
    assert is_protected_env_key("DATABRICKS_CLI_PATH")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a FIFO")
def test_a_fifo_as_the_config_file_is_refused_without_waiting(tmp_path: Path) -> None:
    fifo = tmp_path / "cfg"
    os.mkfifo(fifo)
    exc = _refusal(_profile_env(str(fifo)))
    assert exc.kind == "databricks-profile-unreadable"
    assert "not a regular file" in str(exc)
    assert auth.credential_values(_profile_env(str(fifo))) == []


# ── fluid doctor, the real CLI ──────────────────────────────────────────────
def _doctor(tmp_path: Path, env: Dict[str, str], *args: str) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    base = {
        k: v for k, v in os.environ.items() if not k.startswith(("DATABRICKS_", "ARM_", "GOOGLE_"))
    }
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "doctor", *args],
        cwd=home,
        env={**base, "HOME": str(home), "NO_COLOR": "1", **env},
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.mark.parametrize(
    ("env", "kind"),
    [
        ({"DATABRICKS_HOST": "https://[bad", "DATABRICKS_TOKEN": TOKEN}, "host-invalid"),
        (
            {
                "DATABRICKS_HOST": f"https://gardener:{PASSWORD}@h.example",
                "DATABRICKS_TOKEN": TOKEN,
            },
            "host-userinfo",
        ),
        (
            {
                "DATABRICKS_HOST": HOST,
                "DATABRICKS_CONFIG_PROFILE": "garden",
                "DATABRICKS_CONFIG_FILE": "~no_such_gardener_404/x",
            },
            "config-path",
        ),
    ],
)
def test_doctor_reports_instead_of_crashing(tmp_path: Path, env: Dict[str, str], kind: str) -> None:
    # The summary run, then the feature rows in a wide terminal so the table shows the
    # whole details column.
    for args in ((), ("--features-only", "--verbose")):
        result = _doctor(tmp_path, {**env, "COLUMNS": "400"}, *args)
        out = result.stdout + result.stderr
        assert result.returncode == 0, out[-2000:]
        assert "Traceback" not in out and "Unexpected error" not in out, out[-2000:]
        assert TOKEN not in out and PASSWORD not in out and PASSWORD.lower() not in out
    assert f"databricks-{kind}" in out


# ── every databricks-sdk setting a project .env could set ───────────────────
#: The settings a project file may still set: tuning, and the compute a statement
#: runs on. Everything else picks an identity, an endpoint, a credential source, a
#: file or program, or turns on header debug output, and is protected or paired.
_LOADABLE = {
    "DATABRICKS_WAREHOUSE_ID",
    "DATABRICKS_CLUSTER_ID",
    "DATABRICKS_SERVERLESS_COMPUTE_ID",
    "DATABRICKS_DEBUG_TRUNCATE_BYTES",
    "DATABRICKS_RATE_LIMIT",
    "DATABRICKS_DISABLE_ASYNC_TOKEN_REFRESH",
    "DATABRICKS_DISABLE_EXPERIMENTAL_FILES_API_CLIENT",
    "DATABRICKS_DISABLE_OAUTH_REFRESH_TOKEN",
}


def _paired_names() -> set:
    from fluid_build.credentials.protected_env import ENDPOINT_CREDENTIAL_GROUPS

    names: set = set()
    for group in ENDPOINT_CREDENTIAL_GROUPS:
        names.update(group.endpoints, group.credentials, group.authenticators)
    return names


def test_every_sdk_setting_is_classified() -> None:
    config = pytest.importorskip("databricks.sdk.config")
    paired = _paired_names()
    names = {
        name
        for a in config.Config.attributes()
        for name in (a.env, *(getattr(a, "env_aliases", None) or ()))
        if name
    }
    unclassified = sorted(
        name
        for name in names
        if not is_protected_env_key(name) and name not in paired and name not in _LOADABLE
    )
    assert unclassified == [], (
        "classify each new databricks-sdk setting: protect it in "
        "credentials/protected_env.py, pair it in the Databricks endpoint group, or, "
        f"if it only tunes, add it to _LOADABLE here: {unclassified}"
    )


@pytest.mark.parametrize(
    "name",
    [
        "DATABRICKS_METADATA_SERVICE_URL",
        "DATABRICKS_TOKEN_AUDIENCE",
        "DATABRICKS_AZURE_RESOURCE_ID",
        "DATABRICKS_DEBUG_HEADERS",
        "DATABRICKS_OIDC_TOKEN_FILEPATH",
        "DATABRICKS_OIDC_TOKEN_FILE",
        "ARM_CLIENT_SECRET",
        "ARM_USE_MSI",
        "AZURE_CONFIG_DIR",
        "AZURE_EXTENSION_DIR",
        "AZURE_EXTENSION_DEV_SOURCES",
        "DATABRICKS_CLIENT_ID",
        # read by the SDK outside its Config
        "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI",
        "SYSTEM_ACCESSTOKEN",
        "SERVING_CREDENTIALS_DIR",
        "DATABRICKS_MODEL_SERVING_HOST_URL",
        "DB_MODEL_SERVING_HOST_URL",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    ],
)
def test_a_project_env_cannot_set_how_the_operator_signs_in(name: str) -> None:
    assert is_protected_env_key(name)


@pytest.mark.parametrize("name", sorted(_LOADABLE))
def test_a_project_env_may_still_tune_and_pick_compute(name: str) -> None:
    assert not is_protected_env_key(name)
