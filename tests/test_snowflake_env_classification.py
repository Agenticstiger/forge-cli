# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every environment name the Snowflake provider and connector read is classified.

A name that chooses where sign-in settings or tokens are read or written, how the
server is verified, or where traffic or a browser is sent is protected: a project
``.env`` may not set it. A name that is the sign-in identity, a credential a project
may bring, an endpoint name paired with a credential, or plain tuning loads, and is
listed in ``LOADABLE_BY_DESIGN`` with the reason. A provider upgrade that adds a
name fails here until the name is classified.
"""

from __future__ import annotations

import pytest

from fluid_build.credentials.protected_env import in_endpoint_group, is_protected_env_key
from fluid_build.iac.credentials import PROJECT_SETTINGS
from fluid_build.iac.versions import required_providers

# The constants of the provider's ``snowflakeenvs`` package at v2.25.0
# (pkg/internal/snowflakeenvs/snowflake_environment_variables.go).
PROVIDER_ENV_NAMES = (
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_ACCOUNT_NAME",
    "SNOWFLAKE_AUTHENTICATOR",
    "SNOWFLAKE_CERT_REVOCATION_CHECK_MODE",
    "SNOWFLAKE_CLIENT_IP",
    "SNOWFLAKE_CLIENT_REQUEST_MFA_TOKEN",
    "SNOWFLAKE_CLIENT_STORE_TEMPORARY_CREDENTIAL",
    "SNOWFLAKE_CLIENT_TIMEOUT",
    "SNOWFLAKE_CONFIG_PATH",
    "SNOWFLAKE_CRL_ALLOW_CERTIFICATES_WITHOUT_CRL_URL",
    "SNOWFLAKE_CRL_HTTP_CLIENT_TIMEOUT",
    "SNOWFLAKE_CRL_IN_MEMORY_CACHE_DISABLED",
    "SNOWFLAKE_CRL_ON_DISK_CACHE_DISABLED",
    "SNOWFLAKE_DISABLE_CONSOLE_LOGIN",
    "SNOWFLAKE_DISABLE_OCSP_CHECKS",
    "SNOWFLAKE_DISABLE_QUERY_CONTEXT_CACHE",
    "SNOWFLAKE_DISABLE_SAML_URL_CHECK",
    "SNOWFLAKE_DRIVER_TRACING",
    "SNOWFLAKE_ENABLE_SINGLE_USE_REFRESH_TOKENS",
    "SNOWFLAKE_EXTERNAL_BROWSER_TIMEOUT",
    "SNOWFLAKE_HOST",
    "SNOWFLAKE_INCLUDE_RETRY_REASON",
    "SNOWFLAKE_INSECURE_MODE",
    "SNOWFLAKE_JWT_CLIENT_TIMEOUT",
    "SNOWFLAKE_JWT_EXPIRE_TIMEOUT",
    "SNOWFLAKE_KEEP_SESSION_ALIVE",
    "SNOWFLAKE_LOGIN_TIMEOUT",
    "SNOWFLAKE_LOG_QUERY_PARAMETERS",
    "SNOWFLAKE_LOG_QUERY_TEXT",
    "SNOWFLAKE_MAX_RETRY_COUNT",
    "SNOWFLAKE_MIN_TLS_VERSION",
    "SNOWFLAKE_NO_PROXY",
    "SNOWFLAKE_OAUTH_AUTHORIZATION_URL",
    "SNOWFLAKE_OAUTH_CLIENT_ID",
    "SNOWFLAKE_OAUTH_CLIENT_SECRET",
    "SNOWFLAKE_OAUTH_REDIRECT_URI",
    "SNOWFLAKE_OAUTH_SCOPE",
    "SNOWFLAKE_OAUTH_TOKEN_REQUEST_URL",
    "SNOWFLAKE_OCSP_FAIL_OPEN",
    "SNOWFLAKE_OKTA_URL",
    "SNOWFLAKE_ORGANIZATION_NAME",
    "SNOWFLAKE_PASSCODE",
    "SNOWFLAKE_PASSCODE_IN_PASSWORD",
    "SNOWFLAKE_PASSWORD",
    "SNOWFLAKE_PORT",
    "SNOWFLAKE_PRIVATE_KEY",
    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
    "SNOWFLAKE_PROFILE",
    "SNOWFLAKE_PROTOCOL",
    "SNOWFLAKE_PROXY_HOST",
    "SNOWFLAKE_PROXY_PASSWORD",
    "SNOWFLAKE_PROXY_PORT",
    "SNOWFLAKE_PROXY_PROTOCOL",
    "SNOWFLAKE_PROXY_USER",
    "SNOWFLAKE_REQUEST_TIMEOUT",
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_SKIP_TOML_FILE_PERMISSION_VERIFICATION",
    "SNOWFLAKE_TFC_WORKLOAD_IDENTITY_TOKEN_TAG",
    "SNOWFLAKE_TMP_DIRECTORY_PATH",
    "SNOWFLAKE_TOKEN",
    "SNOWFLAKE_TOKEN_ACCESSOR_CLIENT_ID",
    "SNOWFLAKE_TOKEN_ACCESSOR_CLIENT_SECRET",
    "SNOWFLAKE_TOKEN_ACCESSOR_MIN_TLS_VERSION",
    "SNOWFLAKE_TOKEN_ACCESSOR_REDIRECT_URI",
    "SNOWFLAKE_TOKEN_ACCESSOR_REFRESH_TOKEN",
    "SNOWFLAKE_TOKEN_ACCESSOR_TOKEN_ENDPOINT",
    "SNOWFLAKE_TOKEN_FILE_PATH",
    "SNOWFLAKE_USER",
    "SNOWFLAKE_USE_LEGACY_TOML_FILE",
    "SNOWFLAKE_VALIDATE_DEFAULT_PARAMETERS",
    "SNOWFLAKE_WAREHOUSE",
    "SNOWFLAKE_WORKLOAD_IDENTITY_ENTRA_RESOURCE",
    "SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER",
)

# The names the connector's native core reads (found in its library, connector 5.4.0).
CONNECTOR_CORE_ENV_NAMES = (
    "SF_SKIP_WARNING_FOR_READ_PERMISSIONS_ON_CONFIG_FILE",
    "SF_TEST_BROWSER_OPENER",
    "SNOWFLAKE_DISABLE_PLATFORM_DETECTION",
    "SNOWFLAKE_HOME",
    "SNOWFLAKE_PLATFORM_DETECTION_TIMEOUT_MS",
    "SNOWFLAKE_RUNNING_INSIDE_XP",
    "SNOWFLAKE_RUNNING_INSIDE_SPCS",
    "SNOWFLAKE_TLS_CIPHERS",
    "SNOWFLAKE_WIF_ALLOWED_HOST_SUFFIXES",
    "SNOWFLAKE_ENABLE_AWS_WIF_OUTBOUND_TOKEN",
    "SF_TEMPORARY_CREDENTIAL_CACHE_DIR",
    "SF_TEMPORARY_CREDENTIAL_CACHE_FILE_NAME",
    "XDG_CACHE_HOME",
    "SNOWFLAKE_DISABLE_HTTP_CLIENT_CACHE",
    "SNOWFLAKE_TROUBLESHOOTING_ENABLED",
    "SNOWFLAKE_TROUBLESHOOTING_REPORT_PATH",
    "SNOWFLAKE_DEFAULT_CONNECTION_NAME",
    "SNOWFLAKE_CONNECTIONS",
    "SF_OCSP_RESPONSE_CACHE_DIR",
    "SF_OCSP_RESPONSE_CACHE_SERVER_URL",
)

_IDENTITY = "the sign-in identity"
_CREDENTIAL = "a credential a project may bring with its own"
_PAIRED = "paired with a credential by the Snowflake endpoint group"
_AUTHENTICATOR = "the authenticator rules decide which one a project may choose"
_TUNING = "tuning only: a timeout or count that writes no new location"

LOADABLE_BY_DESIGN = {
    "SNOWFLAKE_ACCOUNT": _PAIRED,
    "SNOWFLAKE_ACCOUNT_NAME": _PAIRED,
    "SNOWFLAKE_ORGANIZATION_NAME": _PAIRED,
    "SNOWFLAKE_HOST": _PAIRED,
    "SNOWFLAKE_PORT": _PAIRED,
    "SNOWFLAKE_PROTOCOL": _PAIRED,
    "SNOWFLAKE_AUTHENTICATOR": _AUTHENTICATOR,
    "SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER": _AUTHENTICATOR,
    "SNOWFLAKE_TFC_WORKLOAD_IDENTITY_TOKEN_TAG": "names which workload token to read, "
    "part of the sign-in identity",
    "SNOWFLAKE_USER": _IDENTITY,
    "SNOWFLAKE_ROLE": _IDENTITY,
    "SNOWFLAKE_WAREHOUSE": _IDENTITY,
    "SNOWFLAKE_PASSWORD": _CREDENTIAL,
    "SNOWFLAKE_PASSCODE": _CREDENTIAL,
    "SNOWFLAKE_PASSCODE_IN_PASSWORD": "says how the passcode is carried, with the credential",  # pragma: allowlist secret
    "SNOWFLAKE_PRIVATE_KEY": _CREDENTIAL,
    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": _CREDENTIAL,
    "SNOWFLAKE_TOKEN": _CREDENTIAL,
    "SNOWFLAKE_OAUTH_CLIENT_ID": _CREDENTIAL,
    "SNOWFLAKE_OAUTH_CLIENT_SECRET": _CREDENTIAL,
    "SNOWFLAKE_OAUTH_SCOPE": "the scope asked of the project's own OAuth client",
    "SNOWFLAKE_TOKEN_ACCESSOR_CLIENT_ID": _CREDENTIAL,
    "SNOWFLAKE_TOKEN_ACCESSOR_CLIENT_SECRET": _CREDENTIAL,
    "SNOWFLAKE_TOKEN_ACCESSOR_REFRESH_TOKEN": _CREDENTIAL,
    "SNOWFLAKE_CLIENT_IP": "the client address the project reports, no location",
    "SNOWFLAKE_CLIENT_REQUEST_MFA_TOKEN": "asks the server for a token cache, written "
    "to the location the protected cache names decide",
    "SNOWFLAKE_CLIENT_STORE_TEMPORARY_CREDENTIAL": "asks for a token cache, written to "
    "the location the protected cache names decide",
    "SNOWFLAKE_CLIENT_TIMEOUT": _TUNING,
    "SNOWFLAKE_DISABLE_CONSOLE_LOGIN": "turns a console prompt off, no location",
    "SNOWFLAKE_DISABLE_QUERY_CONTEXT_CACHE": _TUNING,
    "SNOWFLAKE_DISABLE_HTTP_CLIENT_CACHE": _TUNING,
    "SNOWFLAKE_ENABLE_SINGLE_USE_REFRESH_TOKENS": _TUNING,
    "SNOWFLAKE_EXTERNAL_BROWSER_TIMEOUT": _TUNING,
    "SNOWFLAKE_INCLUDE_RETRY_REASON": _TUNING,
    "SNOWFLAKE_JWT_CLIENT_TIMEOUT": _TUNING,
    "SNOWFLAKE_JWT_EXPIRE_TIMEOUT": _TUNING,
    "SNOWFLAKE_KEEP_SESSION_ALIVE": _TUNING,
    "SNOWFLAKE_LOGIN_TIMEOUT": _TUNING,
    "SNOWFLAKE_MAX_RETRY_COUNT": _TUNING,
    "SNOWFLAKE_REQUEST_TIMEOUT": _TUNING,
    "SNOWFLAKE_VALIDATE_DEFAULT_PARAMETERS": _TUNING,
    "SNOWFLAKE_PLATFORM_DETECTION_TIMEOUT_MS": _TUNING,
}

ALL_NAMES = tuple(dict.fromkeys(PROVIDER_ENV_NAMES + CONNECTOR_CORE_ENV_NAMES))


@pytest.mark.parametrize("name", ALL_NAMES)
def test_every_name_is_protected_or_loadable_by_design(name: str) -> None:
    assert is_protected_env_key(name) or name in LOADABLE_BY_DESIGN, (
        f"{name} is read by the Snowflake provider or connector and is not classified: "
        "protect it in credentials/protected_env.py or list it in LOADABLE_BY_DESIGN "
        "with the reason"
    )


def test_a_loadable_name_is_not_protected() -> None:
    assert [name for name in LOADABLE_BY_DESIGN if is_protected_env_key(name)] == []


@pytest.mark.parametrize("name", sorted(set(LOADABLE_BY_DESIGN) & set(PROVIDER_ENV_NAMES)))
def test_a_loadable_name_of_the_provider_reaches_tofu(name: str) -> None:
    """The provider reads it in ``tofu``, where a project's value needs a decision of its own."""
    assert name in PROJECT_SETTINGS or in_endpoint_group(name)


def test_every_loadable_name_is_one_the_lists_name() -> None:
    assert sorted(set(LOADABLE_BY_DESIGN) - set(ALL_NAMES)) == []


def test_the_lists_are_for_the_pinned_provider_version() -> None:
    pinned = required_providers("snowflake")["snowflake"]["version"]
    assert pinned == "~> 2.25.0", (
        f"the Snowflake provider pin is now {pinned}: re-read the provider's environment "
        "names and update PROVIDER_ENV_NAMES and CONNECTOR_CORE_ENV_NAMES, then this check"
    )
