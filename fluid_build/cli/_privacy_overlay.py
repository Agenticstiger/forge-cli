# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an ``--env`` overlay may not do to a contract's ``privacy`` block.

The block is the data owner's rules for a release, so only the contract itself sets it.
``fluid profile``, ``fluid privacy-audit`` and ``fluid bundle`` share these comparisons;
imports are inside the functions so the cold CLI path stays light.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

#: A contract with no ``privacy`` key, told apart from one whose block is null.
_NO_BLOCK = object()


def _read(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """``contract`` in the form for the engines, where the block stands at ``privacy`` in every
    version. ``fluid bundle`` compares contracts as they are written."""
    from fluid_build._contract_loader import read_extensions

    return read_extensions(contract)


def _read_base(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """:func:`_read` of the contract without its overlay, which is read to compare and never acted
    on: what its ``requiredExtensions`` lists may stand in the overlay alone."""
    from fluid_build._forge_extensions import without_unused

    return _read(without_unused(contract))


def block_changed(base: Mapping[str, Any], overlaid: Mapping[str, Any]) -> bool:
    """Whether the overlay changed, added or removed the ``privacy`` block."""
    base, overlaid = _read_base(base), _read(overlaid)
    return base.get("privacy", _NO_BLOCK) != overlaid.get("privacy", _NO_BLOCK)


def withholding_dropped(base: Mapping[str, Any], overlaid: Mapping[str, Any]) -> Optional[str]:
    """``expose.column`` of a column the base contract withholds that the overlay no longer ties
    to a sensitive one while still declaring it, or ``None``.

    An overlay that rewrites a relationship's ``fromColumns`` leaves the block as it was and
    still takes a tie away.
    """
    from fluid_build.forge_datamodel.semantics_builder import declared_columns
    from fluid_build.policy._common import iter_exposes
    from fluid_build.profiler import policy

    try:
        before = policy.withheld_columns(policy.policy_of(base), base)
        after = policy.withheld_columns(policy.policy_of(overlaid), overlaid)
    except policy.PolicyRefused:
        # A block that cannot be enforced refuses the profile on its own.
        return None
    declared = {
        str(each["exposeId"]): set(declared_columns(each))
        for each in iter_exposes(dict(overlaid))
        if isinstance(each.get("exposeId"), str)
    }
    for expose_id in sorted(before):
        for column in sorted(before[expose_id]):
            if column in declared.get(expose_id, ()) and column not in after.get(expose_id, ()):
                return f"{expose_id}.{column}"
    return None


def overlay_added(base: Mapping[str, Any], overlaid: Mapping[str, Any]) -> Optional[str]:
    """The first expose (``exposeId``) or column (``expose.column``) the overlay declares that the
    contract alone does not, or ``None``.

    The block names exposes and columns, so it was written for the ones the contract declares: an
    expose or column an overlay adds could carry what the block withholds under a name it does
    not list.
    """
    from fluid_build.forge_datamodel.semantics_builder import declared_columns
    from fluid_build.policy._common import iter_exposes

    def _declared(contract: Mapping[str, Any]) -> dict:
        return {
            str(each["exposeId"]): set(declared_columns(each))
            for each in iter_exposes(dict(contract))
            if isinstance(each.get("exposeId"), str)
        }

    before, after = _declared(base), _declared(overlaid)
    for expose_id in sorted(after):
        if expose_id not in before:
            return expose_id
        for column in sorted(after[expose_id] - before[expose_id]):
            return f"{expose_id}.{column}"
    return None


def privacy_left_alone(base: Mapping[str, Any], overlaid: Mapping[str, Any]) -> bool:
    """Whether the overlay left a contract's ``privacy`` block, every tie to a column it lists
    and the exposes and columns it was written for as the contract has them; ``False`` for a
    contract without the block.

    ``False`` too when the block cannot be enforced on either contract: then what the overlay
    did to the ties cannot be told.
    """
    base, overlaid = _read_base(base), _read(overlaid)
    if "privacy" not in base or block_changed(base, overlaid):
        return False
    from fluid_build.profiler import policy

    try:
        policy.withheld_columns(policy.policy_of(base), base)
        policy.withheld_columns(policy.policy_of(overlaid), overlaid)
    except policy.PolicyRefused:
        return False
    return withholding_dropped(base, overlaid) is None and overlay_added(base, overlaid) is None


def overlay_privacy_refusal(
    env: str, base: Mapping[str, Any], overlaid: Mapping[str, Any]
) -> Optional[dict]:
    """``{"detail", "next"}`` of the first thing the ``env`` overlay may not do to a contract with
    a privacy block (change the block, take a tie away, add an expose or column), or ``None``."""
    base, overlaid = _read_base(base), _read(overlaid)
    if block_changed(base, overlaid):
        return {
            "detail": f"--env {env} changes the contract's privacy block, which only the "
            "contract itself sets",
            "next": "move the change into the contract's own privacy block, or leave --env out",
        }
    if "privacy" not in base:
        return None
    dropped = withholding_dropped(base, overlaid)
    if dropped is not None:
        return {
            "detail": f"--env {env} takes away what ties {dropped} to a column the contract's "
            "privacy block lists, so the overlay would publish it",
            "next": "leave the tie in the contract, or leave --env out",
        }
    added = overlay_added(base, overlaid)
    if added is not None:
        return {
            "detail": f"--env {env} adds {added}, which the contract does not declare, so its "
            "privacy block was not written for it",
            "next": "declare it in the contract itself, or leave --env out",
        }
    return None


#: What :func:`_bundle_source` returns for a ``.tgz`` it cannot read.
_UNREADABLE: Mapping[str, Any] = {}


def _bundle_source(path: Any) -> Optional[Mapping[str, Any]]:
    """The MANIFEST ``source`` record of a ``.tgz`` bundle; ``None`` for a path that is not one,
    and an empty record for one that cannot be read."""
    from fluid_build._contract_loader import _is_bundle_path

    if not _is_bundle_path(str(path)):
        return None
    import tarfile
    from pathlib import Path

    from fluid_build.forge.core.bundle import read_bundle_source

    try:
        return read_bundle_source(Path(str(path))) or _UNREADABLE
    except (tarfile.TarError, OSError, ValueError):
        return _UNREADABLE


def bundle_built_with_env(path: Any) -> Optional[str]:
    """The environment a ``.tgz`` bundle records it was built with, or ``None``.

    A bundle holds the contract with its overlay merged in, so the contract inside cannot be compared with
    the one the overlay was applied to.
    """
    built = (_bundle_source(path) or _UNREADABLE).get("env")
    return built if isinstance(built, str) and built else None


def bundle_privacy_unchanged(path: Any) -> bool:
    """Whether a ``.tgz`` bundle records that its ``--env`` overlay left the privacy block alone
    (:func:`privacy_left_alone`).

    ``fluid bundle --env`` writes the record after it compared the overlaid contract with the
    contract alone. Like the ``env`` it sits beside, it is a MANIFEST field outside the bundle's
    digest: a bundle without it, from an earlier forge or one that cannot be read, reads as
    ``False``.
    """
    from fluid_build.forge.core.bundle import PRIVACY_UNCHANGED

    return (_bundle_source(path) or _UNREADABLE).get("privacyBlock") == PRIVACY_UNCHANGED
