# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which Databricks credential a run uses: the environment, or one named profile.

The databricks/databricks provider, ``fluid verify`` and the doctor all
authenticate through Databricks unified auth (the Go and Python SDKs). Left to
itself it reads the ``DATABRICKS_*`` variables and, when they configure no host
or no credential, the ``DEFAULT`` profile of ``~/.databrickscfg``
(databricks-sdk-go ``config/config_file.go`` skips the file only once a host or
an auth attribute is set). So a run with ``DATABRICKS_HOST`` forgotten deployed
to whatever workspace that profile names, with its token, and a stray
``DATABRICKS_AUTH_TYPE`` or client secret could change which credential went
where.

:func:`resolve_workspace_auth` pins one answer before anything runs:

* ``DATABRICKS_HOST`` names the workspace, always (never a contract, never the
  file), over HTTPS (plain HTTP only to this machine, for a stand-in).
* With no ``DATABRICKS_CONFIG_PROFILE``, the credential is the environment's:
  ``DATABRICKS_TOKEN`` (``pat``) or ``DATABRICKS_CLIENT_ID`` +
  ``DATABRICKS_CLIENT_SECRET`` (``oauth-m2m``), or the method an explicit
  ``DATABRICKS_AUTH_TYPE`` names. The config file is blanked
  (``DATABRICKS_CONFIG_FILE`` = the null device), so no profile is read.
* With ``DATABRICKS_CONFIG_PROFILE``, that profile is the credential, and its
  ``host`` must be ``DATABRICKS_HOST``: a profile for another workspace would
  send its credential there. A laptop's ``databricks auth login`` profile works
  this way. A credential in the environment as well is refused, not merged.
* ``DATABRICKS_AUTH_TYPE`` is set to the method chosen, and the credential
  variables of other methods are blanked for the child, so the SDK cannot pick
  a second one.

Borrowed: the overlay shape of the Snowflake plugin's ``credential_env`` (an
``env.update`` can only add, so a variable is blanked, not removed) and the
pinning rationale of ``copilot/catalog/credentials.py::pin_to_own_material``.
Messages name variables and hosts, never a credential's value.
"""

from __future__ import annotations

import configparser
import logging
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from ...util.excerpt import printable
from ..base import UnsupportedBindingError

HOST_ENV = "DATABRICKS_HOST"
PROFILE_ENV = "DATABRICKS_CONFIG_PROFILE"
CONFIG_FILE_ENV = "DATABRICKS_CONFIG_FILE"
AUTH_TYPE_ENV = "DATABRICKS_AUTH_TYPE"
TOKEN_ENV = "DATABRICKS_TOKEN"
CLIENT_ID_ENV = "DATABRICKS_CLIENT_ID"
CLIENT_SECRET_ENV = "DATABRICKS_CLIENT_SECRET"  # pragma: allowlist secret

#: The credential variables unified auth reads, and the method each belongs to.
_METHOD_VARS = {
    TOKEN_ENV: "pat",
    CLIENT_ID_ENV: "oauth-m2m",
    CLIENT_SECRET_ENV: "oauth-m2m",  # pragma: allowlist secret
    "DATABRICKS_USERNAME": "basic",
    "DATABRICKS_PASSWORD": "basic",  # pragma: allowlist secret
}
#: The OIDC (workload identity federation) auth types of the Databricks SDKs.
#: Each mints its own token from the CI job's identity and exchanges it for a
#: Databricks one on behalf of the service principal ``DATABRICKS_CLIENT_ID``,
#: so the client id is part of the credential and there is no secret.
#: ``github-oidc`` reads the Actions runtime variables, ``env-oidc`` the token
#: in ``DATABRICKS_OIDC_TOKEN`` (GitLab ``id_tokens``), ``file-oidc`` the file
#: ``DATABRICKS_OIDC_TOKEN_FILEPATH``. databricks-sdk-go ``config/auth_oidc.go``,
#: databricks-sdk-py ``credentials_provider.py``.
OIDC_AUTH_TYPES = frozenset({"github-oidc", "azure-devops-oidc", "env-oidc", "file-oidc"})
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class WorkspaceAuth:
    """The workspace and credential a run uses; ``overlay`` is for the child's env."""

    host: str
    auth_type: str
    profile: Optional[str] = None
    overlay: Dict[str, str] = field(default_factory=dict)


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"databricks-{kind}", message, tuple(remediation))


def normalize_host(host: str) -> str:
    """``scheme://host[:port]``, lower-cased, no path; a bare host is HTTPS."""
    text = host.strip()
    parts = urlsplit(text if "://" in text else f"https://{text}")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def is_acceptable_host(host: str) -> bool:
    """Is a normalised host one the credential may be sent to: https, or http to loopback only."""
    parts = urlsplit(host)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK)


def _host_problem(raw: str) -> Optional[str]:
    """Why ``raw`` cannot be a workspace host: ``"invalid"`` when it is not a URL this
    module can read (an unclosed IPv6 bracket, a port that is not a number), ``"userinfo"``
    when it carries a user name or password, which would travel and be printed with the
    host. ``None`` when it can be normalised."""
    text = raw.strip()
    try:
        parts = urlsplit(text if "://" in text else f"https://{text}")
        parts.port  # noqa: B018  (raises ValueError for a port that is not a number)
    except ValueError:
        return "invalid"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "userinfo"
    if not parts.hostname:
        return "invalid"
    return None


def _host(env: Mapping[str, str]) -> str:
    raw = str(env.get(HOST_ENV) or "").strip()
    problem = _host_problem(raw) if raw else None
    if problem == "userinfo":
        raise _refusal(
            "host-userinfo",
            f"{HOST_ENV} carries a user name or password in the URL: it would be sent and "
            "printed with the host. Its value is not shown.",
            f"Remove the user info from {HOST_ENV}; put the credential in {TOKEN_ENV}, "
            f"{CLIENT_SECRET_ENV} or a profile.",
        )
    if problem == "invalid":
        raise _refusal(
            "host-invalid",
            f"{HOST_ENV} is not a URL forge can read (its value is not shown).",
            f"Set {HOST_ENV} to the workspace URL, for example "
            "https://<workspace>.cloud.databricks.com.",
        )
    if not raw:
        raise _refusal(
            "host-unset",
            f"{HOST_ENV} is not set. The workspace comes from the environment only; without "
            "it the provider would use the DEFAULT profile of ~/.databrickscfg, whatever "
            "workspace that names.",
            f"Set {HOST_ENV} to the workspace URL, for example "
            "https://<workspace>.cloud.databricks.com.",
        )
    host = normalize_host(raw)
    if not is_acceptable_host(host):
        parts = urlsplit(host)
        raise _refusal(
            "host-insecure",
            f"{HOST_ENV} is {parts.scheme}://{parts.hostname}, not an https:// URL: the "
            "credential would cross the network readable by anyone on the path.",
            f"Set {HOST_ENV} to the workspace's https:// URL.",
        )
    return host


#: ``[DEFAULT]`` is a profile like any other, and no profile inherits its keys:
#: so databricks-sdk-py reads the file (``config.py``, from the raw sections) and
#: the Go SDK the provider runs. configparser alone would hide ``DEFAULT`` from
#: ``has_section`` and merge its keys into every other profile.
_NO_DEFAULT_SECTION = "\0"
#: The Databricks CLI's settings section (``default_profile``), never a profile.
_SETTINGS_SECTION = "__settings__"
#: A Databricks config file holds a few profiles; anything larger is not one.
_MAX_CONFIG_BYTES = 1024 * 1024


def _config_file(env: Mapping[str, str]) -> Path:
    try:
        return Path(str(env.get(CONFIG_FILE_ENV) or "~/.databrickscfg")).expanduser()
    except RuntimeError:  # ``~user`` for a user with no home directory
        raise _refusal(
            "config-path",
            f"{CONFIG_FILE_ENV} names a home directory that does not exist.",
            f"Set {CONFIG_FILE_ENV} to an absolute path, or unset it to use ~/.databrickscfg.",
        ) from None


def _profile_keys(path: Path, profile: str) -> Optional[Dict[str, str]]:
    """The keys ``profile`` itself holds in the config file at ``path``, or ``None``
    when there is no such file or the file has no such profile. A file it may not read,
    or a directory, is refused (``databricks-profile-unreadable``): configparser's own
    ``read`` skips those silently, which reported them as a missing profile. Raises what
    parsing it raises."""
    fix = f"Make {path} a file this user may read, or point {CONFIG_FILE_ENV} at one."
    try:
        # Not blocking, and a regular file only: a FIFO, a terminal or /dev/zero named
        # as the config file must not hang the run or fill its memory.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:  # ValueError: a NUL in the path
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise _refusal("profile-unreadable", f"{path} could not be read ({reason}).", fix) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG_BYTES:
            what = "not a regular file" if not stat.S_ISREG(info.st_mode) else "too large"
            raise _refusal("profile-unreadable", f"{path} could not be read ({what}).", fix)
        handle = os.fdopen(fd, "rb")  # owns the descriptor from here
    except BaseException:
        os.close(fd)
        raise
    with handle:
        try:
            raw = handle.read(_MAX_CONFIG_BYTES + 1)
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            raise _refusal(
                "profile-unreadable", f"{path} could not be read ({reason}).", fix
            ) from None
    text = raw.decode("utf-8")
    parser = configparser.RawConfigParser(default_section=_NO_DEFAULT_SECTION)
    parser.read_string(text, source=str(path))
    if profile == _SETTINGS_SECTION:
        return None
    if not parser.has_section(profile):
        return None
    return dict(parser.items(profile))


def _profile_auth(env: Mapping[str, str], host: str, profile: str) -> WorkspaceAuth:
    in_env = sorted(name for name in _METHOD_VARS if env.get(name))
    if in_env:
        raise _refusal(
            "auth-ambiguous",
            f"{PROFILE_ENV} names profile {profile!r}, and {', '.join(in_env)} is set too: two "
            "credentials for one workspace, and the SDK would merge them.",
            f"Unset {', '.join(in_env)} to use the profile, or unset {PROFILE_ENV} to use the "
            "environment's credential.",
        )
    path = _config_file(env)
    try:
        section = _profile_keys(path, profile)
    except (configparser.Error, UnicodeDecodeError) as exc:
        raise _refusal(
            "profile-unreadable",
            f"{path} could not be read as a Databricks config file ({type(exc).__name__}).",
            "Fix the file (databricks auth profiles lists what it holds).",
        ) from None
    if section is None:
        raise _refusal(
            "profile-missing",
            f"{PROFILE_ENV} names profile {profile!r}, which {path} does not have.",
            f"Create it (databricks auth login --host {host} --profile {profile}), or unset "
            f"{PROFILE_ENV}.",
        )
    _check_profile_host(str(section.get("host") or "").strip(), profile, host, path)
    auth_type = _profile_auth_type(env, section, profile)
    return WorkspaceAuth(host, auth_type, profile, {AUTH_TYPE_ENV: auth_type})


def _check_profile_host(named: str, profile: str, host: str, path: Path) -> None:
    """Refuse a profile whose ``host`` is unreadable, carries userinfo or is another workspace."""
    if named and _host_problem(named):
        raise _refusal(
            "profile-host",
            f"profile {profile!r} names a host that "
            + (
                "carries a user name or password"
                if _host_problem(named) == "userinfo"
                else "is not a URL forge can read"
            )
            + " (its value is not shown).",
            f"Correct the profile's host in {path}, or point {PROFILE_ENV} at the profile for "
            f"{host}.",
        )
    if not named or normalize_host(named) != host:
        raise _refusal(
            "profile-host",
            f"profile {profile!r} is for {normalize_host(named) if named else 'no host'}, not "
            f"{HOST_ENV} {host}: its credential would be sent to a workspace it was not made for.",
            f"Point {PROFILE_ENV} at the profile for {host}, or set {HOST_ENV} to the profile's "
            "host.",
        )


def _profile_auth_type(env: Mapping[str, str], section: Mapping[str, str], profile: str) -> str:
    """The auth type a profile signs in with: the environment's, the profile's, or its shape's."""
    # Lower-cased, as the project-file gate reads it (credentials/protected_env.py);
    # the SDKs match auth types case-sensitively.
    auth_type = str(env.get(AUTH_TYPE_ENV) or section.get("auth_type") or "").strip().lower()
    if not auth_type:
        if section.get("token"):
            auth_type = "pat"
        elif section.get("client_id") and section.get("client_secret"):
            auth_type = "oauth-m2m"
        else:
            raise _refusal(
                "profile-auth",
                f"profile {profile!r} names no auth_type, and holds no token or client "
                "secret to tell it from.",
                "Add auth_type to the profile (pat, oauth-m2m, databricks-cli, azure-cli, ...).",
            )
    return auth_type


def _missing_for(explicit: str, env: Mapping[str, str]) -> Optional[str]:
    """What an explicit ``DATABRICKS_AUTH_TYPE`` needs from ``env`` and lacks, or ``None``."""
    if explicit == "pat":
        return None if env.get(TOKEN_ENV) else TOKEN_ENV
    if explicit == "oauth-m2m":
        if env.get(CLIENT_ID_ENV) and env.get(CLIENT_SECRET_ENV):
            return None
        return f"{CLIENT_ID_ENV} and {CLIENT_SECRET_ENV}"
    if explicit in OIDC_AUTH_TYPES:
        return None if env.get(CLIENT_ID_ENV) else CLIENT_ID_ENV
    return None


def _env_auth(env: Mapping[str, str], host: str) -> WorkspaceAuth:
    token = bool(env.get(TOKEN_ENV))
    client = bool(env.get(CLIENT_ID_ENV)) and bool(env.get(CLIENT_SECRET_ENV))
    explicit = str(env.get(AUTH_TYPE_ENV) or "").strip().lower()
    if explicit:
        needs = _missing_for(explicit, env)
        if needs:
            raise _refusal(
                "credentials-missing",
                f"{AUTH_TYPE_ENV} is {explicit}, and {needs} is not set.",
                f"Set {needs}, or change {AUTH_TYPE_ENV}.",
            )
        auth_type = explicit
    elif token and (env.get(CLIENT_ID_ENV) or env.get(CLIENT_SECRET_ENV)):
        raise _refusal(
            "auth-ambiguous",
            f"both {TOKEN_ENV} and an OAuth client ({CLIENT_ID_ENV} / {CLIENT_SECRET_ENV}) are "
            "set: two credentials for one workspace.",
            f"Unset one of them, or set {AUTH_TYPE_ENV} to pat or oauth-m2m to choose.",
        )
    elif token:
        auth_type = "pat"
    elif client:
        auth_type = "oauth-m2m"
    else:
        raise _refusal(
            "credentials-missing",
            "the environment holds no Databricks credential, and the config file is not read "
            f"unless {PROFILE_ENV} names a profile.",
            f"Set {HOST_ENV} and {TOKEN_ENV} (a personal access token), or {HOST_ENV} with "
            f"{CLIENT_ID_ENV} and {CLIENT_SECRET_ENV} (a service principal's OAuth secret), or "
            f"{PROFILE_ENV} to a profile for {host}, then re-run.",
        )
    overlay = {CONFIG_FILE_ENV: os.devnull, AUTH_TYPE_ENV: auth_type}
    for name, method in _METHOD_VARS.items():
        if name == CLIENT_ID_ENV and auth_type in OIDC_AUTH_TYPES:
            continue  # the service principal the token is exchanged for
        if env.get(name) and method != auth_type:
            overlay[name] = ""  # an empty value reads as unset to the SDK
    return WorkspaceAuth(host, auth_type, None, overlay)


def resolve_workspace_auth(env: Mapping[str, str]) -> WorkspaceAuth:
    """The workspace and credential for a run in ``env``; :class:`UnsupportedBindingError`
    (``databricks-<kind>``, with a fix-it) when they are missing, ambiguous or unsafe."""
    host = _host(env)
    profile = str(env.get(PROFILE_ENV) or "").strip()
    if profile:
        return _profile_auth(env, host, profile)
    return _env_auth(env, host)


#: The secret-bearing variables and profile keys, for scrubbing by value: the
#: attributes databricks-sdk marks ``sensitive`` (``databricks/sdk/config.py``) and
#: the variables it reads them from. A test compares them with the SDK's own list.
SECRET_ENV_VARS = (
    TOKEN_ENV,
    CLIENT_SECRET_ENV,
    "DATABRICKS_PASSWORD",
    "ARM_CLIENT_SECRET",
    "GOOGLE_CREDENTIALS",
    "DATABRICKS_METADATA_SERVICE_URL",
)
PROFILE_SECRET_KEYS = (
    "token",
    "client_secret",
    "password",
    "azure_client_secret",
    "google_credentials",
    "metadata_service_url",
)


def credential_values(env: Mapping[str, str]) -> List[str]:
    """Every credential value a run may use, the environment's and the named
    profile's, so a message can be scrubbed of them by value."""
    values = [str(env[name]) for name in SECRET_ENV_VARS if env.get(name)]
    profile = str(env.get(PROFILE_ENV) or "").strip()
    if not profile:
        return values
    try:
        section = _profile_keys(_config_file(env), profile)
    except (configparser.Error, UnicodeDecodeError, UnsupportedBindingError):
        return values
    if section:
        values += [str(section[key]) for key in PROFILE_SECRET_KEYS if section.get(key)]
    return values


def tofu_env_overlay(env: Mapping[str, str]) -> Dict[str, str]:
    """What the ``tofu`` child's environment gets on top of ``env`` (``credential_env``)."""
    return dict(resolve_workspace_auth(env).overlay)


def sdk_config(env: Mapping[str, str]) -> Dict[str, Any]:
    """Keyword arguments for ``databricks.sdk.WorkspaceClient`` that authenticate
    exactly as :func:`resolve_workspace_auth` decided, as the provider does: an
    explicit ``auth_type`` (the SDK then uses that method alone), and no config
    file unless a profile was named."""
    auth = resolve_workspace_auth(env)
    kwargs: Dict[str, Any] = {"host": auth.host, "auth_type": auth.auth_type}
    if auth.profile:
        kwargs["profile"] = auth.profile
        if env.get(CONFIG_FILE_ENV):
            kwargs["config_file"] = str(env[CONFIG_FILE_ENV])
        return kwargs
    kwargs["config_file"] = os.devnull
    if auth.auth_type == "pat":
        kwargs["token"] = str(env[TOKEN_ENV])
    elif auth.auth_type == "oauth-m2m":
        kwargs["client_id"] = str(env[CLIENT_ID_ENV])
        kwargs["client_secret"] = str(env[CLIENT_SECRET_ENV])
    elif auth.auth_type in OIDC_AUTH_TYPES:
        kwargs["client_id"] = str(env[CLIENT_ID_ENV])
    return kwargs


#: databricks-sdk's loggers: most of its modules log as ``databricks.sdk``, and a few
#: (retries, OAuth, OIDC, files) as a child of it.
_SDK_LOGGER = "databricks.sdk"

#: The warning databricks-sdk 0.171.0 logs when ``Config()``'s host metadata probe fails
#: (``config.py::_resolve_host_metadata``), with the probe's error, and so the server's
#: own message, after the colon. :class:`_PrintableSdkLog` keeps the first part only.
_HOST_METADATA_FAILURE = "Failed to automatically resolve config from host metadata:"
_HOST_METADATA_NOTICE = (
    "Failed to automatically resolve config from host metadata; "
    "using the explicit configuration."
)


class _PrintableSdkLog(logging.Filter):
    """Rewrites a databricks-sdk log record whose message holds a character that is not
    printable through ``util.excerpt.printable``, the rule ``fluid diff`` prints server text by. The
    SDK's own warnings repeat what a server sent (``Failed to automatically resolve config
    from host metadata: ...``), and an escape sequence in it would reach the terminal.

    Such a record is redacted first, while it still has its arguments and its tabs: by the
    filter the CLI puts on its handlers (each argument), then over the whole message, since
    a ``?`` in place of a separator would hide a secret from a pattern that expects
    whitespace there. A record that is already printable is left to the handlers.

    The host metadata warning loses its reason whatever it holds: the server's message can
    name the identity a ``--live`` check promises never to show, and the reason adds
    nothing the caller can act on, since the SDK then uses the explicit configuration."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            if message.startswith(_HOST_METADATA_FAILURE):
                # A traceback, if a later SDK attaches one, would carry the same reason.
                record.msg, record.args = _HOST_METADATA_NOTICE, None
                record.exc_info = record.exc_text = record.stack_info = None
                return True
            if message.isprintable():
                return True
            from ...observability.secret_redactor import (
                SecretRedactingFilter,
                redact_secret_text,
            )

            SecretRedactingFilter().filter(record)
            message = redact_secret_text(record.getMessage())
        except Exception:  # noqa: BLE001 - a malformed record is the handler's to report
            return True
        record.msg, record.args = printable(message), None
        return True


def _printable_sdk_log() -> None:
    """Puts one :class:`_PrintableSdkLog` on each databricks-sdk logger. A filter on a
    logger sees only the records that logger makes, not its children's, so every
    ``databricks.sdk.*`` logger that exists once the SDK is imported gets its own."""
    loggers = [
        logger
        for name, logger in list(logging.Logger.manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
        and (name == _SDK_LOGGER or name.startswith(_SDK_LOGGER + "."))
    ]
    for logger in [logging.getLogger(_SDK_LOGGER), *loggers]:
        if not any(isinstance(f, _PrintableSdkLog) for f in logger.filters):
            logger.addFilter(_PrintableSdkLog())


def workspace_client(
    env: Mapping[str, str], *, timeout_s: float, retry_timeout_s: Optional[float] = None
) -> Any:
    """A databricks-sdk ``WorkspaceClient`` that authenticates as :func:`sdk_config`
    decides: how ``fluid verify``, ``fluid doctor``, ``fluid diff`` and the apply-time
    helpers build one (the copilot's catalog reader uses its own connection). Each HTTP
    attempt gets ``timeout_s`` as its connect and read timeout, and no retry starts once
    ``retry_timeout_s`` (default ``timeout_s``) has passed, so a runner with no route out
    fails instead of waiting. The SDK's own defaults are 60 s and 300 s, and its host
    metadata probe in ``Config()`` uses the same two values.

    That is not a cap on the whole call. databricks-sdk 0.171.0 checks the retry
    deadline only between attempts and sleeps for a server's whole ``Retry-After``
    (``retries.py``), and it sends its OAuth token and token exchange requests with no
    timeout (``oauth/__init__.py``). So a server can still hold a call open past
    ``timeout_s``.

    ``sdk_config`` runs first, so a credential problem is refused as that before the
    SDK, the ``[databricks]`` extra, is imported. The SDK's log records then have their
    non-printable characters replaced (:class:`_PrintableSdkLog`)."""
    config = sdk_config(env)
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config

    _printable_sdk_log()
    retry = timeout_s if retry_timeout_s is None else retry_timeout_s
    return WorkspaceClient(
        config=Config(**config, http_timeout_seconds=timeout_s, retry_timeout_seconds=retry)
    )


#: The Databricks SDK renews a token that is half through its life in a thread of its own, unless
#: this setting says otherwise.
_RENEW_IN_CALL = "disable_async_token_refresh"


def can_renew_in_call() -> bool:
    """Whether this SDK can be kept from connecting in a thread of its own."""
    from databricks.sdk.core import Config
    from databricks.sdk.oauth import Refreshable

    return hasattr(Config, _RENEW_IN_CALL) or not hasattr(Refreshable, "_get_executor")


def client_for_kwargs(
    kwargs: Mapping[str, Any], *, pinned: bool = True, renew_in_call: bool = False
) -> Any:
    """A databricks-sdk ``WorkspaceClient`` for arguments a caller already holds (a
    catalog adapter's credential). With ``pinned`` the arguments must name an
    ``auth_type``, a ``config_file`` (``os.devnull``) and an empty ``profile`` (a set
    value, so the SDK does not fill it from the environment), or the SDK would fill
    them from this host's ``DATABRICKS_AUTH_TYPE`` and ``~/.databrickscfg`` profile,
    whose ``databricks_cli_path`` it then runs. A credential the operator saved, or
    allowed with ``--allow-metadata-service``, is built with ``pinned=False`` and
    keeps the host's configuration, as the operator chose.

    ``renew_in_call`` keeps every connection in the thread that makes the call, for a login
    whose connections are judged there (``copilot/catalog/_caller_named.py``). A release without
    the setting is asked with :func:`can_renew_in_call` first."""
    if pinned:
        missing = [key for key in ("auth_type", "config_file") if not kwargs.get(key)]
        if kwargs.get("profile") is None:
            missing.append("profile")
        if missing:
            raise ValueError(f"a Databricks client must pin {' and '.join(missing)}")
    from databricks.sdk import WorkspaceClient

    if renew_in_call:
        from databricks.sdk.core import Config

        if hasattr(Config, _RENEW_IN_CALL):
            return WorkspaceClient(config=Config(**{**kwargs, _RENEW_IN_CALL: True}))
    return WorkspaceClient(**kwargs)


__all__ = [
    "can_renew_in_call",
    "client_for_kwargs",
    "PROFILE_SECRET_KEYS",
    "SECRET_ENV_VARS",
    "WorkspaceAuth",
    "credential_values",
    "normalize_host",
    "resolve_workspace_auth",
    "sdk_config",
    "tofu_env_overlay",
    "workspace_client",
]
