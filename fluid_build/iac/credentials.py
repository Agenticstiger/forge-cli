# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``tofu`` child's environment: an allowlist, never a copy of ``os.environ``.

A ``tofu`` run gets the process basics (``PATH``, ``HOME``, user, locale, the
temporary directory), proxies and CA bundles, OpenTofu's own settings, and the
variables of the clouds the run talks to: the plugin's, the state backend's and
the state-encryption key's. Nothing else. An LLM API key, a GitHub token or the
Command Center's own secrets in the operator's environment never reach ``tofu``
or the provider processes it starts.

Each plugin declares what its provider reads: exact names in
``credential_env_vars`` and whole families in ``credential_env_prefixes``
(``AWS_``, ``SNOWFLAKE_``, ...). A family keeps every way a provider can
authenticate working: a named profile whose ``credential_process`` needs
``PATH`` and ``HOME``, a web identity token file, container credentials, GCP
application default credentials and impersonation, ``SNOWFLAKE_*``,
``DATABRICKS_*``. The state backend and the encryption key provider need their
own cloud's family whatever the plugin is (Snowflake state in S3), so
:func:`build_tofu_env` takes those clouds too.

OpenTofu's settings pass by name, plus ``TF_TOKEN_*`` (registry credentials).
Some never pass, after hashicorp/terraform-exec's ``prohibitedEnvVars``
(``tfexec/cmd.go``): ``TF_CLI_ARGS`` and ``TF_CLI_ARGS_<command>`` would add
flags to every command forge runs (``-auto-approve``, ``-target``,
``-lock=false``); ``TF_VAR_*`` would set the module's variables, which forge
sets itself; ``TF_ENCRYPTION`` would override the module's state encryption
(OpenTofu lets the environment win); ``TF_INPUT`` and ``TF_REATTACH_PROVIDERS``
(a provider process started elsewhere). A dropped ``TF_*`` variable is named
in a warning, never its value.

What a plugin derives for the child (``credential_env``) is laid over the
filtered environment by the caller, and the emitted ``.tf.json`` still never
carries a credential.

Borrowed: the prefix-plus-name allowlist of ``schedulers/airflow/fluid_apply.py``
and terraform-exec's prohibited list.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from .base import IacProviderPlugin

_LOG = logging.getLogger(__name__)

#: The process basics every ``tofu`` run keeps.
BASE_ENV_NAMES: FrozenSet[str] = frozenset(
    {
        # the process: where programs are, whose home and session it is (a
        # credential_process helper reads the user's keychain), the locale and
        # the temporary directory
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        # where tofu and the providers keep configuration and caches
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        # Windows: the system root (Go's network stack needs it), the profile
        # and application data directories (tofu reads %APPDATA%\tofu.rc)
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERNAME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        # proxies and CA bundles (Go reads SSL_CERT_FILE / SSL_CERT_DIR)
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        # go-plugin: where a provider's socket goes (a long macOS TMPDIR
        # overflows the socket path)
        "PLUGIN_UNIX_SOCKET_DIR",
    }
)

#: OpenTofu's own settings (opentofu.org/docs/cli/config/environment-variables/).
TOFU_ENV_NAMES: FrozenSet[str] = frozenset(
    {
        "TF_LOG",
        "TF_LOG_CORE",
        "TF_LOG_PROVIDER",
        "TF_LOG_PATH",
        "TF_DATA_DIR",
        "TF_WORKSPACE",
        "TF_IN_AUTOMATION",
        "TF_CLI_CONFIG_FILE",
        "TF_PLUGIN_CACHE_DIR",
        "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE",
        "TF_REGISTRY_DISCOVERY_RETRY",
        "TF_REGISTRY_CLIENT_TIMEOUT",
        "TF_PROVIDER_DOWNLOAD_RETRY",
        "TF_STATE_PERSIST_INTERVAL",
        "TF_IGNORE",
        "TF_APPEND_USER_AGENT",
    }
)

#: Registry and module-host credentials (``TF_TOKEN_<host>``) for a private
#: registry or provider mirror.
TOFU_ENV_PREFIXES: Tuple[str, ...] = ("TF_TOKEN_",)

#: What ``opentofu/setup-opentofu``'s default wrapper needs. With
#: ``tofu_wrapper: true`` (the default), the ``tofu`` on PATH is a Node script that
#: runs ``$TOFU_CLI_PATH/tofu-bin`` and records its output with ``setOutput``,
#: which writes to the ``GITHUB_OUTPUT`` file; without that file it prints the
#: outputs to stdout, after the JSON forge reads. Paths only, no credential.
TOFU_WRAPPER_ENV_NAMES: FrozenSet[str] = frozenset({"TOFU_CLI_PATH", "GITHUB_OUTPUT"})

#: The cloud families, declared once: the plugins name them, and so do the state
#: backend and the encryption key provider of the same cloud.
AWS_ENV_PREFIXES: Tuple[str, ...] = ("AWS_",)
#: ``GCE_METADATA_*`` are the metadata server overrides the Google auth library
#: reads (``GCE_METADATA_HOST``, ``GCE_METADATA_IP``, ``GCE_METADATA_ROOT``).
GCP_ENV_PREFIXES: Tuple[str, ...] = ("GOOGLE_", "GCLOUD_", "CLOUDSDK_", "GCE_METADATA_")

#: Names inside a family that no provider reads and that hold a key for
#: something else: model API keys (Gemini, Amazon Bedrock, Azure OpenAI).
EXCLUDED_ENV_NAMES: FrozenSet[str] = frozenset(
    {
        "GOOGLE_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AZURE_API_KEY",
    }
)
#: Whole families of model settings and keys inside a cloud's family (Azure
#: OpenAI, Azure AI Foundry).
EXCLUDED_ENV_PREFIXES: Tuple[str, ...] = ("AZURE_OPENAI_", "AZURE_AI_")

_CREDENTIAL = "a credential: a project may bring its own, and it goes only to the operator's host"
_TARGET = "names what the contract is applied to, which the contract may name too"
_TUNING = "changes neither where anything is sent nor what runs or is trusted"

#: What a project's dotenv file may set for ``tofu``, each with why, besides the endpoints and
#: credentials ``credentials/protected_env.py`` pairs. A family's prefix lets a project's value
#: through for these names only (:func:`build_tofu_env`), so a setting the next provider release
#: brings is the operator's until it is listed here. ``tests/test_tofu_env_classification.py``
#: holds the names a plugin lists one by one to the same.
PROJECT_SETTINGS: Dict[str, str] = {
    **dict.fromkeys(
        (
            "AWS_ACCESS_KEY",
            "AWS_SECRET_KEY",
            "AWS_SECURITY_TOKEN",
            "CONFLUENT_CLOUD_API_KEY",
            "CONFLUENT_CLOUD_API_SECRET",
            "KAFKA_SASL_PASSWORD",
            "KAFKA_SASL_USERNAME",
            "SCHEMA_REGISTRY_API_KEY",
            "SCHEMA_REGISTRY_API_SECRET",
            "SNOWFLAKE_OAUTH_CLIENT_ID",
            "SNOWFLAKE_TOKEN_ACCESSOR_CLIENT_ID",
            "SNOWFLAKE_TOKEN_ACCESSOR_CLIENT_SECRET",
            "SNOWFLAKE_TOKEN_ACCESSOR_REFRESH_TOKEN",
            "SNOWFLAKE_USER",
            "TABLEFLOW_API_KEY",
            "TABLEFLOW_API_SECRET",
        ),
        _CREDENTIAL,
    ),
    **dict.fromkeys(
        ("AWS_DEFAULT_PROFILE", "AWS_PROFILE"),
        "picks one of the operator's own profiles: a project names the one it is deployed with, "
        "and what the profile holds stays the operator's",
    ),
    "SNOWFLAKE_TFC_WORKLOAD_IDENTITY_TOKEN_TAG": (
        "says which of the run's own workload tokens is read; whether one signs in is not a "
        "project's to choose (SNOWFLAKE_AUTHENTICATOR)"
    ),
    "BAO_TOKEN": "yields to the operator's own token (refused_project_vault_tokens)",
    **dict.fromkeys(
        (
            "AWS_ACCOUNT_ID",
            "AWS_DEFAULT_REGION",
            "AWS_REGION",
            "CONFLUENT_ENVIRONMENT_ID",
            "CONFLUENT_ORGANIZATION_ID",
            "DATABRICKS_CATALOG",
            "DATABRICKS_CLUSTER_ID",
            "DATABRICKS_HTTP_PATH",
            "DATABRICKS_SCHEMA",
            "DATABRICKS_SERVERLESS_COMPUTE_ID",
            "DATABRICKS_STAGING_VOLUME",
            "DATABRICKS_WAREHOUSE_ID",
            "GCLOUD_PROJECT",
            "GCLOUD_REGION",
            "GCLOUD_ZONE",
            "GOOGLE_BILLING_ACCOUNT",
            "GOOGLE_BILLING_PROJECT",
            "GOOGLE_CLOUD_LOCATION",
            "GOOGLE_CLOUD_PROJECT",
            "GOOGLE_CLOUD_QUOTA_PROJECT",
            "GOOGLE_CLOUD_REGION",
            "GOOGLE_PROJECT",
            "GOOGLE_REGION",
            "GOOGLE_ZONE",
            "SNOWFLAKE_DATABASE",
            "SNOWFLAKE_FLUID_SCHEMA",
            "SNOWFLAKE_ROLE",
            "SNOWFLAKE_SCHEMA",
            "SNOWFLAKE_WAREHOUSE",
        ),
        _TARGET,
    ),
    **dict.fromkeys(
        (
            "AWS_EC2_METADATA_DISABLED",
            "AWS_MAX_ATTEMPTS",
            "AWS_RETRY_MODE",
            "AWS_S3_US_EAST_1_REGIONAL_ENDPOINT",
            "AWS_SDK_UA_APP_ID",
            "AWS_USE_DUALSTACK_ENDPOINT",
            "AWS_USE_FIPS_ENDPOINT",
            "DATABRICKS_HTTP_TIMEOUT_SECONDS",
            "DATABRICKS_RATE_LIMIT",
            "DATABRICKS_RETRY_TIMEOUT_SECONDS",
            "LANG",
            "LANGUAGE",
            "LC_ALL",
            "LC_CTYPE",
            "LOGNAME",
            "SNOWFLAKE_CLIENT_IP",
            "SNOWFLAKE_CLIENT_REQUEST_MFA_TOKEN",
            "SNOWFLAKE_CLIENT_STORE_TEMPORARY_CREDENTIAL",
            "SNOWFLAKE_CLIENT_TIMEOUT",
            "SNOWFLAKE_DISABLE_CONSOLE_LOGIN",
            "SNOWFLAKE_DISABLE_QUERY_CONTEXT_CACHE",
            "SNOWFLAKE_ENABLE_SINGLE_USE_REFRESH_TOKENS",
            "SNOWFLAKE_EXTERNAL_BROWSER_TIMEOUT",
            "SNOWFLAKE_INCLUDE_RETRY_REASON",
            "SNOWFLAKE_JWT_CLIENT_TIMEOUT",
            "SNOWFLAKE_JWT_EXPIRE_TIMEOUT",
            "SNOWFLAKE_KEEP_SESSION_ALIVE",
            "SNOWFLAKE_LOGIN_TIMEOUT",
            "SNOWFLAKE_MAX_RETRY_COUNT",
            "SNOWFLAKE_OAUTH_SCOPE",
            "SNOWFLAKE_PASSCODE_IN_PASSWORD",
            "SNOWFLAKE_REQUEST_TIMEOUT",
            "SNOWFLAKE_VALIDATE_DEFAULT_PARAMETERS",
            "TF_APPEND_USER_AGENT",
            "TF_IGNORE",
            "TF_IN_AUTOMATION",
            "TF_PROVIDER_DOWNLOAD_RETRY",
            "TF_REGISTRY_CLIENT_TIMEOUT",
            "TF_REGISTRY_DISCOVERY_RETRY",
            "TF_STATE_PERSIST_INTERVAL",
            "TZ",
            "USER",
            "USERNAME",
        ),
        _TUNING,
    ),
}


def _is_left_to_the_operator(name: str, value: str) -> bool:
    """Whether *value* is a project file's, for a setting nobody decided a project may make."""
    from fluid_build.credentials.dotenv_store import project_value_in_effect
    from fluid_build.credentials.protected_env import (
        LOADABLE_UNDER_PROTECTED_PREFIX,
        in_endpoint_group,
    )

    return (
        name not in PROJECT_SETTINGS
        and name not in LOADABLE_UNDER_PROTECTED_PREFIX
        # a registry's own token, which goes to that registry
        and not name.startswith(TOFU_ENV_PREFIXES)
        and not in_endpoint_group(name)
        and project_value_in_effect(name, {name: value})
    )


#: The clouds a state backend block (``terraform.backend``) authenticates with.
_BACKEND_CLOUDS: Dict[str, str] = {"s3": "aws", "gcs": "gcp"}

#: Families by cloud, for the state backend and the encryption key provider.
_CLOUD_ENV: Dict[str, Tuple[str, ...]] = {"aws": AWS_ENV_PREFIXES, "gcp": GCP_ENV_PREFIXES}


def backend_clouds(backend: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
    """The clouds a ``terraform.backend`` block authenticates with (``()`` for local state)."""
    return tuple(_BACKEND_CLOUDS[kind] for kind in (backend or {}) if kind in _BACKEND_CLOUDS)


#: Plugins already warned about (once per process).
_WARNED: set = set()


def _warn_undeclared(plugin: IacProviderPlugin) -> None:
    """A plugin written before the allowlist (no ``credential_env_prefixes``) is named once."""
    name = str(getattr(plugin, "name", None) or type(plugin).__name__)
    if name in _WARNED:
        return
    _WARNED.add(name)
    _LOG.warning(
        json.dumps(
            {
                "event": "tofu_env_plugin_undeclared",
                "plugin": name,
                "message": (
                    f"The IaC plugin {name} declares no credential_env_prefixes: tofu gets only "
                    "its credential_env_vars and the basics. If its provider reads other "
                    "variables, declare them (iac/base.py)."
                ),
            }
        )
    )


def _allowance(
    plugin: Optional[IacProviderPlugin], clouds: Iterable[str]
) -> Tuple[FrozenSet[str], Tuple[str, ...]]:
    names = set(BASE_ENV_NAMES) | set(TOFU_ENV_NAMES) | set(TOFU_WRAPPER_ENV_NAMES)
    prefixes = list(TOFU_ENV_PREFIXES)
    if plugin is not None:
        if getattr(plugin, "credential_env_prefixes", None) is None:
            _warn_undeclared(plugin)
        names.update(getattr(plugin, "credential_env_vars", ()) or ())
        prefixes.extend(getattr(plugin, "credential_env_prefixes", ()) or ())
    for cloud in clouds:
        prefixes.extend(_CLOUD_ENV.get(cloud, ()))
    return frozenset(names), tuple(dict.fromkeys(prefixes))


def allowed_env_name(
    name: str, plugin: Optional[IacProviderPlugin] = None, *, clouds: Iterable[str] = ()
) -> bool:
    """Whether ``name`` reaches a ``tofu`` run of ``plugin`` that also uses ``clouds``."""
    names, prefixes = _allowance(plugin, clouds)
    return _allowed(name, names, prefixes)


def _allowed(name: str, names: FrozenSet[str], prefixes: Tuple[str, ...]) -> bool:
    if name in EXCLUDED_ENV_NAMES or name.startswith(EXCLUDED_ENV_PREFIXES):
        return False
    return name in names or any(name.startswith(prefix) for prefix in prefixes)


def build_tofu_env(
    plugin: Optional[IacProviderPlugin] = None,
    *,
    clouds: Iterable[str] = (),
    base: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """The environment for a ``tofu`` child process: ``base`` (``os.environ``) filtered.

    ``plugin`` is the run's IaC plugin, ``clouds`` the other clouds the run
    authenticates with (:func:`backend_clouds` of the state backend, the
    encryption key provider's). Callers lay the plugin's ``credential_env``
    overlay, and any value forge resolved for the run, over the result.
    """
    source = os.environ if base is None else base
    names, prefixes = _allowance(plugin, tuple(clouds))
    env = {key: value for key, value in source.items() if _allowed(key, names, prefixes)}
    if plugin is None or type(plugin).__module__.startswith("fluid_build."):
        # let through by a family alone, and the project's: another vendor's plugin may count
        # on such a value, forge's own do not
        _leave_out_project_settings(env)
    if getattr(plugin, "name", None) == "snowflake":
        # gosnowflake, the provider's driver, probes the cloud it runs on at each sign-in
        from fluid_build.providers._snowflake_sign_in import child_environment

        child_environment(env, source)
    dropped = sorted(key for key in source if key.startswith("TF_") and key not in env)
    if dropped:
        _LOG.warning(
            json.dumps(
                {
                    "event": "tofu_env_dropped",
                    "names": dropped,
                    "message": (
                        "These OpenTofu variables in the environment do not reach tofu: "
                        "TF_CLI_ARGS* would change every command forge runs, TF_VAR_* "
                        "would set the module's variables, TF_ENCRYPTION would override "
                        "its state encryption (set FLUID_STATE_ENCRYPTION instead)."
                    ),
                }
            )
        )
    return env


def _leave_out_project_settings(env: Dict[str, str]) -> None:
    """Drop, and name, each variable of a project file that nobody listed as a project's."""
    left_out = sorted(name for name, value in env.items() if _is_left_to_the_operator(name, value))
    for name in left_out:
        del env[name]
    if left_out:
        _LOG.warning(
            json.dumps(
                {
                    "event": "tofu_env_project_settings_ignored",
                    "names": left_out,
                    "message": (
                        "These variables come from a project dotenv file and do not reach tofu: "
                        "forge does not know them as settings a project makes. Export them in "
                        "your shell or CI environment if you meant to set them."
                    ),
                }
            )
        )


def credential_report(
    plugin: IacProviderPlugin, env: Mapping[str, str]
) -> Tuple[List[str], List[str]]:
    """Split a plugin's credential env vars into ``(present, absent)``.

    Informational only: providers also accept file-based credentials
    (``~/.aws/credentials``, GCP ADC), so an absent env var does not by
    itself mean credentials are unavailable.
    """
    present: List[str] = []
    absent: List[str] = []
    for var in getattr(plugin, "credential_env_vars", ()):
        (present if env.get(var) else absent).append(var)
    return present, absent
