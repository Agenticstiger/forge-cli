# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract with a cloud expose beside a local one: one apply cannot land both.

Apart from the OpenTofu engine, which ``fluid plan`` does not load for a local contract.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from fluid_build.cli._common import CLIError

#: How many exposes a message names.
_SHOWN = 10
#: A cloud the schema names and no forge-cli provider applies. Without ``--provider`` the apply
#: refuses it by name (``apply_platform_unsupported``); ``--provider local`` skips that check.
_NOT_APPLIED = frozenset({"azure"})


def refuse_cloud_beside_local(contract: Mapping[str, Any], requested: str) -> None:
    """Refuse a contract with a cloud expose beside a local one, unless ``requested`` is a cloud.

    One apply uses one provider for every expose. The local one was chosen when the last expose
    is local, or by ``--provider local``: it wrote the BigQuery or Glue table as a file on this
    machine and reported success. An expose that something outside forge-cli writes, or a
    profile run (``kind: data_profile``), is not the apply's to land: its cloud counts for
    nothing here.

    Raises:
        CLIError: ``apply_mixed_providers``, with the way to apply each part.
    """
    from fluid_build.data_profile import is_profile
    from fluid_build.iac.cutover import resolve_engine
    from fluid_build.iac.provider_match import COMPANION_CLOUDS, canonical_cloud
    from fluid_build.util.contract import get_expose_id, written_outside_forge

    if requested not in ("auto", "local"):
        return
    local: List[str] = []
    profiles: List[str] = []
    clouds: Dict[str, List[str]] = {}
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        platform = binding.get("platform") if isinstance(binding, Mapping) else None
        cloud = canonical_cloud(platform)
        if not cloud and requested == "local" and str(platform).strip().lower() in _NOT_APPLIED:
            cloud = str(platform).strip().lower()
        if not cloud:
            continue
        name = repr(str(get_expose_id(expose)))
        if cloud == "local":
            (profiles if is_profile(expose) else local).append(name)
        elif (
            cloud not in COMPANION_CLOUDS
            and (cloud in _NOT_APPLIED or resolve_engine(None, cloud) == "opentofu")
            and not is_profile(expose)
            and not written_outside_forge(contract, get_expose_id(expose))
        ):
            clouds.setdefault(cloud, []).append(name)
    if not (local or profiles) or not clouds:
        return

    def listed(names: List[str]) -> str:
        more = len(names) - _SHOWN
        shown = ", ".join(names[:_SHOWN]) + (f" and {more} more" if more > 0 else "")
        return f"expose{'' if len(names) == 1 else 's'} {shown}"

    ways: List[str] = []
    applied = [cloud for cloud in clouds if cloud not in _NOT_APPLIED]
    if applied:
        flags = " and once more with ".join(f"--provider {cloud}" for cloud in applied)
        ways.append(f"pass {flags} to plan and apply what is on {' and on '.join(applied)}")
    for cloud in sorted(set(clouds) & _NOT_APPLIED):
        ways.append(
            f"write {listed(clouds[cloud])} with something else, no provider applies {cloud}"
        )
    if local:
        ways.append(
            f"move {listed(local)} to a contract of its own, which applies without a provider"
        )
    if profiles:
        ways.append(f"leave {listed(profiles)} as it is, a profile run writes it")
    on_clouds = " and ".join(f"{listed(names)} on {cloud}" for cloud, names in clouds.items())
    raise CLIError(
        1,
        "apply_mixed_providers",
        {
            "error": (
                f"the contract has {on_clouds} beside {listed(local + profiles)} on local, and "
                "one apply uses one provider: the local one would write what belongs on "
                f"{' and '.join(clouds)} as files on this machine"
            ),
            "hint": "; ".join(ways),
        },
    )
