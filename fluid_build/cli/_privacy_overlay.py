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


def block_changed(base: Mapping[str, Any], overlaid: Mapping[str, Any]) -> bool:
    """Whether the overlay changed, added or removed the ``privacy`` block."""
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


def privacy_left_alone(base: Mapping[str, Any], overlaid: Mapping[str, Any]) -> bool:
    """Whether the overlay left a contract's ``privacy`` block, and every tie to a column it
    lists, as the contract has them; ``False`` for a contract without the block.

    ``False`` too when the block cannot be enforced on either contract: then what the overlay
    did to the ties cannot be told.
    """
    if "privacy" not in base or block_changed(base, overlaid):
        return False
    from fluid_build.profiler import policy

    try:
        policy.withheld_columns(policy.policy_of(base), base)
        policy.withheld_columns(policy.policy_of(overlaid), overlaid)
    except policy.PolicyRefused:
        return False
    return withholding_dropped(base, overlaid) is None


def bundle_built_with_env(path: Any) -> Optional[str]:
    """The environment a ``.tgz`` bundle records it was built with, or ``None``.

    A bundle holds the contract with its overlay merged in, so the contract inside cannot be compared with
    the one the overlay was applied to.
    """
    from fluid_build._contract_loader import _is_bundle_path

    if not _is_bundle_path(str(path)):
        return None
    import tarfile
    from pathlib import Path

    from fluid_build.forge.core.bundle import read_bundle_source

    try:
        source = read_bundle_source(Path(str(path)))
    except (tarfile.TarError, OSError, ValueError):
        return None
    built = source.get("env") if source else None
    return built if isinstance(built, str) and built else None


def bundle_privacy_unchanged(path: Any) -> bool:
    """Whether a ``.tgz`` bundle records that its ``--env`` overlay left the privacy block, and
    every tie to a column the block lists, as the contract has them.

    ``fluid bundle --env`` writes the record after it compared the overlaid contract with the
    contract alone (:func:`block_changed`, :func:`withholding_dropped`). Like the ``env`` it sits
    beside, it is a MANIFEST field outside the bundle's digest: a bundle without it, from an
    earlier forge or with a tie dropped, reads as ``False``.
    """
    from fluid_build._contract_loader import _is_bundle_path

    if not _is_bundle_path(str(path)):
        return False
    import tarfile
    from pathlib import Path

    from fluid_build.forge.core.bundle import PRIVACY_UNCHANGED, read_bundle_source

    try:
        source = read_bundle_source(Path(str(path)))
    except (tarfile.TarError, OSError, ValueError):
        return False
    return bool(source) and source.get("privacyBlock") == PRIVACY_UNCHANGED
