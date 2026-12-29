# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/snowflake/util/config.py
"""Snowflake configuration utilities with secure credential resolution."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from fluid_build.credentials.resolver import refuse_contract_login_settings
from fluid_build.observability.secret_redactor import is_sensitive_key_name, register_secrets
from fluid_build.util.env_templates import SENSITIVE_REFUSE, SENSITIVE_RENDER, render_text

logger = logging.getLogger(__name__)

DEFAULT_WAREHOUSE = "COMPUTE_WH"
DEFAULT_SCHEMA = "PUBLIC"
_ACCOUNT_HOST_RE = re.compile(r"\.snowflakecomputing\.com$", re.IGNORECASE)
_ACCOUNT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")
_ACCOUNT_REGION_SEGMENT_RE = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+\Z")
_ACCOUNT_CLOUD_SUFFIXES = frozenset({"aws", "azure", "gcp"})

#: ``authenticator`` value of Snowflake workload identity federation.
WORKLOAD_IDENTITY_AUTHENTICATOR = "WORKLOAD_IDENTITY"


def is_workload_identity(settings: Mapping[str, Any]) -> bool:
    """A workload identity federation login. It names no user: Snowflake finds the
    service user from the token's issuer and subject."""
    authenticator = str(settings.get("authenticator") or "").strip().upper()
    return authenticator == WORKLOAD_IDENTITY_AUTHENTICATOR


# Keys that carry secret material. These MUST never appear in the `_sources`
# map returned to callers, nor be echoed into diagnostic reports.
SECRET_KEYS = frozenset({"password", "private_key_passphrase", "oauth_token"})


def _is_present(value: Any) -> bool:
    return value is not None and value != ""


def resolve_env_templates(value: Any) -> Any:
    """
    Resolve ``{{ env.VAR }}`` placeholders in one string from environment variables.

    The single-string primitive of the one resolver
    (:mod:`fluid_build.util.env_templates`): the placeholder of an unset variable
    is left intact, so a provider can decide for an optional field whether to
    fall back, and so is a credential-shaped one's. It is not for a stage that renders a contract: that is
    :func:`fluid_build.util.env_templates.render_contract`, which raises for an
    unset or empty variable. A value that is not a string comes back as it is.
    """
    if not isinstance(value, str):
        return value
    return render_text(value)


# Backwards-compatible private alias for existing internal call sites.
_resolve_env_templates = resolve_env_templates


#: The most characters a host name has (RFC 1035, 2.3.4).
_LONGEST_HOST = 255


def _normalize_account_identifier(account: Optional[str]) -> Optional[str]:
    """The identifier that ``account`` names, shortened until nothing is left to shorten: the
    checks and the connection each normalise it, some of them twice, and all have to end at the
    same account. Raises ``ValueError`` for a text that names none."""
    value = _shortened_account(account)
    if value is not None and "{{" not in value and len(value) > _LONGEST_HOST:
        # Said before the rounds below, whose number a text from a contract would set.
        raise ValueError(
            f"Invalid Snowflake account identifier: {len(value)} characters, and a host name has "
            f"at most {_LONGEST_HOST}."
        )
    while value is not None:  # each round takes a prefix or a suffix off
        shorter = _shortened_account(value)
        if shorter == value:
            break
        value = shorter
    return value


def _shortened_account(account: Optional[str]) -> Optional[str]:
    if not _is_present(account):
        return None

    value = str(account).strip()
    if "{{" in value and "}}" in value:
        return value

    if "://" in value:
        parsed = urlsplit(value)
        value = parsed.netloc or parsed.path
    elif "/" in value.strip("/"):
        raise ValueError(
            "Invalid Snowflake account identifier. Accepted forms include "
            "'org-account', 'xy12345', 'xy12345.region', "
            "'xy12345.region.aws', and full *.snowflakecomputing.com hostnames."
        )

    value = value.split("@")[-1]
    value = value.split("/", 1)[0]
    value = value.split("?", 1)[0]
    value = value.split("#", 1)[0]
    value = value.rstrip(".")
    value = _ACCOUNT_HOST_RE.sub("", value)
    value = value.strip()
    if not value:
        return None

    if value.lower().startswith("app-"):
        value = value[4:]

    segments = value.split(".")
    if any(not segment for segment in segments):
        raise ValueError(
            "Invalid Snowflake account identifier. Accepted forms include "
            "'org-account', 'xy12345', 'xy12345.region', "
            "'xy12345.region.aws', and full *.snowflakecomputing.com hostnames."
        )

    if not all(_ACCOUNT_SEGMENT_RE.match(segment) for segment in segments):
        raise ValueError(
            "Invalid Snowflake account identifier. Accepted forms include "
            "'org-account', 'xy12345', 'xy12345.region', "
            "'xy12345.region.aws', and full *.snowflakecomputing.com hostnames."
        )

    has_privatelink = False
    if segments and segments[-1].lower() == "privatelink":
        has_privatelink = True
        segments = segments[:-1]

    if not segments:
        raise ValueError(
            "Invalid Snowflake account identifier. Accepted forms include "
            "'org-account', 'xy12345', 'xy12345.region', "
            "'xy12345.region.aws', and full *.snowflakecomputing.com hostnames."
        )

    if len(segments) > 1 and segments[-1].lower() in _ACCOUNT_CLOUD_SUFFIXES:
        segments = segments[:-1]

    normalized = ".".join(segments)
    if "-" in segments[0] and len(segments) > 2:
        raise ValueError(
            "Invalid Snowflake organization/account identifier. Expected "
            "'org-account' or 'org-account.privatelink'."
        )
    if (
        "-" not in segments[0]
        and len(segments) > 1
        and not _ACCOUNT_REGION_SEGMENT_RE.match(segments[1])
    ):
        raise ValueError(
            "Invalid Snowflake account identifier. Accepted forms include "
            "'org-account', 'xy12345', 'xy12345.region', "
            "'xy12345.region.aws', and full *.snowflakecomputing.com hostnames."
        )

    if has_privatelink:
        normalized = f"{normalized}.privatelink"

    return normalized or None


def normalize_account_identifier(account: Optional[str]) -> Optional[str]:
    """``account`` as the connector reads it: a host, a scheme or an ``app-`` prefix removed, a
    cloud suffix dropped. ``None`` for a blank account; a :class:`ValueError` for text that is no
    account identifier."""
    return _normalize_account_identifier(account)


def _normalize_value(key: str, value: Any) -> Any:
    if not _is_present(value):
        return None

    if isinstance(value, str):
        # A setting that is itself a credential (``password``) signs in with it and goes
        # nowhere else; any other is a name or a place.
        value = render_text(
            value, sensitive=SENSITIVE_RENDER if is_sensitive_key_name(key) else SENSITIVE_REFUSE
        )
        value = value.strip()
        if not value:
            return None
        if key == "account":
            return _normalize_account_identifier(value)
        return value

    return value


def _first_present(values: list[tuple[Any, str]]) -> tuple[Any, Optional[str]]:
    for value, source in values:
        if _is_present(value):
            return value, source
    return None, None


def _iter_snowflake_bindings(
    contract: Mapping[str, Any],
) -> list[tuple[str, Dict[str, Any], Dict[str, Any]]]:
    bindings: list[tuple[str, Dict[str, Any], Dict[str, Any]]] = []

    top_binding = contract.get("binding", {})
    if isinstance(top_binding, Mapping) and top_binding.get("platform") == "snowflake":
        bindings.append(
            ("contract.binding", dict(top_binding), dict(top_binding.get("location", {})))
        )

    for index, expose in enumerate(contract.get("exposes", []) or []):
        if not isinstance(expose, Mapping):
            continue
        binding = expose.get("binding", {})
        if isinstance(binding, Mapping) and binding.get("platform") == "snowflake":
            legacy_location = expose.get("location", {})
            # Fall back to legacy when binding.location is missing OR empty;
            # `binding.get("location", ...)` alone doesn't handle empty dicts.
            location = binding.get("location") or legacy_location or {}
            bindings.append((f"exposes[{index}].binding", dict(binding), dict(location or {})))

    return bindings


def _refuse_contract_login_settings(
    contract: Mapping[str, Any],
    binding_candidates: list[tuple[str, Dict[str, Any], Dict[str, Any]]],
) -> None:
    """Refuse a contract that sets the Snowflake ``user`` or ``authenticator``.

    Wherever it is written: the ``location`` or ``properties`` of a Snowflake
    binding (the contract's own or an expose's), or the resources (or binding)
    of a build that runs on Snowflake. Both settings come from the operator's
    environment (``SNOWFLAKE_USER``, ``SNOWFLAKE_AUTHENTICATOR``) only.
    Raises ``ContractLoginSettingError`` (``credentials.resolver``), which names the path
    and no value.
    """
    for binding_path, binding, location in binding_candidates:
        refuse_contract_login_settings(location, f"{binding_path}.location")
        refuse_contract_login_settings(binding.get("properties"), f"{binding_path}.properties")

    for index, build in enumerate(contract.get("builds", []) or []):
        if not isinstance(build, Mapping):
            continue
        execution = build.get("execution", {})
        runtime = execution.get("runtime", {}) if isinstance(execution, Mapping) else {}
        if isinstance(runtime, Mapping) and runtime.get("platform") == "snowflake":
            refuse_contract_login_settings(
                runtime.get("resources"), f"builds[{index}].execution.runtime.resources"
            )
        binding = build.get("binding")
        if isinstance(binding, Mapping) and binding.get("platform") == "snowflake":
            refuse_contract_login_settings(
                binding.get("location"), f"builds[{index}].binding.location"
            )
            refuse_contract_login_settings(
                binding.get("properties"), f"builds[{index}].binding.properties"
            )


def _extract_contract_settings(
    contract: Optional[Mapping[str, Any]],
) -> tuple[Dict[str, Any], Dict[str, str]]:
    if not contract:
        return {}, {}

    settings: Dict[str, Any] = {}
    sources: Dict[str, str] = {}

    binding_candidates = _iter_snowflake_bindings(contract)
    _refuse_contract_login_settings(contract, binding_candidates)

    def _pick(key: str, *candidates: tuple[Any, str]) -> None:
        value, source = _first_present(list(candidates))
        if _is_present(value):
            settings[key] = _normalize_value(key, value)
            if source:
                sources[key] = source

    for key in ["account", "database", "schema", "warehouse", "role", "user", "authenticator"]:
        candidates: list[tuple[Any, str]] = []
        for binding_path, binding, location in binding_candidates:
            properties = binding.get("properties", {}) if isinstance(binding, Mapping) else {}
            if key in location:
                candidates.append((location.get(key), f"{binding_path}.location.{key}"))
            if isinstance(properties, Mapping) and key in properties:
                candidates.append((properties.get(key), f"{binding_path}.properties.{key}"))
        _pick(key, *candidates)

    for index, build in enumerate(contract.get("builds", []) or []):
        if not isinstance(build, Mapping):
            continue
        execution = build.get("execution", {})
        runtime = execution.get("runtime", {}) if isinstance(execution, Mapping) else {}
        resources = runtime.get("resources", {}) if isinstance(runtime, Mapping) else {}
        if runtime.get("platform") != "snowflake" or not isinstance(resources, Mapping):
            continue

        for key in ["warehouse", "database", "schema", "role"]:
            if key not in settings and _is_present(resources.get(key)):
                settings[key] = _normalize_value(key, resources.get(key))
                sources[key] = f"builds[{index}].execution.runtime.resources.{key}"

    return settings, sources


def _resolve_with_adapter(
    key: str,
    cli_value: Any,
    *,
    project_root: Path,
    environment: Optional[str],
    pin_to_project: bool = False,
) -> tuple[Any, Optional[str]]:
    try:
        from fluid_build.credentials import CredentialConfig, get_snowflake_adapter

        adapter = get_snowflake_adapter(
            CredentialConfig(project_root=project_root, environment=environment or "dev")
        )
        value = adapter.get_credential(
            key, required=False, cli_value=cli_value, pin_to_project=pin_to_project
        )
        if _is_present(value):
            source = "explicit_or_contract" if _is_present(cli_value) else "credential_resolver"
            return value, source
        return None, None
    except Exception:
        # Constant-only log: ``cli_value`` (the credential) is in scope
        # via the closure. Don't include ``key`` or ``exc`` — keyring
        # adapter errors can echo credential values.
        logger.debug("Snowflake credential adapter unavailable")
        return None, None


def _operator_accounts() -> set[str]:
    """The accounts the operator named in their own environment, lower case.

    ``SNOWFLAKE_ACCOUNT`` and ``SF_ACCOUNT``, unless the value in effect came
    from the project's dotenv files: that is the project's choice, not theirs.
    """
    from fluid_build.credentials.dotenv_store import project_value_in_effect

    found: set[str] = set()
    for name in ("SNOWFLAKE_ACCOUNT", "SF_ACCOUNT"):
        raw = os.environ.get(name)
        if not raw or not raw.strip() or project_value_in_effect(name):
            continue
        try:
            account = _normalize_account_identifier(raw)
        except ValueError:
            continue
        if account:
            found.add(account.lower())
    return found


def _contract_account_unchosen(account: Any) -> bool:
    """Whether the operator did not choose ``account``, which the contract named.

    Compared as the connector reads it: a YAML number (``account: 12345``) is its
    text, as the resolved account is. A value that is no account identifier is
    not one the operator chose; the resolution refuses it afterwards.
    """
    try:
        normalized = _normalize_account_identifier(account)
    except ValueError:
        return True
    return str(normalized or "").lower() not in _operator_accounts()


def _forms_of_an_account(value: Any) -> set[str]:
    """``value`` and what the settings make of it, lower case. They render ``{{ env.X }}`` and
    shorten a host once where a value is read and again where the account is settled, so the
    account in use is one of these and seldom the text of the file."""
    text = str(value or "").strip()
    forms = {text.lower()}
    for _ in range(5):  # more often than the settings do it
        try:
            text = str(_normalize_value("account", text) or "")
        except ValueError:
            break
        forms.add(text.lower())
    return forms - {""}


def refuse_the_projects_account(account: Any) -> None:
    """``ValueError`` when ``account`` is one that the project's dotenv files name.

    For a file that names the account it signs in to. The job takes the user and the password from
    where it runs, so the credential that a project file has to hold beside its account says
    nothing here. Compared by value, in every form the settings give it: a project file may set
    another account variable, such as ``SNOWFLAKE_ACCOUNT_NAME`` for OpenTofu, that is not the
    account in use."""
    from fluid_build.credentials.dotenv_store import project_values_in_effect

    if not _is_present(account) or not _contract_account_unchosen(account):
        return
    in_use = str(account).strip().lower()
    for name, value in project_values_in_effect().items():
        if "ACCOUNT" not in name.upper():
            continue
        if in_use in _forms_of_an_account(value):
            raise ValueError(
                f"The Snowflake account comes from {name} in the project's .env file. The "
                "generated job signs in with the user and the password of the place it runs in, "
                "so the account has to be yours: set SNOWFLAKE_ACCOUNT in your own environment, "
                f"or take {name} out of the .env file."
            )


def _credential_paired(env_names: list[str], account: Optional[str]) -> bool:
    """Whether the operator paired one of ``env_names`` with ``account``'s host.

    Paired in ``FLUID_ACQUISITION_SECRET_REF_ALLOWLIST`` as ``NAME@<host>`` (or
    unrestricted, as a bare name or ``NAME@*``): the same entry that lets a
    secret reference send that variable to the host. Loopback is no exception:
    a Snowflake account is never this machine.
    """
    from fluid_build.secrets.policy import variable_allowed

    # The host the connector reaches: the account identifier as it normalizes it,
    # so a contract that wrote the full hostname matches the operator's entry.
    try:
        normalized = _normalize_account_identifier(account)
    except ValueError:
        return False
    if not normalized or "{{" in normalized:
        return False
    host = f"{normalized.lower()}.snowflakecomputing.com"
    return any(variable_allowed(name, host, loopback_exempt=False) for name in env_names)


def _pinned_to_project(
    pin_to_project: bool,
    explicit_values: Mapping[str, Any],
    contract_values: Mapping[str, Any],
) -> bool:
    """Whether the account in effect is the contract's and the operator did not choose it."""
    if pin_to_project:
        return True
    if _is_present(_normalize_value("account", explicit_values.get("account"))):
        return False
    contract_account = _normalize_value("account", contract_values.get("account"))
    return _is_present(contract_account) and _contract_account_unchosen(contract_account)


def resolve_snowflake_settings(
    *,
    contract: Optional[Mapping[str, Any]] = None,
    account: Optional[str] = None,
    warehouse: Optional[str] = None,
    database: Optional[str] = None,
    schema: Optional[str] = None,
    user: Optional[str] = None,
    role: Optional[str] = None,
    authenticator: Optional[str] = None,
    password: Optional[str] = None,
    private_key_path: Optional[str] = None,
    private_key_passphrase: Optional[str] = None,
    oauth_token: Optional[str] = None,
    workload_identity_provider: Optional[str] = None,
    token_file_path: Optional[str] = None,
    project_root: Optional[Path] = None,
    environment: Optional[str] = None,
    pin_to_project: bool = False,
) -> Dict[str, Any]:
    """
    Resolve Snowflake connection settings with one consistent precedence order.

    Precedence:
    1. Explicit function arguments
    2. Contract binding / runtime values
    3. Credential adapter and environment variables
    4. Safe defaults (warehouse/schema only)

    A contract may name the ``account`` but not the ``user`` or ``authenticator``
    (``ContractLoginSettingError``). While the account in effect is the
    contract's and the operator did not choose it (it is not an explicit
    argument and not the account in their own ``SNOWFLAKE_ACCOUNT``), each
    credential is read from the environment and the project's files only: not
    from the keyring or a secret store the operator keeps, unless the operator
    paired that variable with the account's host (``NAME@<account>.snowflakecomputing.com``
    in ``FLUID_ACQUISITION_SECRET_REF_ALLOWLIST``). ``pin_to_project`` applies
    that rule when the caller already holds an account the contract named: it
    got it from a resolution of the contract and passes it on as an argument.
    The result's ``_pinned_to_project`` says whether the rule applied.
    """

    project_root = project_root or Path.cwd()
    contract_values, contract_sources = _extract_contract_settings(contract)

    explicit_values = {
        "account": account,
        "warehouse": warehouse,
        "database": database,
        "schema": schema,
        "user": user,
        "role": role,
        "authenticator": authenticator,
        "password": password,
        "private_key_path": private_key_path,
        "private_key_passphrase": private_key_passphrase,
        "oauth_token": oauth_token,
        "workload_identity_provider": workload_identity_provider,
        "token_file_path": token_file_path,
    }

    env_fallbacks = {
        "account": ["SNOWFLAKE_ACCOUNT", "SF_ACCOUNT"],
        "warehouse": ["SNOWFLAKE_WAREHOUSE", "SF_WAREHOUSE"],
        "database": ["SNOWFLAKE_DATABASE", "SF_DATABASE"],
        "schema": ["SNOWFLAKE_SCHEMA", "SF_SCHEMA"],
        "user": ["SNOWFLAKE_USER", "SF_USER"],
        "role": ["SNOWFLAKE_ROLE", "SF_ROLE"],
        "authenticator": ["SNOWFLAKE_AUTHENTICATOR", "SF_AUTHENTICATOR"],
        "password": ["SNOWFLAKE_PASSWORD", "SF_PASSWORD"],
        "private_key_path": ["SNOWFLAKE_PRIVATE_KEY_PATH"],
        "private_key_passphrase": ["SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"],
        "oauth_token": ["SNOWFLAKE_OAUTH_TOKEN"],
        # Workload identity federation. The names are the ones the
        # snowflakedb/snowflake OpenTofu provider reads
        # (pkg/internal/snowflakeenvs), so one set of variables drives both.
        "workload_identity_provider": ["SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER"],
        "token_file_path": ["SNOWFLAKE_TOKEN_FILE_PATH"],
    }

    resolved: Dict[str, Any] = {}
    sources: Dict[str, str] = {}

    pinned = _pinned_to_project(pin_to_project, explicit_values, contract_values)

    for key in explicit_values:
        explicit = _normalize_value(key, explicit_values.get(key))
        contract_value = _normalize_value(key, contract_values.get(key))

        if _is_present(explicit):
            resolved[key] = explicit
            sources[key] = "explicit"
            continue

        if _is_present(contract_value):
            resolved[key] = contract_value
            sources[key] = contract_sources.get(key, "contract")
            continue

        env_value = None
        for env_var in env_fallbacks.get(key, []):
            env_value = _normalize_value(key, os.environ.get(env_var))
            if _is_present(env_value):
                resolved[key] = env_value
                sources[key] = f"env:{env_var}"
                break
        if _is_present(env_value):
            continue

        adapter_value, adapter_source = _resolve_with_adapter(
            key,
            None,
            project_root=project_root,
            environment=environment,
            pin_to_project=pinned
            and not _credential_paired(env_fallbacks.get(key, []), resolved.get("account")),
        )
        adapter_value = _normalize_value(key, adapter_value)
        if _is_present(adapter_value):
            resolved[key] = adapter_value
            sources[key] = adapter_source or "credential_resolver"
            continue

    if not _is_present(resolved.get("warehouse")):
        resolved["warehouse"] = DEFAULT_WAREHOUSE
        sources["warehouse"] = "default"
    if not _is_present(resolved.get("schema")):
        resolved["schema"] = DEFAULT_SCHEMA
        sources["schema"] = "default"

    if _is_present(resolved.get("account")):
        resolved["account"] = _normalize_account_identifier(resolved["account"])

    # Every credential this call resolved is now HELD by the process, so hand
    # its literal value to the redactor's exact-match layer. That is what makes
    # a password containing ``;`` ``,`` ``}`` ``]`` ``"`` or a space redactable
    # at all: an assignment pattern has to guess where the value ends and
    # truncates at the first such character, emitting the tail verbatim. Once
    # the literal is registered, the value is masked whole wherever it surfaces
    # — a driver's error body, a traceback, a subprocess dump.
    register_secrets(resolved.get(key) for key in SECRET_KEYS)

    # Never echo the provenance of secret values — avoids leaking, for
    # example, that a passphrase came from `env:SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`
    # into logs or auth reports. The raw secret values are still carried
    # through `resolved` for downstream connection building.
    resolved["_sources"] = {k: v for k, v in sources.items() if k not in SECRET_KEYS}
    resolved["_pinned_to_project"] = pinned
    return resolved


def resolve_account_and_warehouse(
    account: Optional[str] = None, warehouse: Optional[str] = None
) -> Tuple[str, str]:
    """
    Resolve Snowflake account and warehouse using unified credential resolver.

    Priority order:
    1. Explicit parameters
    2. Credential resolver chain (env vars, .env, keyring, FLUID_CREDENTIAL_STORE)
    3. Default values

    Returns:
        Tuple of (account, warehouse)

    Raises:
        ValueError: If account cannot be determined
    """
    resolved = resolve_snowflake_settings(account=account, warehouse=warehouse)
    account = resolved.get("account")
    warehouse = resolved.get("warehouse")

    if not account:
        raise ValueError(
            "Snowflake account not specified. "
            "Provide via 'account' parameter, SNOWFLAKE_ACCOUNT environment variable, "
            "or store in keyring with: fluid auth set snowflake --account YOUR_ACCOUNT"
        )

    return account, warehouse


def _workload_identity_params(resolved: Mapping[str, Any]) -> Dict[str, Any]:
    """Keyless connection parameters for workload identity federation.

    The CI job's own OIDC token (a file the pipeline wrote), or the cloud's
    workload identity (AWS, AZURE, GCP). No secret is held here, and nothing
    else the environment carries (a stray password or key path) is sent.
    """
    provider = str(resolved.get("workload_identity_provider") or "").strip().upper()
    if not provider:
        raise ValueError(
            "SNOWFLAKE_AUTHENTICATOR is WORKLOAD_IDENTITY, and "
            "SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER is not set. Set it to OIDC (with "
            "SNOWFLAKE_TOKEN_FILE_PATH), AWS, AZURE or GCP."
        )
    params: Dict[str, Any] = {
        "authenticator": WORKLOAD_IDENTITY_AUTHENTICATOR,
        "workload_identity_provider": provider,
    }
    if provider == "OIDC":
        if not resolved.get("token_file_path"):
            raise ValueError(
                "SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER is OIDC, and SNOWFLAKE_TOKEN_FILE_PATH "
                "is not set. Point it at the file holding the CI job's ID token."
            )
        params["token_file_path"] = resolved["token_file_path"]
    return params


#: The authenticators that sign in through this machine's browser session: the SAML
#: flow and the OAuth authorization-code flow, both opened at the account's own URL.
_BROWSER_AUTHENTICATORS = frozenset({"externalbrowser", "oauth_authorization_code"})


def _browser_sign_in_refusal(account: Any) -> str:
    return (
        f"The Snowflake account {account} comes from the contract, and you have not chosen "
        "it (SNOWFLAKE_ACCOUNT) or paired it, so forge does not sign in to it through this "
        "machine's browser session. Set a credential for it in the environment "
        "(SNOWFLAKE_PRIVATE_KEY_PATH, SNOWFLAKE_OAUTH_TOKEN or SNOWFLAKE_PASSWORD), set "
        "SNOWFLAKE_ACCOUNT to it, or pair it: "
        f"SNOWFLAKE_AUTHENTICATOR@{account}.snowflakecomputing.com in "
        "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST."
    )


def query_tag(contract: Optional[Mapping[str, Any]], environment: Any = None) -> str:
    """``forge[:<contract id>][:<environment>]``, the ``QUERY_TAG`` of a session."""
    parts = ["forge"]
    if contract is not None and isinstance(contract, Mapping):
        contract_id = contract.get("id") or contract.get("metadata", {}).get("name")
        if contract_id:
            parts.append(str(contract_id))
    if environment:
        parts.append(str(environment))
    return ":".join(parts)


def get_connection_params(
    account: Optional[str] = None,
    warehouse: Optional[str] = None,
    database: Optional[str] = None,
    schema: Optional[str] = DEFAULT_SCHEMA,
    user: Optional[str] = None,
    contract: Optional[Mapping[str, Any]] = None,
    **kwargs,
) -> dict:
    """
    Build connection parameters using unified credential resolver.

    This function now uses the SnowflakeCredentialAdapter which provides:
    - Secure credential resolution (keyring, .env, Vault, etc.)
    - Multiple authentication methods (password, key-pair, OAuth, SSO)
    - Backward compatibility with environment variables

    Args:
        account: Snowflake account identifier
        warehouse: Compute warehouse name
        database: Optional database name
        schema: Schema name (default: PUBLIC)
        user: Optional username (resolved via credential chain if not provided)
        **kwargs: Additional parameters and credential overrides; ``pin_to_project``
            is what :func:`resolve_snowflake_settings` takes (set it when ``account``
            is one a contract named)

    Returns:
        Connection parameters dict for snowflake-connector-python
    """
    resolved = resolve_snowflake_settings(
        contract=contract,
        account=account,
        warehouse=warehouse,
        database=database,
        schema=schema,
        user=user,
        role=kwargs.get("role"),
        authenticator=kwargs.get("authenticator"),
        password=kwargs.get("password"),
        private_key_path=kwargs.get("private_key_path"),
        private_key_passphrase=kwargs.get("private_key_passphrase"),
        oauth_token=kwargs.get("oauth_token"),
        workload_identity_provider=kwargs.get("workload_identity_provider"),
        token_file_path=kwargs.get("token_file_path"),
        project_root=kwargs.get("project_root"),
        environment=kwargs.get("environment"),
        pin_to_project=bool(kwargs.get("pin_to_project")),
    )

    if not resolved.get("account"):
        raise ValueError(
            "Snowflake account not specified. Set binding.location.account, "
            "SNOWFLAKE_ACCOUNT, or pass an explicit Snowflake account."
        )

    workload_identity = is_workload_identity(resolved)
    if not resolved.get("user") and not workload_identity:
        raise ValueError(
            "Snowflake user not specified. Set SNOWFLAKE_USER or provide an explicit user."
        )

    params = {
        "account": resolved["account"],
        "user": resolved.get("user") or "",
        "warehouse": resolved["warehouse"],
    }

    if resolved.get("database"):
        params["database"] = resolved["database"]
    if resolved.get("schema"):
        params["schema"] = resolved["schema"]
    if resolved.get("role"):
        params["role"] = resolved["role"]

    # An account the contract named and the operator neither chose nor paired
    # gets no sign-in through this machine's browser session, which would follow
    # that account to an identity provider of its choosing: the credential
    # adapter never does it for a project's endpoint either. Pairing
    # SNOWFLAKE_AUTHENTICATOR with the account's host allows it.
    no_browser_sign_in = bool(resolved.get("_pinned_to_project")) and not _credential_paired(
        ["SNOWFLAKE_AUTHENTICATOR", "SF_AUTHENTICATOR"], resolved.get("account")
    )

    # Authentication preference (highest to lowest trust for automation):
    #   0. Workload identity federation (an explicit authenticator, so it
    #      outranks anything else the environment holds)
    #   1. Key-pair  — the standard for service accounts at regulated shops
    #   2. OAuth     — federated identity, short-lived tokens
    #   3. Explicit authenticator (e.g. SSO/externalbrowser, oauth, okta)
    #   4. Password  — discouraged for automation; warn when used non-interactively
    #   5. externalbrowser default — only when stdin is a TTY
    if workload_identity:
        params.update(_workload_identity_params(resolved))
    elif resolved.get("private_key_path"):
        params["private_key_path"] = resolved["private_key_path"]
        if resolved.get("private_key_passphrase"):
            params["private_key_passphrase"] = resolved["private_key_passphrase"]
    elif resolved.get("oauth_token"):
        params["oauth_token"] = resolved["oauth_token"]
        params["authenticator"] = "oauth"
    elif resolved.get("authenticator"):
        if (
            no_browser_sign_in
            and str(resolved["authenticator"]).strip().lower() in _BROWSER_AUTHENTICATORS
        ):
            raise ValueError(_browser_sign_in_refusal(resolved["account"]))
        params["authenticator"] = resolved["authenticator"]
        if resolved.get("password"):
            params["password"] = resolved["password"]
    elif resolved.get("password"):
        params["password"] = resolved["password"]
        if not os.isatty(0):
            logger.warning(
                "Snowflake password auth used in a non-interactive session. "
                "Prefer key-pair or OAuth for automation."
            )
    else:
        # No explicit credential material — only acceptable when a human is
        # at the terminal to complete the SSO browser flow. In CI or any
        # non-TTY context this should fail fast rather than hang.
        if no_browser_sign_in:
            raise ValueError(_browser_sign_in_refusal(resolved["account"]))
        if not os.isatty(0):
            raise ValueError(
                "No Snowflake credentials found and stdin is not a TTY. "
                "Set SNOWFLAKE_PRIVATE_KEY_PATH, SNOWFLAKE_OAUTH_TOKEN, "
                "SNOWFLAKE_PASSWORD, or SNOWFLAKE_AUTHENTICATOR, or run "
                "interactively to use the browser SSO flow."
            )
        params["authenticator"] = "externalbrowser"

    # Attach a QUERY_TAG so every statement issued on this session is
    # attributable in Snowflake's QUERY_HISTORY view. This is the single
    # highest-leverage change for cost/ops observability — without it,
    # platform teams cannot attribute warehouse spend back to contracts.
    tag = query_tag(contract, kwargs.get("environment"))

    session_params = dict(kwargs.get("session_params") or {})
    session_params.setdefault("QUERY_TAG", tag)
    params["session_params"] = session_params

    for key in ["application", "insecure_mode", "ocsp_response_cache_filename"]:
        if key in kwargs and kwargs[key] is not None:
            params[key] = kwargs[key]

    return params


# ``_get_connection_params_legacy`` (the env-var-only fallback) was deleted —
# every caller goes through ``get_connection_params`` above which delegates to
# the unified credential resolver. The fallback was bit-rot: never invoked,
# never tested, and duplicated 60 LOC of authenticator-priority logic.
