# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a module would put data, checked against ``contract.sovereignty`` before it is built.

This is the one step every module of ``fluid generate iac`` and ``fluid apply`` passes:
:func:`refuse_blocked_placements` asks the policy engine that ``fluid validate`` and ``fluid
plan`` ask (``policy/sovereignty.py``) about each expose bound to the module's cloud and, for
AWS, about the region the shell sets when the bindings do not agree on one.

A saved OpenTofu plan was perhaps made in another shell, or where only the provider could read the
region: :func:`refuse_blocked_plan_region` asks about the regions the plan names itself.

It runs beside the plugin's ``emit``, not in it: ``emit`` runs several times in one apply (the
attribution block, a moved catalog), and a finding is said once.

GCP and Databricks also ask the engine where they emit, before the module exists. On
Databricks that is every expose, so :func:`check_module_placement` leaves it to its emitter. On
GCP it is every resource, a location the binding left to a default included, but two exposes in
one dataset are one resource, with the first one's location. So GCP is checked here too.
"""

from __future__ import annotations

import os
from typing import Any, Collection, FrozenSet, List, Mapping, Optional, Tuple

from .provider_match import is_cloud

Placement = Tuple[str, Optional[str]]

_NAMES = {
    "aws": "AWS",
    "gcp": "GCP",
    "snowflake": "Snowflake",
    "databricks": "Databricks",
    "flink": "Managed Flink",
}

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
        # Its emitter asks about each expose, but reads the policy as it stands.
        if cloud_placements(contract, cloud) and isinstance(contract.get("sovereignty"), Mapping):
            _refuse_unfilled(contract["sovereignty"])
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
    _refuse_unfilled(sovereignty)
    shell = _shell_region(contract) if cloud == "aws" else None
    placements += [shell] if shell else []
    unshown = frozenset({shell[0]} if shell else ())
    violations = _violations(sovereignty, cloud, placements, unshown)
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        raise _refusal(cloud, sovereignty, errors, shell[0] if shell else None)
    if cloud in _SAID_BY_THE_PLANNER:
        return []
    unread = cloud == "aws" and shell is None and not _pins_a_region(contract)
    return _lines(cloud, violations) + ([_REGION_NOT_READ] if unread else [])


def _violations(
    sovereignty: Mapping[str, Any],
    cloud: str,
    placements: List[Placement],
    unshown: FrozenSet[str] = frozenset(),
    *,
    region_placed: Optional[FrozenSet[str]] = None,
    snowflake_placed: Optional[FrozenSet[str]] = None,
) -> List[Any]:
    """What the policy engine finds about ``placements``: all of them on ``cloud``, unless the
    last two name the ones on a cloud with regions and on Snowflake."""
    from ..policy.sovereignty import REGION_PLACED_PLATFORMS, SovereigntyValidator

    names = frozenset(where for where, _region in placements)
    if region_placed is None:
        region_placed = names if cloud in REGION_PLACED_PLATFORMS else frozenset()
    if snowflake_placed is None:
        snowflake_placed = names if cloud == "snowflake" else frozenset()
    _, violations = SovereigntyValidator().check_placements(
        sovereignty,
        placements,
        region_placed=region_placed,
        snowflake_placed=snowflake_placed,
        filled=True,
        unshown=unshown,
    )
    return violations


def _lines(cloud: str, violations: List[Any]) -> List[str]:
    """``violations`` as log lines, each once."""
    lines = (_line(cloud, v.severity, f"{v.expose_id}: {v.message}") for v in violations)
    return list(dict.fromkeys(lines))


def _line(cloud: str, severity: str, text: str) -> str:
    from .._console import one_line
    from .._errors import spell

    # An exposeId is the contract's own text: spelled, it cannot break a log line in two.
    return str(one_line(spell(f"{cloud} sovereignty ({severity}): {text}")))


#: What a finding calls a region a saved plan names.
_PLAN_REGION = "the saved plan's region"

_PLAN_FIX = (
    "Make the plan again with a region the policy allows (AWS_REGION, or one "
    "binding.location.region on every aws expose), then apply that plan. If an apply of this one "
    "already stopped halfway, look for what it created that has no region, such as an IAM role."
)

_PLAN_REGION_NOT_READ = (
    "the saved plan names no region: none could be read when it was made, and what it creates "
    "names none, so where it puts data was not checked"
)


def refuse_blocked_plan_region(
    contract: Mapping[str, Any],
    cloud: Optional[str],
    regions: Collection[str],
    *,
    unread: bool = False,
) -> List[str]:
    """Raise when the policy blocks a region a saved OpenTofu plan was made for.

    ``regions`` are the ones the plan names: its record (``opentofuPlan.target``), or what it
    creates and updates. The AWS provider writes its region on each planned resource that has one,
    also a region forge cannot read (a machine's own). From a shell in another region it stops
    halfway: what has no region, such as a role, exists by then. ``unread`` says no region is
    known from either: unless the module names its own, ``strict`` refuses that and the other
    modes return a line. Asks about AWS regions.

    Returns the lines to log, as :func:`refuse_blocked_placements` does, about the plan alone. A
    region that one asks about anyway (an expose's, the shell's) is left to it.

    Raises:
        SovereigntyViolationError: naming the plan's region, the policy and what to do.
    """
    sovereignty = contract.get("sovereignty")
    if cloud != "aws" or not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    exposes = cloud_placements(contract, cloud)
    if not exposes:
        return []
    _refuse_unfilled(sovereignty)
    if unread:
        return _unread_plan_region(contract, sovereignty)
    # With the exposes, as a transfer across a border shows only beside them; their own
    # findings are the module's to say.
    shell = _shell_region(contract)
    asked = {region for _where, region in [*exposes, *([shell] if shell else [])]}
    new = sorted(set(regions) - asked)
    own = {f"{_PLAN_REGION} ({position})": region for position, region in enumerate(new, 1)}
    if len(new) == 1:
        own = {_PLAN_REGION: new[0]}
    violations = [
        v for v in _violations(sovereignty, cloud, [*exposes, *own.items()]) if v.expose_id in own
    ]
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        made_for = "this is the region the saved plan names"
        raise _refusal(cloud, sovereignty, errors, None, fix=_PLAN_FIX, where=made_for)
    return _lines(cloud, violations)


def _unread_plan_region(contract: Mapping[str, Any], sovereignty: Mapping[str, Any]) -> List[str]:
    from .._errors import SovereigntyViolationError, doc_url
    from ..policy.sovereignty import DEFAULT_ENFORCEMENT_MODE, EnforcementMode, severity_for

    if _pins_a_region(contract):
        return []
    mode = sovereignty.get("enforcementMode", DEFAULT_ENFORCEMENT_MODE)
    severity = severity_for(EnforcementMode(mode))
    if severity != "error":
        return [f"aws sovereignty ({severity}): {_PLAN_REGION_NOT_READ}."]
    raise SovereigntyViolationError(
        what=f"AWS placement refused by the sovereignty policy: {_PLAN_REGION_NOT_READ}",
        why=f"contract.sovereignty is enforced ({mode}), and a region nobody read cannot be shown "
        "to be one it allows.",
        fix=_PLAN_FIX,
        doc=doc_url("sovereignty"),
    )


def shell_region_findings(contract: Mapping[str, Any], cloud: Optional[str]) -> List[str]:
    """What the policy says about the region the shell gives an AWS module that names none, as
    lines. For ``fluid plan --tofu``: it refuses nothing, the apply of the plan does."""
    sovereignty = contract.get("sovereignty")
    if cloud != "aws" or not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    exposes = cloud_placements(contract, cloud)
    if not exposes or _pins_a_region(contract):
        return []
    shell = _shell_region(contract)
    if shell is None:
        return [_REGION_NOT_READ]
    found = _violations(sovereignty, cloud, [*exposes, shell], frozenset({shell[0]}))
    return _lines(cloud, [v for v in found if v.expose_id == shell[0]])


def refuse_blocked_job(
    contract: Mapping[str, Any],
    written: Collection[str],
    places: List[Placement],
    unread: List[str],
) -> List[str]:
    """Raise when the policy blocks an expose of ``contract`` or a place a streaming job names.

    For the jobs no module holds (``streaming/placement.py``), which put their data in S3.
    ``written`` are the exposes the jobs write, ``places`` where else they run and connect (the
    region their clients are given comes with the exposes, ``client_regions``), and ``unread``
    what states no region that could be read. A blocked expose that no job writes refuses too:
    the module that holds it is built only after the jobs are deployed (the caller leaves out
    the ones on clouds no job writes to). The lines returned are
    about the jobs alone: the module of the other exposes has its own.

    Raises:
        SovereigntyViolationError: naming each place, the policy and what to write.
    """
    from ..policy.sovereignty import client_regions, contract_placements, region_placed_exposes

    sovereignty = contract.get("sovereignty")
    if not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    _refuse_unfilled(sovereignty)
    named = frozenset(where for where, _region in places)
    exposes = contract_placements(contract)
    placed = region_placed_exposes(contract) | named
    snowflake = region_placed_exposes(contract, frozenset({"snowflake"}))

    def found(placements: List[Placement]) -> List[Any]:
        return _violations(
            sovereignty, "flink", placements, region_placed=placed, snowflake_placed=snowflake
        )

    jobs = named | {place.where for place in client_regions(contract)}
    violations = found([*exposes, *places])
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        others = {v.expose_id for v in errors} - jobs - set(written)
        uses = (
            "these are the places the contract names" if others else "these are the places it uses"
        )
        raise _refusal("flink", sovereignty, errors, None, fix=_JOB_FIX, where=uses)
    own = [v for v in violations if v.expose_id in jobs or v.expose_id in written]
    # The border check stops at its first finding, which may be about the other exposes alone.
    own += found([p for p in exposes if p[0] in jobs or p[0] in written] + places)
    return _lines("flink", own) + [
        _line("flink", "warning", f"{what}, so where that is was not checked") for what in unread
    ]


_JOB_FIX = (
    "Name a region the policy allows for each place above, or change the policy: "
    "binding.location.region of the expose, binding.location.uri for the catalog, and in "
    "properties.parameters.flink of the build catalogProperties, deployment.context or "
    "session.gateway."
)


#: What the policy engine reads of the policy.
_POLICY_KEYS = (
    "allowedRegions",
    "crossBorderTransfer",
    "dataResidency",
    "deniedRegions",
    "enforcementMode",
    "jurisdiction",
)


def _refuse_unfilled(sovereignty: Mapping[str, Any]) -> None:
    """Refuse a policy that still holds a ``{{ env.* }}`` placeholder: a region list with one
    matches nothing, so a denied region would pass without a word."""
    unfilled = [key for key in _POLICY_KEYS if "{{" in str(sovereignty.get(key))]
    if not unfilled:
        return
    from .._errors import SovereigntyViolationError, doc_url

    raise SovereigntyViolationError(
        what=f"The contract's sovereignty policy cannot be read: {', '.join(unfilled)} names a "
        "variable that was not read",
        why="A policy that cannot be read cannot say where the data may be.",
        fix="Set the variable where this runs. One whose name looks like a credential is never "
        "filled in: give it another name.",
        doc=doc_url("sovereignty"),
    )


def _refusal(
    cloud: str,
    sovereignty: Mapping[str, Any],
    errors: List[Any],
    shell: Optional[str],
    *,
    fix: Optional[str] = None,
    where: Optional[str] = None,
) -> Exception:
    """The refusal for ``errors``; ``shell`` is what they call the region the shell sets, and
    ``fix`` replaces the way on that follows from the two, ``where`` what the places are."""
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
    way_on = (
        f"Set binding.location.region on every {cloud} expose to one region the policy allows, "
        "or change the policy."
    )
    refused = {v.expose_id for v in errors}
    if shell in refused:
        allowed_shell = "Set AWS_REGION to a region the policy allows in the shell that runs this"
        way_on = f"{allowed_shell}." if refused == {shell} else f"{allowed_shell}. {way_on}"
    return SovereigntyViolationError(
        what=f"{name} placement refused by the sovereignty policy: {findings}",
        why=(
            f"contract.sovereignty is enforced ({mode}) and {rule}; "
            + (where or f"this is where the {name} resources would be created")
            + "."
        ),
        fix=fix or (_SNOWFLAKE_FIX if cloud == "snowflake" else way_on),
        doc=doc_url("sovereignty"),
    )


__all__ = [
    "check_module_placement",
    "cloud_placements",
    "refuse_blocked_job",
    "refuse_blocked_placements",
    "refuse_blocked_plan_region",
    "shell_region_findings",
]
