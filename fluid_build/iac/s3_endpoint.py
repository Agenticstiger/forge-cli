# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The S3-compatible endpoint a state backend lives at, and what ``tofu init`` needs for it.

OpenTofu's S3 backend talks to AWS unless told otherwise. An S3-compatible store (MinIO, Ceph,
SeaweedFS) has no STS and usually no wildcard DNS, so the backend must be told to skip its
credential, region and account checks and to address buckets by path. Its endpoint can come from
the environment (``AWS_ENDPOINT_URL_S3``, then ``AWS_ENDPOINT_URL``), but those four switches have
no environment variable: only the backend block or an init flag sets them (OpenTofu 1.13
``internal/backend/remote-state/s3/backend.go``; terragrunt's S3 ``remote_state`` exposes the
same set). forge-cli passes them as ``-backend-config`` flags at init, as it does ``use_lockfile``
(``runner._s3_backend_args``), so the emitted module and the block ``iac/backend.py`` returns do
not change.

The gate is the operator's environment, narrower than the AWS provider's (any
``AWS_ENDPOINT_URL_<SERVICE>``): a lone ``AWS_ENDPOINT_URL_GLUE`` says nothing about where state
lives, and these switches would turn off credential checks for state on real AWS. A project
``.env`` cannot set the variables (``credentials/protected_env.py``).

The endpoint is not part of the backend config tofu records, so a later run with another endpoint
and the same bucket and key would read an empty state there and plan every resource as new. A
fingerprint of the endpoint a workdir's state was initialised at (:data:`FINGERPRINT_FILE`)
turns that into a refusal. A workdir older than the file has none, and adopts what is set.

The reader is adapted from ``build_runners/duckdb/runner.py::_s3_endpoint_override``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Set
from urllib.parse import urlsplit

from .._net import is_loopback_host

logger = logging.getLogger(__name__)

#: The AWS SDKs' endpoint variables, the service-specific one first (AWS SDKs and Tools
#: reference guide, "Service-specific endpoints"); OpenTofu's S3 backend reads both.
ENDPOINT_ENV_VARS = ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL")
#: ``true`` turns every configured endpoint off, as it does in the SDKs.
IGNORE_ENV = "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"
#: Where tofu looks for a region when the backend block names none.
REGION_ENV_VARS = ("AWS_REGION", "AWS_DEFAULT_REGION")
#: What an S3-compatible store is given when nothing names a region: MinIO's default.
DEFAULT_REGION = "us-east-1"
#: The workdir's record of the endpoint its state was initialised at.
FINGERPRINT_FILE = "s3-endpoint.json"
#: The backend switches an S3-compatible store needs, none of which has an environment variable.
SWITCHES = (
    ("use_path_style", True),
    ("skip_credentials_validation", True),
    ("skip_region_validation", True),
    ("skip_requesting_account_id", True),
)

#: A real AWS host: a custom endpoint is not in play, so the backend keeps its checks. The
#: partitions' domains: commercial, China, the European Sovereign Cloud, and the dual-stack ``api.aws``.
_AWS_DOMAINS = ("amazonaws.com", "amazonaws.com.cn", "amazonaws.eu", "api.aws")
#: Characters that would end or interpolate an HCL string in a ``-backend-config`` value, and
#: anything a URL never holds.
_UNSAFE = re.compile(r'[\x00-\x20\x7f"\\${}]')

#: What is read of the endpoint record.
_MAX_RECORD_BYTES = 4096

_warned: Set[str] = set()


class S3EndpointError(ValueError):
    """The endpoint in the environment cannot be used for state, or no longer matches it.

    The message says what to do and never carries the URL of a refused value (it may hold a
    password), so a caller that prints exception classes only may print it
    (``safe_message``: ``cli/_preflight.py::_failure``)."""

    @property
    def safe_message(self) -> str:
        return str(self)


def s3_endpoint(env: Mapping[str, str]) -> Optional[str]:
    """The custom S3 endpoint ``env`` names for the state backend, normalised, or ``None``.

    ``None`` when no variable names one, ``AWS_IGNORE_CONFIGURED_ENDPOINT_URLS`` is ``true``, or
    the endpoint is AWS's own. Raises :class:`S3EndpointError` for a value that is not an
    http(s) URL naming a host, carries credentials, a query or a fragment, or holds a character
    an init flag cannot carry; and warns once for ``http`` to a host that is not loopback."""
    if str(env.get(IGNORE_ENV) or "").strip().lower() == "true":
        return None
    variable, raw = next(
        (
            (name, str(env[name]).strip())
            for name in ENDPOINT_ENV_VARS
            if str(env.get(name) or "").strip()
        ),
        ("", ""),
    )
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port, parts = None, None, None
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
        or _UNSAFE.search(raw)
    ):
        raise S3EndpointError(
            f"{variable} is not an http(s) URL that names a host and holds no credentials, "
            "query or fragment (the value is not shown: it may hold a secret). Set it to the "
            "store's address (scheme, host and port), or unset it to use AWS S3."
        )
    host = host.lower().rstrip(".")  # a fully qualified name may end in a dot
    if any(host == domain or host.endswith(f".{domain}") for domain in _AWS_DOMAINS):
        return None
    shown = f"[{host}]" if ":" in host else host
    # The default port is the same endpoint however it is written.
    default = 443 if parts.scheme == "https" else 80
    url = f"{parts.scheme}://{shown}{f':{port}' if port not in (None, default) else ''}"
    url += parts.path.rstrip("/")
    if parts.scheme == "http" and not is_loopback_host(host) and url not in _warned:
        _warned.add(url)
        logger.warning(
            json.dumps(
                {
                    "event": "s3_state_endpoint_cleartext",
                    "endpoint": url,
                    "message": f"{variable} is an http URL to a host that is not loopback: the "
                    "state and the credentials travel unencrypted. Use https.",
                }
            )
        )
    return url


def init_settings(
    endpoint: Optional[str], module_region: Optional[str], env: Mapping[str, str]
) -> Dict[str, object]:
    """The ``-backend-config`` settings a custom ``endpoint`` needs, in the order they are
    passed; ``{}`` without one. A region only when neither the backend block nor ``env`` names
    one (tofu refuses to start without), for a store that does not care which it is told."""
    if endpoint is None:
        return {}
    settings: Dict[str, object] = dict(SWITCHES)
    if not module_region and not any(str(env.get(name) or "").strip() for name in REGION_ENV_VARS):
        settings["region"] = DEFAULT_REGION
    return settings


def flag(key: str, value: object) -> str:
    """``-backend-config=key=value``; booleans are written as HCL writes them."""
    text = "true" if value is True else "false" if value is False else str(value)
    return f"-backend-config={key}={text}"


def read_fingerprint(workdir: str) -> Optional[Dict[str, str]]:
    """What ``workdir``'s state was last initialised at: ``{"endpoint", "bucket", "key"}``, the
    endpoint being ``""`` for AWS S3. ``None`` when there is no record (a workdir older than the
    file, or never initialised) or it cannot be read."""
    try:
        # A record is a few dozen bytes: a larger file, or a deeply nested one, is not ours.
        with open(Path(workdir) / FINGERPRINT_FILE, encoding="utf-8") as handle:
            document = json.loads(handle.read(_MAX_RECORD_BYTES))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    record = {name: document.get(name) for name in ("endpoint", "bucket", "key")}
    if not all(isinstance(value, str) for value in record.values()):
        return None
    # The endpoint is printed in the refusal: one that holds a control character, a space or a
    # quote is not what ``s3_endpoint`` writes, so a planted file cannot put them on a terminal.
    if _UNSAFE.search(record["endpoint"]):  # type: ignore[arg-type]
        return None
    return record  # type: ignore[return-value]


def write_fingerprint(workdir: str, endpoint: Optional[str], bucket: str, key: str) -> bool:
    """Record that ``workdir``'s state (``bucket`` and ``key``) lives at ``endpoint`` (``None``
    for AWS S3). The bucket and key are in it so that the record guards without the workdir's
    ``.terraform``, which anyone may remove.

    Owner-only, written beside the module and replaced whole. A failure is logged and ignored
    (``False``): the record is a guard, and a read-only workdir must not fail an init that
    succeeded. It holds the normalised endpoint, the bucket and the key, never a credential."""
    target = Path(workdir) / FINGERPRINT_FILE
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(dir=workdir, prefix=".s3-endpoint-")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"endpoint": endpoint or "", "bucket": bucket, "key": key}, handle)
            handle.write("\n")
        os.replace(temporary, target)
        return True
    except OSError as exc:
        logger.debug("s3_endpoint_fingerprint_not_written: %s", type(exc).__name__)
        if temporary is not None:
            # Best effort: the write already failed, and a leftover temporary file is harmless.
            with contextlib.suppress(OSError):
                os.unlink(temporary)
        return False


def changed_endpoint_error(before: str, now: Optional[str]) -> S3EndpointError:
    """The refusal of a state whose endpoint changed under the same bucket and key.

    Short on purpose: a failed init shows the last 500 to 800 characters of what tofu said
    (``fluid diff`` keeps 500), so what happened comes first and fits with the way on. A state is
    moved by copying its object to the new store: a manual ``tofu init`` there would lack the
    switches only ``fluid`` passes."""

    def shown(value: Optional[str]) -> str:
        return (value or "AWS S3")[:60]

    return S3EndpointError(
        f"This state was initialised at {shown(before)}; the environment now names {shown(now)} "
        "for the same bucket and key, so OpenTofu would find an empty state and plan everything "
        "as new. Set AWS_ENDPOINT_URL[_S3] back to the old endpoint. If the state is now at "
        f"{shown(now)} (you copied it there, or it is a separate state), delete {FINGERPRINT_FILE} "
        "in the workdir, beside main.tf.json."
    )


def flags_for(settings: Mapping[str, object]) -> List[str]:
    return [flag(key, value) for key, value in settings.items()]


__all__ = [
    "DEFAULT_REGION",
    "ENDPOINT_ENV_VARS",
    "FINGERPRINT_FILE",
    "IGNORE_ENV",
    "S3EndpointError",
    "changed_endpoint_error",
    "flag",
    "flags_for",
    "init_settings",
    "read_fingerprint",
    "s3_endpoint",
    "write_fingerprint",
]
