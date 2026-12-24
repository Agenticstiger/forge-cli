# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The AWS credentials a DuckDB S3 read signs with, resolved in forge.

A connection that runs contract SQL loads ``httpfs`` and never DuckDB's ``aws`` extension, which
adds a table function that fills the key settings from the AWS chain. So forge reads the chain
itself, in Python, once when the connection is opened, and writes the result into a ``TYPE s3``
secret before the configuration is locked (``build_runners/duckdb/runner.py::create_s3_secret``).

Sources, first match wins:

1. ``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY`` (and ``AWS_SESSION_TOKEN``);
2. botocore's own chain, when botocore is installed: a shared-credentials or config profile
   (``AWS_PROFILE``; with only ``AWS_DEFAULT_PROFILE`` set it names the profile too, which DuckDB's own chain ignored), SSO,
   ``credential_process``, web identity, container and instance credentials.

botocore runs in forge's own process, so what it logs is held back while it resolves (its debug
lines carry the body of an STS or SSO answer), and the resolved secret and token are registered
with the log redactor. A pair of keys with one half missing is skipped, as the AWS SDKs skip it,
and the rest of the chain is read. The values are fixed at resolution: a build that runs past the
lifetime of a session token reads with an expired one, as it would with a token set by hand.
``botocore`` is imported inside the function, so the cold path of the CLI never loads it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Iterator, Optional, Tuple

_log = logging.getLogger(__name__)

#: Variables that name a credential source botocore reads and the environment pair does not.
_BOTOCORE_ONLY_SOURCES = (
    "AWS_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)


#: The two variables of the environment pair.
_ENVIRONMENT_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


@dataclass(frozen=True)
class S3Credentials:
    """What was resolved. The secret and the token stay out of ``repr``."""

    key_id: Optional[str] = None
    secret: Optional[str] = field(default=None, repr=False)
    session_token: Optional[str] = field(default=None, repr=False)
    region: Optional[str] = None

    @property
    def signed(self) -> bool:
        return bool(self.key_id and self.secret)


def _environment_pair() -> Tuple[Optional[str], Optional[str], Optional[str]]:
    key = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    if not (key and secret):
        return None, None, None
    token = (
        os.environ.get("AWS_SESSION_TOKEN", "").strip()
        or os.environ.get("AWS_SECURITY_TOKEN", "").strip()
        or None
    )
    return key, secret, token


def _environment_region() -> Optional[str]:
    for var in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    return None


def _profile_files_exist() -> bool:
    """Whether the shared credentials or config file botocore would read is there."""
    from pathlib import Path

    for var, default in (
        ("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials"),
        ("AWS_CONFIG_FILE", "~/.aws/config"),
    ):
        try:
            if Path(os.environ.get(var) or default).expanduser().is_file():
                return True
        except OSError:
            continue
    return False


def _warn_botocore_missing() -> None:
    if _profile_files_exist() or any(os.environ.get(var) for var in _BOTOCORE_ONLY_SOURCES):
        _log.warning(
            "s3_credentials_source_not_read: AWS credentials may come from a profile or a "
            "role here, and reading them needs botocore: install data-product-forge[local] "
            "(or [aws])"
        )
    else:
        # An instance role names no variable and no file: all there is to go on is that no key
        # was found, and a host with no credentials at all reads public buckets this way.
        _log.info(
            "s3_credentials_not_found: no AWS keys in the environment, and botocore is not "
            "installed, so profiles, SSO and instance roles are not read "
            "(data-product-forge[local])"
        )


_quiet_lock = threading.Lock()
_quiet_depth = 0
_quiet_saved: Dict[str, int] = {}
#: The libraries whose debug lines carry an AWS answer or a request's path.
_QUIET_LOGGERS = ("botocore", "urllib3")


@contextlib.contextmanager
def _botocore_quiet() -> Iterator[None]:
    """Hold botocore's and urllib3's own log lines back: their debug output carries STS and
    SSO answers, and the paths of requests.

    Threads may resolve at once: the levels are saved by the first to enter and restored by the
    last to leave.
    """
    global _quiet_depth
    loggers = [logging.getLogger(name) for name in _QUIET_LOGGERS]
    with _quiet_lock:
        if _quiet_depth == 0:
            for logger in loggers:
                _quiet_saved[logger.name] = logger.level
                logger.setLevel(logging.WARNING)
        _quiet_depth += 1
    try:
        yield
    finally:
        with _quiet_lock:
            _quiet_depth -= 1
            if _quiet_depth == 0:
                for logger in loggers:
                    logger.setLevel(_quiet_saved[logger.name])


def _from_botocore() -> Tuple[Optional[Tuple[str, str, Optional[str]]], Optional[str]]:
    """botocore's chain: ``((key, secret, token) or None, region or None)``."""
    try:
        from botocore.session import Session
    except ImportError:
        _warn_botocore_missing()
        return None, None
    region: Optional[str] = None
    with _botocore_quiet():
        try:
            # AWS_PROFILE names the profile, as DuckDB's chain and the OpenTofu provider read it;
            # botocore alone would let a stale AWS_DEFAULT_PROFILE win.
            profile = os.environ.get("AWS_PROFILE", "").strip() or None
            session = Session(profile=profile)
            region = session.get_config_variable("region") or None
        except Exception as exc:  # noqa: BLE001 - botocore raises its own hierarchy
            _log.warning("s3_credentials_not_resolved: botocore failed (%s)", type(exc).__name__)
            return None, None
        try:
            if any(os.environ.get(v, "").strip() for v in _ENVIRONMENT_KEYS):
                # One half of a pair is not a credential: botocore's environment step would
                # stop the chain on it, so it is left out and the profile is read.
                session.get_component("credential_provider").remove("env")
            credentials = session.get_credentials()
            if credentials is None:
                return None, region
            frozen = credentials.get_frozen_credentials()
        except Exception as exc:  # noqa: BLE001
            # The class only: the message can carry a path or a command line.
            _log.warning("s3_credentials_not_resolved: botocore failed (%s)", type(exc).__name__)
            return None, region
    if not (frozen.access_key and frozen.secret_key):
        return None, region
    return (frozen.access_key, frozen.secret_key, frozen.token or None), region


def _register_with_the_log_redactor(*values: Optional[str]) -> None:
    from fluid_build.observability.secret_redactor import register_secret

    for value in values:
        if value:
            with contextlib.suppress(Exception):
                register_secret(value)


#: How long "no credentials found" is remembered. A build opens several connections, and on a
#: host with no credentials each lookup waits for the instance metadata service to time out.
_NOTHING_FOUND_FOR_S = 30.0
_nothing_found: Dict[Tuple[Tuple[str, str], ...], Tuple[float, Optional[str]]] = {}


#: Where the AWS CLI and botocore keep the tokens an ``aws sso login`` or an assumed role writes.
_WATCHED_DIRECTORIES: Tuple[str, ...] = ("~/.aws/sso/cache", "~/.aws/cli/cache")


def _file_stamp(path: str) -> str:
    """A file's mtime and size; for a directory each entry's (an in-place rewrite leaves its own
    alone). ``""`` for what is not there or cannot be read."""
    target = os.path.expanduser(path)
    try:
        if os.path.isdir(target):
            with os.scandir(target) as entries:
                return ";".join(_entry_stamp(e) for e in sorted(entries, key=lambda e: e.name))
        stat = os.stat(target)
    except OSError:
        return ""
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _entry_stamp(entry: "os.DirEntry[str]") -> str:
    """One that is gone since the listing counts by its name: the others still tell."""
    try:
        stat = entry.stat()
    except OSError:
        return f"{entry.name}:"
    return f"{entry.name}:{stat.st_mtime_ns}:{stat.st_size}"


def _environment_key() -> Tuple[Tuple[str, str], ...]:
    """What a lookup depends on: the AWS variables and the files it reads (`aws sso login` writes one)."""
    files = (
        os.environ.get("AWS_SHARED_CREDENTIALS_FILE") or "~/.aws/credentials",
        os.environ.get("AWS_CONFIG_FILE") or "~/.aws/config",
        *_WATCHED_DIRECTORIES,
        os.environ.get("AWS_WEB_IDENTITY_TOKEN_FILE") or "",
    )
    stamps = tuple((f"file:{path}", _file_stamp(path)) for path in files if path)
    return tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith("AWS_"))) + stamps


def resolve_s3_credentials() -> S3Credentials:
    """The credentials and region the ambient AWS configuration gives, or none of them.

    Never raises: an unreadable profile or a failed ``credential_process`` is logged by class and
    leaves the read to go out unsigned, as a missing credential always did.
    """
    key, secret, token = _environment_pair()
    region = _environment_region()
    if key and secret:
        _register_with_the_log_redactor(secret, token)
        return S3Credentials(key, secret, token, region)
    now = time.monotonic()
    cache_key = _environment_key()
    remembered = _nothing_found.get(cache_key)
    if remembered is not None and now - remembered[0] < _NOTHING_FOUND_FOR_S:
        return S3Credentials(region=region or remembered[1])
    found, botocore_region = _from_botocore()
    if found is None:
        _nothing_found.clear()
        _nothing_found[cache_key] = (now, botocore_region)
        return S3Credentials(region=region or botocore_region)
    _register_with_the_log_redactor(found[1], found[2])
    return S3Credentials(found[0], found[1], found[2], region or botocore_region)
