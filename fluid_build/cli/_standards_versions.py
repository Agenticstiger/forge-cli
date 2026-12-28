# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The version options of the commands that write several standards at once.

``fluid generate artifacts`` and ``fluid ship`` (its stage 3) write the Linux Foundation ODPS,
Bitol's ODPS and ODCS side by side, and each takes the version of each standard the same way:
``--odps-lf-version``, ``--odps-bitol-version`` and ``--odcs-version``. Left out (or left
blank), stage 3 writes the newest version of each that the exporters support. A version an
exporter does not write, named by an option or by the environment pin of a standard the run
writes, is the typed error of that standard, which names the ones it does. Nothing here imports
an exporter until a version is named, so ``--help`` of those commands stays light.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Set

from ._common import CLIError

LF_HELP = (
    "Linux Foundation ODPS (--emit opds) version to write: 4.1 or 4.2 (default: 4.2, or the "
    "ODPS_VERSION environment variable). 4.2 names the data contract of each data access profile. "
    "4.3-draft is the development draft, not released, written only when named so"
)
BITOL_HELP = (
    "Bitol ODPS (--emit odps-bitol) version to write: v1.0.0 or v1.1.0 (default: v1.1.0, or the "
    "ODPS_API_VERSION environment variable). v1.1.0 adds the top-level type, from "
    "metadata.productType"
)
ODCS_HELP = (
    "ODCS (--emit odcs, and the contract beside each Bitol output port) version to write: "
    "3.1.0 or 3.2.0 (default: 3.2.0). A catalog that validates v3.1.0 only needs 3.1.0"
)

#: The same three, one line each, for ``fluid ship``: its ``--help`` has a line cap.
LF_BRIEF = "Linux Foundation ODPS: 4.1 or 4.2 (default 4.2, or $ODPS_VERSION)"
BITOL_BRIEF = "Bitol ODPS: 1.0.0 or 1.1.0 (default 1.1.0, or $ODPS_API_VERSION)"
ODCS_BRIEF = "ODCS: 3.1.0 or 3.2.0 (default 3.2.0)"

#: Per standard: the typed error, the option's name on ``StandardsVersions``, the method that
#: reads its version, and the emit keys that write it.
_STANDARDS = (
    ("odps_lf_version_unsupported", "odps_lf", "lf_version", ("opds",)),
    ("odps_bitol_version_unsupported", "odps_bitol", "bitol_version", ("odps-bitol",)),
    ("odcs_version_unsupported", "odcs", "odcs_version", ("opds", "odps-bitol", "odcs")),
)


def add_arguments(parser: Any, *, brief: bool = False) -> None:
    """``--odps-lf-version``, ``--odps-bitol-version`` and ``--odcs-version`` on ``parser``,
    with a one-line help each when ``brief``."""
    for flag, dest, text in (
        ("--odps-lf-version", "odps_lf_version", LF_BRIEF if brief else LF_HELP),
        ("--odps-bitol-version", "odps_bitol_version", BITOL_BRIEF if brief else BITOL_HELP),
        ("--odcs-version", "odcs_version", ODCS_BRIEF if brief else ODCS_HELP),
    ):
        parser.add_argument(flag, dest=dest, metavar="VERSION", default=None, help=text)


def _given(args: Any, name: str) -> Optional[Any]:
    """The option ``name``; ``None`` when it is left out or blank (a variable that expands to
    nothing is no choice)."""
    value = getattr(args, name, None)
    return None if value is None or not str(value).strip() else value


def _emitted(raw: Any) -> Optional[Set[str]]:
    """The emit keys the ``--emit`` text ``raw`` names; ``None`` when it names none (every
    emitter writes)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    keys = {part.strip() for part in raw.split(",") if part.strip()}
    return {"opds" if key == "odps" else key for key in keys}


def requested(args: Any, *, emit: Optional[str] = None, pins: bool = True) -> "Any":
    """The versions ``args`` ask for as a :class:`StandardsVersions`, each in its own
    spelling (``4.2``, ``v1.1.0``, ``v3.2.0``); a standard that is not asked for stays ``None``.

    A version an exporter does not write is its typed error: ``odps_lf_version_unsupported``,
    ``odps_bitol_version_unsupported`` or ``odcs_version_unsupported``, each with exit code 2.
    An option is read whatever ``--emit`` says; the environment pin of a standard
    (``ODPS_VERSION``, ``ODPS_API_VERSION``) is read when ``--emit`` writes that standard, so
    a pin no exporter writes stops the run before anything is read, cleared or written.
    ``emit`` is the ``--emit`` text the run writes with (``args.emit`` when it is ``None``);
    ``pins=False`` reads the options only, for a caller that does not yet know whether the run
    writes any document.
    """
    from fluid_build.forge.core.standards_versions import StandardsVersions
    from fluid_build.providers.base import ProviderError

    asked = StandardsVersions(
        odps_lf=_given(args, "odps_lf_version"),
        odps_bitol=_given(args, "odps_bitol_version"),
        odcs=_given(args, "odcs_version"),
    )
    emitted = _emitted(getattr(args, "emit", None) if emit is None else emit)
    spelled: Dict[str, Optional[str]] = {}
    for event, option, read, keys in _STANDARDS:
        chosen = getattr(asked, option) is not None
        spelled[option] = None
        written = emitted is None or bool(emitted.intersection(keys))
        if not chosen and not (pins and written):
            continue
        try:
            version = getattr(asked, read)()
        except ProviderError as exc:
            raise CLIError(2, event, {"message": str(exc)}) from exc
        if chosen:
            spelled[option] = version
    return StandardsVersions(**spelled)
