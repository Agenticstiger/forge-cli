# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a module would put data, checked against ``contract.sovereignty`` before it is built.

This is the one step every module of ``fluid generate iac`` and ``fluid apply`` passes:
:func:`refuse_blocked_placements` asks the policy engine that ``fluid validate`` and ``fluid
plan`` ask (``policy/sovereignty.py``) about each expose bound to the module's cloud and, for
AWS, about the region the shell sets when the bindings do not agree on one.

It runs beside the plugin's ``emit``, not in it: ``emit`` runs several times in one apply (the
attribution block, a moved catalog), and a finding is said once.

GCP and Databricks also ask the engine where they emit, before the module exists. On
Databricks that is every expose, so :func:`check_module_placement` leaves it to its emitter. On
GCP it is every resource, a location the binding left to a default included, but two exposes in
one dataset are one resource, with the first one's location. So GCP is checked here too.
"""

from __future__ import annotations

import os
from typing import Any, List, Mapping, Optional, Tuple

from .provider_match import is_cloud

Placement = Tuple[str, Optional[str]]

_NAMES = {"aws": "AWS", "gcp": "GCP", "snowflake": "Snowflake", "databricks": "Databricks"}

#: The clouds whose emitter checks each expose itself (see the module docstring).
_CHECKED_BY_THE_EMITTER = frozenset({"databricks"})

#: The clouds whose planner logs what does not refuse. It runs where the first expose is on that
#: cloud, or ``--provider`` names it.
_SAID_BY_THE_PLANNER = frozenset({"gcp"})

#: The binding does not choose a Snowflake region, it names the one the account is in, which the
#: module checks.
_SNOWFLAKE_FIX = (
    "Set binding.location.region on every snowflake expose to the region the account is in, "
    "such as eu-central-1. If the policy does not allow that region, use an account in one it "
    "allows, or change the policy."
)

#: What sets the AWS provider's region when the module does not, in the order it is read: the
#: provider documents both names, and the AWS SDK for Go it is built on takes the first that is
#: set (``regionEnvKeys`` in the SDK's ``config/env_config.go``).
_AWS_REGION_ENV = ("AWS_REGION", "AWS_DEFAULT_REGION")


def cloud_placements(contract: Mapping[str, Any], cloud: str) -> List[Placement]:
    """``(exposeId, region)`` for each expose bound to ``cloud``, under any of its names.

    The region is read where the cloud's emitter reads it (``policy.sovereignty.
    binding_region``) and is ``None`` for a binding that names none on a cloud that places data
    in a region. An expose that names none on any other cloud is left out.
    """
    from ..policy.sovereignty import REGION_PLACED_PLATFORMS, binding_region

    out: List[Placement] = []
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if not is_cloud(binding, cloud):
            continue
        region = binding_region({**binding, "platform": cloud})
        if region or cloud in REGION_PLACED_PLATFORMS:
            out.append((str(expose.get("exposeId") or f"exposes[{index}]"), region))
    return out


def _pins_a_region(contract: Mapping[str, Any]) -> bool:
    """Whether the AWS module names its region itself: its bindings name exactly one."""
    from .providers.aws import named_region_codes

    return len(named_region_codes(contract)) == 1


def _shell_region(contract: Mapping[str, Any]) -> Optional[Placement]:
    """Where an AWS module goes that pins no region: what the shell that applies sets."""
    if _pins_a_region(contract):
        return None
    first, second = (os.environ.get(name) for name in _AWS_REGION_ENV)
    if first and second and first != second:
        return "the module's region (AWS_REGION, which wins over AWS_DEFAULT_REGION)", first
    if first or second:
        return f"the module's region ({_AWS_REGION_ENV[0 if first else 1]})", first or second
    from .target_identity import aws_profile_region

    profile = aws_profile_region(os.environ)
    return ("the module's region (the AWS profile's)", profile) if profile else None


#: Said when an AWS module pins no region and none can be read here: the provider may still find
#: one (a machine's metadata service), and nobody checked it.
_REGION_NOT_READ = (
    "aws sovereignty (warning): the AWS exposes do not name one region, and no region is set here "
    "(AWS_REGION, AWS_DEFAULT_REGION or the profile's), so the region the module would use was "
    "not checked. Set AWS_REGION."
)


def check_module_placement(contract: Mapping[str, Any], cloud: Optional[str]) -> List[str]:
    """:func:`refuse_blocked_placements` for a module about to be built, once per module."""
    if cloud in _CHECKED_BY_THE_EMITTER:
        return []
    return refuse_blocked_placements(contract, cloud)


def refuse_blocked_placements(contract: Mapping[str, Any], cloud: Optional[str]) -> List[str]:
    """Raise when the contract's policy blocks where a module for ``cloud`` puts data.

    ``contract`` has its ``{{ env.* }}`` placeholders filled in, as every module's has. The
    mode decides, as everywhere: under ``strict`` a finding refuses, under ``advisory`` and
    ``audit`` it passes, and is returned as a line for the caller to log once. A denied region
    refuses in every mode.

    Raises:
        SovereigntyViolationError: naming each expose, the policy and what to write.
    """
    sovereignty = contract.get("sovereignty")
    if not cloud or not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    placements = cloud_placements(contract, cloud)
    if not placements:
        return []
    from ..policy.sovereignty import REGION_PLACED_PLATFORMS, SovereigntyValidator

    shell = _shell_region(contract) if cloud == "aws" else None
    placements += [shell] if shell else []
    names = frozenset(where for where, _region in placements)
    _, violations = SovereigntyValidator().check_placements(
        sovereignty,
        placements,
        region_placed=names if cloud in REGION_PLACED_PLATFORMS else frozenset(),
        snowflake_placed=names if cloud == "snowflake" else frozenset(),
        filled=True,
        unshown=frozenset({shell[0]} if shell else ()),
    )
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        raise _refusal(cloud, sovereignty, errors, shell[0] if shell else None)
    if cloud in _SAID_BY_THE_PLANNER:
        return []
    from .._console import one_line
    from .._errors import spell

    # An exposeId is the contract's own text: spelled, it cannot break a log line in two.
    lines = [f"{cloud} sovereignty ({v.severity}): {v.expose_id}: {v.message}" for v in violations]
    unread = cloud == "aws" and shell is None and not _pins_a_region(contract)
    return list(
        dict.fromkeys(
            [*(one_line(spell(line)) for line in lines), *([_REGION_NOT_READ] if unread else [])]
        )
    )


def _refusal(
    cloud: str, sovereignty: Mapping[str, Any], errors: List[Any], shell: Optional[str]
) -> Exception:
    """The refusal for ``errors``; ``shell`` is what they call the region the shell sets."""
    from .._errors import SovereigntyViolationError, doc_url
    from ..policy.sovereignty import (
        DEFAULT_ENFORCEMENT_MODE,
        may_show_region,
        shown_jurisdiction,
        snowflake_region_code,
    )

    def listed(key: str) -> str:
        # The contract is filled in from the environment: an entry the tables do not know is
        # counted, not shown. A Snowflake policy may name regions by Snowflake's own ids.
        entries = sovereignty.get(key) or []
        code = snowflake_region_code if cloud == "snowflake" else str
        known = [region for region in entries if may_show_region(code(region))]
        hidden = len(entries) - len(known)
        others = [f"{hidden} more the region tables do not know"] if hidden and known else []
        only = [f"{hidden} the region tables do not know"] if hidden and not known else []
        return ", ".join(known + others + only)

    allowed, denied = listed("allowedRegions"), listed("deniedRegions")
    if allowed:
        rule = f"allows {allowed}"
    elif sovereignty.get("jurisdiction"):
        rule = f"requires jurisdiction {shown_jurisdiction(sovereignty['jurisdiction'])}"
    elif denied:
        rule = f"denies {denied}"
    else:
        rule = "requires a region it can check"
    # ``where: message``, not ``[where]``: the CLI renders errors through Rich, which reads
    # square brackets as markup.
    findings = "; ".join(dict.fromkeys(f"{v.expose_id}: {v.message}" for v in errors))
    mode = sovereignty.get("enforcementMode", DEFAULT_ENFORCEMENT_MODE)
    name = _NAMES.get(cloud, cloud)
    fix = (
        f"Set binding.location.region on every {cloud} expose to one region the policy allows, "
        "or change the policy."
    )
    refused = {v.expose_id for v in errors}
    if shell in refused:
        allowed_shell = "Set AWS_REGION to a region the policy allows in the shell that runs this"
        fix = f"{allowed_shell}." if refused == {shell} else f"{allowed_shell}. {fix}"
    return SovereigntyViolationError(
        what=f"{name} placement refused by the sovereignty policy: {findings}",
        why=(
            f"contract.sovereignty is enforced ({mode}) and {rule}; this is where the {name} "
            "resources would be created."
        ),
        fix=_SNOWFLAKE_FIX if cloud == "snowflake" else fix,
        doc=doc_url("sovereignty"),
    )


__all__ = ["check_module_placement", "cloud_placements", "refuse_blocked_placements"]
