# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The standards versions one ``fluid generate artifacts`` run writes.

Stage 3 writes three standards: the Linux Foundation ODPS (``--emit opds``), Bitol's ODPS
(``--emit odps-bitol``) and ODCS (``--emit odcs``, and the contract written beside each Bitol
output port). Each takes the version it is asked for (``--odps-lf-version``,
``--odps-bitol-version``, ``--odcs-version``). Asked for none, stage 3 writes the newest
version of each the exporter supports, unless the environment pins one (``ODPS_VERSION`` for
the Linux Foundation ODPS, ``ODPS_API_VERSION`` for Bitol's; ODCS has no pin): the explicit
choice of an operator wins over the newest. A blank option or variable is no choice. The
exporters' own defaults, which every other command keeps, do not move.

A version no exporter writes, named by an option or by a pin, is the typed error of that
standard (:class:`~fluid_build.providers.opds.versions.OpdsVersionError`,
:class:`~fluid_build.providers.odps_standard.versions.BitolVersionError`,
:class:`~fluid_build.providers.odcs.versions.OdcsVersionError`); :meth:`StandardsVersions.check`
raises it before a run changes anything. Nothing here imports an exporter until a version is
read, so ``--help`` stays light.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable, Optional, Tuple


def _pin(*names: str) -> Tuple[str, Optional[str]]:
    """The first of the environment variables ``names`` that is set to something, and its
    value; ``None`` for the value when none is (a blank one is not)."""
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return name, value
    return names[0], None


@dataclass(frozen=True)
class StandardsVersions:
    """The versions asked for; ``None`` is "the newest this stage writes"."""

    odps_lf: Optional[str] = None
    odps_bitol: Optional[str] = None
    odcs: Optional[str] = None

    def lf_version(self) -> str:
        """The Linux Foundation ODPS version to write: ``4.1`` or ``4.2``."""
        from fluid_build.providers.opds.versions import (
            NEWEST_VERSION,
            OpdsVersionError,
            normalize_version,
        )

        if self.odps_lf is not None:
            return normalize_version(self.odps_lf)
        name, pinned = _pin("ODPS_VERSION", "OPDS_VERSION")
        if pinned is None:
            return NEWEST_VERSION
        try:
            return normalize_version(pinned)
        except OpdsVersionError as exc:
            raise OpdsVersionError(f"{name}: {exc}") from exc

    def bitol_version(self) -> str:
        """The Bitol ODPS ``apiVersion`` to write: ``v1.0.0`` or ``v1.1.0``."""
        from fluid_build.providers.odps_standard.versions import (
            NEWEST_API_VERSION,
            BitolVersionError,
            normalize_api_version,
        )

        if self.odps_bitol is not None:
            return normalize_api_version(self.odps_bitol)
        name, pinned = _pin("ODPS_API_VERSION")
        if pinned is None:
            return NEWEST_API_VERSION
        try:
            return normalize_api_version(pinned)
        except BitolVersionError as exc:
            raise BitolVersionError(f"{name}: {exc}") from exc

    def odcs_version(self) -> str:
        """The ODCS ``apiVersion`` to write: ``v3.1.0`` or ``v3.2.0``."""
        from fluid_build.providers.odcs.versions import SUPPORTED_VERSIONS, normalize_version

        if self.odcs is not None:
            return normalize_version(self.odcs)
        return SUPPORTED_VERSIONS[-1]

    def check(self, keys: Optional[Iterable[str]] = None) -> None:
        """Read the version of each standard the emit ``keys`` write (``None``: every one), so
        a version no exporter writes raises before a run clears or writes anything."""
        wanted = None if keys is None else set(keys)
        if wanted is None or "opds" in wanted:
            self.lf_version()
        if wanted is None or "odps-bitol" in wanted:
            self.bitol_version()
        if wanted is None or wanted & {"opds", "odps-bitol", "odcs"}:
            self.odcs_version()


__all__ = ["StandardsVersions"]
