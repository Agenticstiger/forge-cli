# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which images a contract may name for a scheduled task: the operator's allowlist.

A contract (or an overlay) can say where a build's scheduled ``fluid apply`` runs, and in which
image. That image runs with the product's credentials, so a contract cannot choose it alone:
the image must match an entry of ``FLUID_SCHEDULE_IMAGE_ALLOWLIST`` (deny unless listed). An
image given with ``--task-image`` is the operator's own and is not checked here.

The list is comma separated, each entry ``host[:port]/path``. Matching is by whole components,
never by string prefix: the image is parsed into host (with its optional port), repository path
components and digest; the host and port must equal the entry's (the host without regard to
case), and the entry's path components must be a leading run of the image's. So
``registry.example/team`` admits ``registry.example/team`` and ``registry.example/team/tool``,
not ``registry.example/team-evil/x``, ``registry.example.com.evil.net/x`` or
``registry.example:5000/x``.

Names are read as Docker reads them, for an entry and for an image alike. A first component
with no ``.`` and no ``:`` that is not ``localhost`` is no registry host: the name is on
``docker.io`` (no other spelling of it is an alias). On ``docker.io`` a repository of one
component is under ``library/``. So ``docker.io/acme`` admits ``acme/tool@sha256:...`` but not
``acme@sha256:...`` (that is ``docker.io/library/acme``), and ``docker.io/library`` admits
``ubuntu@sha256:...``. An entry has no such rewrite of its own path: ``docker.io/acme`` is the
prefix ``acme``.

A malformed entry (a scheme, a wildcard, ``@``, a space inside, an empty segment, a bad port) or
more than :data:`MAX_ENTRIES` entries makes the whole list invalid, and every image is refused.
A refusal never prints an entry: an entry that holds a credential must not reach a log.

Standard library only: ``fluid generate --help`` reaches this module.
"""

from __future__ import annotations

import os
import re
from typing import List, Optional, Tuple

ALLOWLIST_ENV = "FLUID_SCHEDULE_IMAGE_ALLOWLIST"
MAX_ENTRIES = 20
_MAX_ENTRY = 255

_HOST_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)
_PORT_RE = re.compile(r"[0-9]{1,5}")
_COMPONENT_RE = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}")
_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_DEFAULT_HOST = "docker.io"

_HINT = (
    f"List its registry path in {ALLOWLIST_ENV} (comma separated host[:port]/path entries, set "
    "by the operator where the schedule is generated), or pass the image with --task-image"
)

#: ``(host, port, path components)``
_Ref = Tuple[str, Optional[int], Tuple[str, ...]]


def _split_host(raw: str) -> Optional[Tuple[str, Optional[int]]]:
    host, sep, port = raw.partition(":")
    if not _HOST_RE.fullmatch(host):
        return None
    if not sep:
        return host.lower(), None
    if not _PORT_RE.fullmatch(port) or not 0 < int(port) <= 65535:
        return None
    return host.lower(), int(port)


def _has_host(parts: List[str]) -> bool:
    """Whether the first component of a name is a registry host, as Docker decides it."""
    first = parts[0]
    return len(parts) > 1 and ("." in first or ":" in first or first.lower() == "localhost")


def _parse_entry(raw: str) -> Optional[_Ref]:
    """One list entry as ``(host, port, path components)``, or ``None`` when it is malformed."""
    if not raw or len(raw) > _MAX_ENTRY or any(c.isspace() for c in raw):
        return None
    parts = raw.split("/")
    if len(parts) < 2:
        return None
    host: Optional[Tuple[str, Optional[int]]]
    if _has_host(parts):
        host, path = _split_host(parts[0]), tuple(parts[1:])
    else:
        host, path = (_DEFAULT_HOST, None), tuple(parts)
    if host is None or not all(_COMPONENT_RE.fullmatch(p) for p in path):
        return None
    return host[0], host[1], path


def _parse_image(image: str) -> Optional[_Ref]:
    """An image pinned by digest as ``(host, port, repository components)``, or ``None``."""
    if not isinstance(image, str) or len(image) > _MAX_ENTRY:
        return None
    digest = _DIGEST_RE.search(image)
    if digest is None or digest.end() != len(image):
        return None
    name = image[: digest.start()]
    head, slash, last = name.rpartition("/")
    base, colon, tag = last.partition(":")
    if colon and not _TAG_RE.fullmatch(tag):
        return None
    parts = [*head.split("/"), base] if slash else [base]
    host: Optional[Tuple[str, Optional[int]]]
    if _has_host(parts):
        host, parts = _split_host(parts[0]), parts[1:]
    else:
        host = (_DEFAULT_HOST, None)
    if host is None or not parts or not all(_COMPONENT_RE.fullmatch(p) for p in parts):
        return None
    if host == (_DEFAULT_HOST, None) and len(parts) == 1:
        parts = ["library", *parts]
    return host[0], host[1], tuple(parts)


def _allowlist(raw: Optional[str]) -> Tuple[List[_Ref], Optional[str]]:
    """The parsed list, or ``([], reason)`` when it is unset, empty or malformed."""
    if raw is None or not raw.strip():
        return [], f"{ALLOWLIST_ENV} is not set, so no image can come from a contract"
    entries = raw.split(",")
    if len(entries) > MAX_ENTRIES:
        return [], f"{ALLOWLIST_ENV} is not valid: it holds more than {MAX_ENTRIES} entries"
    parsed: List[_Ref] = []
    for number, entry in enumerate(entries, start=1):
        ref = _parse_entry(entry.strip())
        if ref is None:
            return [], (
                f"{ALLOWLIST_ENV} is not valid: entry {number} is not host[:port]/path "
                "(no scheme, wildcard, '@', space or empty segment)"
            )
        parsed.append(ref)
    return parsed, None


def check_image(image: str, allowlist: Optional[str] = None) -> Optional[str]:
    """``None`` when ``image`` (named by a contract) is listed, else why it is not.

    ``allowlist`` is the variable's text; ``None`` reads :data:`ALLOWLIST_ENV`.
    """
    raw = os.environ.get(ALLOWLIST_ENV) if allowlist is None else allowlist
    ref = _parse_image(image)
    if ref is None:
        return (
            "the contract's image must be pinned by digest, name@sha256:<64 lowercase hex>, "
            "to be checked against the allowlist"
        )
    entries, reason = _allowlist(raw)
    if reason is not None:
        return f"{reason}. {_HINT}"
    host, port, path = ref
    for e_host, e_port, e_path in entries:
        if (e_host, e_port) == (host, port) and path[: len(e_path)] == e_path:
            return None
    return f"the image is not under any entry of {ALLOWLIST_ENV}. {_HINT}"


__all__ = ["ALLOWLIST_ENV", "MAX_ENTRIES", "check_image"]
