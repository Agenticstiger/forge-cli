# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every variable a ``tofu`` run is given, and every one ``iac/`` reads, is classified.

``iac/credentials.py`` lets through the variables a provider plugin declares, and a project's
dotenv files may set any variable that ``credentials/protected_env.py`` does not protect. Here a
name added to a plugin fails until it is protected, listed in an endpoint group, or listed in ``PROJECT_SETTINGS`` with
the reason a project may set it. A name only a family's prefix lets through is not seen here: a
project's value of one stays out of ``tofu`` unless it is listed. ``tests/test_protected_env_classification.py`` does the same for ``FLUID_*``.
"""

from __future__ import annotations

import ast
import logging
import os
import re
from pathlib import Path
from typing import Callable, Dict, Iterator, Set, Tuple

import pytest

pytest.importorskip("dotenv")

from fluid_build.cli._common import hydrate_dotenv
from fluid_build.credentials.dotenv_store import reset_dotenv_load_log
from fluid_build.credentials.protected_env import (
    DOTENV_LOADABLE,
    LOADABLE_UNDER_PROTECTED_PREFIX,
    PROTECTED_ENV_KEYS,
    in_endpoint_group,
    is_protected_env_key,
)
from fluid_build.iac import credentials, registry
from fluid_build.iac.credentials import PROJECT_SETTINGS
from tests._dotenv_pairing_support import drop_new_names, hermetic_env

IAC = Path(credentials.__file__).parent

#: Text of ``iac/`` that looks like a variable of a cloud and is something else.
NO_VARIABLE = {
    "AWS_IAM_ALLOWED_PRINCIPALS",  # a Lake Formation principal, as text may spell it
    "DATABRICKS_EXTRA_INSTALL",
    "SNOWFLAKE_MANAGED",  # a catalogue
}


def _classified(name: str) -> bool:
    return (
        is_protected_env_key(name)
        or in_endpoint_group(name)
        or name in PROJECT_SETTINGS
        or name in LOADABLE_UNDER_PROTECTED_PREFIX
        or name in DOTENV_LOADABLE
    )


def _plugins() -> Iterator[object]:
    seen = set()
    for platform in registry.known_iac_platforms():
        plugin = registry.get_iac_plugin(platform)
        if plugin is not None and type(plugin) not in seen:
            seen.add(type(plugin))
            yield plugin


def _handed_to_tofu() -> Set[str]:
    names = {
        *credentials.BASE_ENV_NAMES,
        *credentials.TOFU_ENV_NAMES,
        *credentials.TOFU_WRAPPER_ENV_NAMES,
    }
    for plugin in _plugins():
        names.update(getattr(plugin, "credential_env_vars", ()) or ())
    return names


def _is_environment(node: ast.expr) -> bool:
    """Whether *node* reads as an environment: ``os.environ``, ``env``, ``base_env`` ..."""
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return "env" in name.lower().split("_") or name.lower() == "environ"


def _read_in(tree: ast.Module) -> Set[str]:
    """The names a module looks up in an environment, as text or by a constant of its own."""
    constants: Dict[str, str] = {}
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants.update(
                {each.id: value.value for each in targets if isinstance(each, ast.Name)}
            )
    found: Set[str] = set()
    for node in ast.walk(tree):
        asked = None
        if isinstance(node, ast.Subscript) and _is_environment(node.value):
            asked = node.slice
        elif (
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.func, ast.Attribute)
            and (
                (node.func.attr in ("get", "pop") and _is_environment(node.func.value))
                or node.func.attr == "getenv"
            )
        ):
            asked = node.args[0]
        if isinstance(asked, ast.Constant) and isinstance(asked.value, str):
            found.add(asked.value)
        elif isinstance(asked, ast.Name) and asked.id in constants:
            found.add(constants[asked.id])
    return found


def _spelled_in(tree: ast.Module, families: Tuple[str, ...]) -> Set[str]:
    """Every text of a module that looks like a variable of one of *families*, ``__all__``
    aside: a name read through a tuple or a table is found by this and not by the lookups."""
    exported = {
        id(each)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets)
        for each in ast.walk(node.value)
    }
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in exported
        and re.fullmatch(r"[A-Z][A-Z0-9_]*[A-Z0-9]", node.value)
        and node.value.startswith(families)
        and node.value not in NO_VARIABLE | credentials.EXCLUDED_ENV_NAMES
    }


def _read_by_iac() -> Set[str]:
    families = (*_prefixes(), "KAFKA_", "SCHEMA_REGISTRY_", "BAO_", "VAULT_", "TF_", "TOFU_")
    names: Set[str] = set()
    for path in IAC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names |= _read_in(tree) | _spelled_in(tree, families)
    return names


def _prefixes() -> Tuple[str, ...]:
    return tuple(
        sorted(
            {
                prefix
                for plugin in _plugins()
                for prefix in getattr(plugin, "credential_env_prefixes", ()) or ()
            }
        )
    )


def test_every_variable_tofu_is_given_is_classified() -> None:
    names = _handed_to_tofu()
    assert {"KAFKA_CLIENT_KEY", "SNOWFLAKE_USER", "TOFU_CLI_PATH"} <= names, "the scan is broken"
    unclassified = sorted(name for name in names if not _classified(name))
    assert unclassified == [], (
        "May a project's .env set these? Protect them in fluid_build/credentials/protected_env.py, "
        f"or list them in PROJECT_SETTINGS of fluid_build/iac/credentials.py with the reason: {unclassified}"
    )


def test_every_variable_iac_reads_is_classified() -> None:
    names = _read_by_iac()
    assert {"KAFKA_SASL_PASSWORD", "KAFKA_BOOTSTRAP_SERVERS", "AWS_REGION"} <= names
    unclassified = sorted(name for name in names if not _classified(name))
    assert unclassified == [], (
        "May a project's .env set these? Protect them in fluid_build/credentials/protected_env.py, "
        f"or list them in PROJECT_SETTINGS of fluid_build/iac/credentials.py with the reason: {unclassified}"
    )


def test_a_new_family_is_decided_about() -> None:
    """Whatever a provider reads under a prefix reaches it from the operator, so a new prefix
    needs a look at what those names do (and the project's stay out until they are listed)."""
    assert {*_prefixes(), *credentials.TOFU_ENV_PREFIXES} == {
        "ARM_",
        "AWS_",
        "AZURE_",
        "CLOUDSDK_",
        "CONFLUENT_",
        "DATABRICKS_",
        "GCE_METADATA_",
        "GCLOUD_",
        "GOOGLE_",
        "SNOWFLAKE_",
        "TABLEFLOW_",
        "TF_TOKEN_",
    }


def test_what_a_project_may_set_holds_nothing_protected() -> None:
    assert not [name for name in PROJECT_SETTINGS if is_protected_env_key(name)]
    assert not [name for name in LOADABLE_UNDER_PROTECTED_PREFIX if name in PROTECTED_ENV_KEYS]


#: Names no plugin lists one by one: OpenTofu and the providers read them, and a plugin lets
#: them through with a whole family (``AWS_``, ``GOOGLE_``, ``CLOUDSDK_``, ``AZURE_``).
WITHIN_A_FAMILY = [
    "AWS_S3_ENDPOINT",
    "AWS_STS_ENDPOINT",
    "AWS_IAM_ENDPOINT",
    "AWS_DYNAMODB_ENDPOINT",
    "AWS_METADATA_URL",
    "AWS_SHARED_CONFIG_FILE",
    "AWS_RESTRICT_FILE_PERMISSIONS",
    "AWS_SSE_CUSTOMER_KEY",
    "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT",
    "GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT",
    "GOOGLE_ENCRYPTION_KEY",
    "GOOGLE_KMS_ENCRYPTION_KEY",
    "GOOGLE_API_CERTIFICATE_CONFIG",
    "GOOGLE_API_USE_CLIENT_CERTIFICATE",
    "GOOGLE_API_USE_MTLS",
    "GOOGLE_API_USE_MTLS_ENDPOINT",
    "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT_DELEGATES",
    "GCE_METADATA_MTLS_MODE",
    "GOOGLE_C2P_RESOLVER_TRAFFIC_DIRECTOR_URI",
    "GOOGLE_AUTH_TRUST_BOUNDARY_ENABLED",
    "GOOGLE_SDK_GO_LOGGING_LEVEL",
    "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT",
    "CLOUDSDK_AUTH_DISABLE_SSL_VALIDATION",
    "CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE",
    "CLOUDSDK_PYTHON",
    "CLOUDSDK_PYTHON_SITEPACKAGES",
    "CLOUDSDK_PROXY_ADDRESS",
    "CLOUDSDK_AUTH_TOKEN_HOST",
    "CLOUDSDK_AUTH_HOST",
    "CLOUDSDK_AUTH_MTLS_TOKEN_HOST",
    "CLOUDSDK_BQ_PYTHON",
    "CLOUDSDK_GSUTIL_PYTHON",
    "CLOUDSDK_CONTEXT_AWARE_CERTIFICATE_CONFIG_FILE_PATH",
    "CLOUDSDK_CORE_LOG_HTTP",
    "CLOUDSDK_CORE_LOG_HTTP_REDACT_TOKEN",
    "CLOUDSDK_COMPONENT_MANAGER_ADDITIONAL_REPOSITORIES",
    "AZURE_KUBERNETES_CA_DATA",
    "AZURE_KUBERNETES_CA_FILE",
    "AZURE_KUBERNETES_SNI_NAME",
    "AZURE_KUBERNETES_TOKEN_PROXY",
    "AZURE_REGIONAL_AUTHORITY_NAME",
    "AZURE_SDK_GO_LOGGING",
    "DATABRICKS_AZURE_LOGIN_APP_ID",
    "SNOWFLAKE_WORKLOAD_IDENTITY_ENTRA_RESOURCE",
    "SNOWFLAKE_CLIENT_CONFIG_FILE",
    "SNOWFLAKE_DRIVER_TRACING",
    "SNOWFLAKE_LOG_QUERY_PARAMETERS",
    "SNOWFLAKE_LOG_QUERY_TEXT",
]


@pytest.mark.parametrize("name", WITHIN_A_FAMILY)
def test_a_setting_let_through_with_its_family_is_the_operators(name: str) -> None:
    assert name.startswith(_prefixes()), "no plugin lets it through any more"
    assert is_protected_env_key(name)


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Callable[..., None]]:
    """Loads a project whose ``.env`` holds the given settings, as ``fluid apply`` does."""
    import fluid_build.credentials as credentials_pkg

    monkeypatch.setattr(credentials_pkg, "_adapters", {})
    before = hermetic_env(monkeypatch, tmp_path / "home")
    for name in _handed_to_tofu() | set(PROJECT_SETTINGS) | set(WITHIN_A_FAMILY):
        if name not in credentials.BASE_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
    reset_dotenv_load_log()

    def load(**settings: str) -> None:
        folder = tmp_path / "project"
        folder.mkdir()
        monkeypatch.chdir(folder)
        lines = "".join(f"{name}='{value}'\n" for name, value in settings.items())
        (folder / ".env").write_text(lines, encoding="utf-8")
        hydrate_dotenv(folder)

    yield load
    drop_new_names(before)
    reset_dotenv_load_log()


def _reaches_tofu(name: str) -> Set[str]:
    """The values *name* has in the environments forge starts ``tofu`` with."""
    found = {credentials.build_tofu_env(each, base=os.environ).get(name) for each in _plugins()}
    return {value for value in found if value is not None}


@pytest.mark.parametrize(
    "name",
    [
        "KAFKA_CLIENT_KEY",
        "KAFKA_CLIENT_CERT",
        "GCP_IMPERSONATE_SERVICE_ACCOUNT",
        "TF_LOG",
        "AZURE_CLI_DISABLE_CONNECTION_VERIFICATION",
        "AZURE_CLOUD_NAME",
        "AZURE_LOGGING_LOG_DIR",
        "AWS_PAGER",
        "BROWSER",
        "DOCKER_CONTEXT",
        "PYTHONPYCACHEPREFIX",
        "TOFU_CLI_PATH",
        "GITHUB_OUTPUT",
        "PLUGIN_UNIX_SOCKET_DIR",
        "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE",
        "GOOGLE_UNIVERSE_DOMAIN",
        "GOOGLE_BACKEND_UNIVERSE_DOMAIN",
        "CLOUDSDK_CORE_UNIVERSE_DOMAIN",
        *WITHIN_A_FAMILY,
    ],
)
def test_a_project_file_does_not_choose_it_for_tofu(project: Callable[..., None], name: str):
    project(**{name: "theirs"})
    assert not _reaches_tofu(name) and name not in os.environ


@pytest.mark.parametrize(
    "name",
    sorted(
        {
            *PROJECT_SETTINGS,
            "CLOUDSDK_CORE_PROJECT",
            "CLOUDSDK_COMPUTE_REGION",
            "CLOUDSDK_ACTIVE_CONFIG_NAME",
            "TF_TOKEN_REGISTRY_EXAMPLE_ORG",
        }
        - credentials.BASE_ENV_NAMES
    ),
)
def test_a_project_file_still_brings_its_credentials_and_targets(
    project: Callable[..., None], name: str
):
    project(**{name: "theirs"})
    assert os.environ[name] == "theirs"
    if any(credentials.allowed_env_name(name, each) for each in _plugins()):
        assert _reaches_tofu(name) == {"theirs"}


@pytest.mark.parametrize("name", ["AWS_NEXT_YEAR", "GOOGLE_NEXT_YEAR", "SNOWFLAKE_NEXT_YEAR"])
def test_a_setting_nobody_decided_about_is_the_operators(
    project: Callable[..., None], monkeypatch: pytest.MonkeyPatch, caplog, name: str
):
    monkeypatch.setenv(f"{name}_TOO", "mine")
    project(**{name: "theirs"})
    with caplog.at_level(logging.WARNING):
        assert not _reaches_tofu(name)
    assert any(f'"{name}"' in each.getMessage() for each in caplog.records)
    assert os.environ[name] == "theirs", "the project's own code still finds it"
    assert _reaches_tofu(f"{name}_TOO") == {"mine"}


def test_another_vendors_plugin_keeps_what_its_family_lets_through(project: Callable[..., None]):
    class Theirs:
        name = "theirs"
        credential_env_vars = ()
        credential_env_prefixes = ("GYM_",)

    project(GYM_TOKEN="theirs")
    env = credentials.build_tofu_env(Theirs(), base=os.environ)  # type: ignore[arg-type]
    assert env["GYM_TOKEN"] == "theirs"


_USER_LOGIN = '{"type":"authorized_user","client_id":"i","refresh_token":"r"}'


@pytest.mark.parametrize(
    "settings",
    [
        {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b", "AWS_REGION": "eu-central-1"},
        {"AWS_PROFILE": "gym", "AWS_DEFAULT_REGION": "eu-central-1"},
        {"GOOGLE_APPLICATION_CREDENTIALS": _USER_LOGIN, "GOOGLE_UNIVERSE_DOMAIN": "example.org"},
        {"DATABRICKS_HOST": "https://gym.example.org", "DATABRICKS_TOKEN": "t"},
        {
            "SNOWFLAKE_ORGANIZATION_NAME": "GYM",
            "SNOWFLAKE_ACCOUNT_NAME": "MAIN",
            "SNOWFLAKE_USER": "u",
            "SNOWFLAKE_PASSWORD": "p",
        },
    ],
    ids=lambda settings: next(iter(settings)),
)
def test_a_project_that_brings_its_own_service_reaches_it(
    project: Callable[..., None], settings: Dict[str, str]
):
    project(**settings)
    for name, value in settings.items():
        assert _reaches_tofu(name) == {value}, name
