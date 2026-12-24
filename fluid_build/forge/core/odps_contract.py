# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Check a build archive against the contract profile of an ODPS document that pins it.

The Open Data Product Specification 4.3 (a development draft, not released) lets a contract
profile name the archive of a build: ``buildURL``, ``hashType`` and ``checksum``, the digest
of the file's bytes. ``fluid plan --odps`` calls :func:`verify_archive` so that a plan is made
only for the archive the document names. The checksum identifies bytes. It does not show who
made the archive or that a build ran.

Only the stdlib is imported at module scope: the light CLI keeps ``fluid --help`` free of
heavy imports.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

#: The draft's ``hashType`` values, with the hashlib name and the hex length of each.
HASH_ALGORITHMS = {
    "SHA-256": ("sha256", 64),
    "SHA-384": ("sha384", 96),
    "SHA-512": ("sha512", 128),
}

_HEX = re.compile(r"[0-9a-fA-F]+")


class OdpsContractError(ValueError):
    """The document pins no archive, or not this one. ``event`` is the tag CI greps for."""

    def __init__(
        self,
        event: str,
        message: str,
        *,
        expected: Optional[str] = None,
        actual: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.event = event
        self.expected = expected
        self.actual = actual


def _invalid(message: str) -> OdpsContractError:
    return OdpsContractError("odps_contract_profile_invalid", message)


def load_document(path: Path) -> Mapping[str, Any]:
    """The ODPS document at ``path``, JSON or YAML; an export envelope is unwrapped."""
    try:
        text = Path(path).read_text(encoding="utf-8")
        try:
            data = json.loads(text)
        except ValueError:
            import yaml

            data = yaml.safe_load(text)
    except (OSError, UnicodeDecodeError, RecursionError) as exc:
        raise _invalid(f"the ODPS document cannot be read: {type(exc).__name__}") from exc
    except Exception as exc:  # yaml.YAMLError, without quoting the document
        raise _invalid("the ODPS document is neither JSON nor YAML") from exc
    if isinstance(data, Mapping) and isinstance(data.get("artifacts"), Mapping):
        data = data["artifacts"]
    if not isinstance(data, Mapping):
        raise _invalid("the file is not an ODPS document")
    return data


def verify_archive(document: Mapping[str, Any], archive: Path, profile: str = "default") -> str:
    """The digest of ``archive`` when it is the one ``product.contract.<profile>`` pins, else an
    :class:`OdpsContractError`. A profile that only refers to another (``$ref``) is not followed."""
    product = document.get("product")
    profiles = product.get("contract") if isinstance(product, Mapping) else None
    entry = profiles.get(profile) if isinstance(profiles, Mapping) else None
    if not isinstance(entry, Mapping):
        raise OdpsContractError(
            "odps_contract_profile_missing",
            f"the document has no contract profile {profile[:80]!r} under product.contract",
        )
    if entry.get("type") != "FLUID":
        raise _invalid(f"contract profile {profile[:80]!r} is not of type FLUID")
    hash_type, expected = entry.get("hashType"), entry.get("checksum")
    if not isinstance(hash_type, str) or hash_type not in HASH_ALGORITHMS:
        raise _invalid(
            f"contract profile {profile[:80]!r} needs a hashType of "
            f"{', '.join(HASH_ALGORITHMS)} and a checksum"
        )
    name, length = HASH_ALGORITHMS[hash_type]
    if not isinstance(expected, str) or len(expected) != length or not _HEX.fullmatch(expected):
        raise _invalid(f"contract profile {profile[:80]!r}: checksum is not a {hash_type} digest")
    digest = hashlib.new(name)
    with Path(archive).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, expected.lower()):
        raise OdpsContractError(
            "odps_contract_checksum_mismatch",
            f"the archive has {hash_type} {actual}, the contract profile pins {expected.lower()}",
            expected=expected.lower(),
            actual=actual,
        )
    return actual
