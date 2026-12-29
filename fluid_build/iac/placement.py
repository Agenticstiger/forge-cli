# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a module would put data, checked against ``contract.sovereignty`` before it is built.

This is the one step every module of ``fluid generate iac`` and ``fluid apply`` passes:
:func:`refuse_blocked_placements` asks the policy engine that ``fluid validate`` and ``fluid
plan`` ask (``policy/sovereignty.py``) about each expose bound to the module's cloud and, for
AWS, about the region the shell sets when the bindings do not agree on one.

``fluid apply`` asks once more, and first: :func:`refuse_blocked_run`, about every place the whole
run writes, before a hook, a job or a build of it starts. A run may build no module, or start a
job before its module.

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
from typing import (
    TYPE_CHECKING,
    Any,
    Collection,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from .provider_match import is_cloud

if TYPE_CHECKING:
    from .._build_region import BuildPlace

Placement = Tuple[str, Optional[str]]

_NAMES = {
    "aws": "AWS",
    "gcp": "GCP",
    "snowflake": "Snowflake",
    "databricks": "Databricks",
    "flink": "Managed Flink",
    "run": "Data",
    "build": "Build",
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
    "aws sovereignty (warning): the contract does not name one AWS region, and none is set here "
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


def refuse_blocked_module_region(
    contract: Mapping[str, Any], cloud: Optional[str], resources: Any
) -> List[str]:
    """:func:`refuse_blocked_placements` for an AWS module without an AWS expose, such as the
    Glue registry schemas of Kafka topics: it pins no region, so it goes where the shell says.

    ``resources`` are the ones the built module holds. A module that only removes things holds
    none and is not asked about, so taking the last one down still works.

    Raises:
        SovereigntyViolationError: naming the module's region, the policy and what to set.
    """
    sovereignty = contract.get("sovereignty")
    if cloud != "aws" or not resources or not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    if cloud_placements(contract, cloud):
        return []  # asked with them
    _refuse_unfilled(sovereignty)
    shell = _shell_region(contract)
    if shell is None:
        return [_REGION_NOT_READ]
    violations = _violations(sovereignty, cloud, [shell], frozenset({shell[0]}))
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        raise _refusal(cloud, sovereignty, errors, shell[0])
    return _lines(cloud, violations)


def refuse_blocked_run(
    contract: Mapping[str, Any],
    *,
    module: Optional[str],
    written: Optional[Collection[str]],
    job_first: bool = False,
    holds: bool = False,
    builds: Collection[str] = (),
    own_profile: Collection[str] = (),
) -> List[str]:
    """Raise when the policy blocks a place one ``fluid apply`` writes, before any of it starts.

    ``contract`` has its placeholders filled in (``policy.sovereignty.placement_view`` is
    enough). ``module`` is the cloud the run builds an OpenTofu module for, or ``None``: its
    exposes count, and for AWS the region the shell gives it. ``written`` are the exposes that a
    build, a job or the local provider of this run writes, on any cloud; ``None`` is all of them.
    An expose on another cloud that nothing here writes is not asked about.

    ``builds`` are the names of the builds this run starts (``_build_region.build_name``). One may
    name a region of its own, which its engine takes before the binding of its output: that is
    asked about as well, unless it is the output's (``_build_region.build_places``, which has
    ``own_profile``).

    ``job_first``: the run deploys a job before the module exists. Elsewhere the plan of the
    module still tells a region only the provider can read; here nothing stops the job later, so
    ``strict`` refuses a region nobody can read. ``holds``: an AWS module holds something though
    no expose is on AWS (:func:`refuse_blocked_module_region`).

    Returns the lines to log about the places outside the module: it says its own.

    Raises:
        SovereigntyViolationError: naming each place, the policy and what to write.
    """
    from .._build_region import BIGQUERY_DEFAULT
    from ..policy.sovereignty import (
        REGION_PLACED_PLATFORMS,
        binding_region,
        buckets_without_a_region,
        build_regions,
    )
    from .provider_match import canonical_cloud

    sovereignty = contract.get("sovereignty")
    if not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    clouds: Dict[str, str] = {}
    own: List[Placement] = cloud_placements(contract, module) if module else []
    others: List[Placement] = []
    # A local expose in a bucket: AWS picked its region, unless the store is the operator's own.
    buckets = () if _own_object_store() else buckets_without_a_region(contract)
    placed_clouds = REGION_PLACED_PLATFORMS | {_BUCKET, _BUILD}
    clouds.update({where: str(module) for where, _region in own})
    for index, expose in enumerate(contract.get("exposes") or []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if not isinstance(binding, Mapping) or (module and is_cloud(binding, module)):
            continue
        where = str(expose.get("exposeId") or f"exposes[{index}]")
        if written is not None and where not in written:
            continue
        cloud = canonical_cloud(binding.get("platform")) or str(binding.get("platform")).lower()
        region = binding_region({**binding, "platform": cloud})
        if where in buckets:
            cloud = _BUCKET
        if region or cloud in placed_clouds:
            others.append((where, region))
            clouds[where] = cloud
    on_aws = module == "aws" and (bool(own) or holds)
    shell = _shell_region(contract) if on_aws else None
    named = build_regions(contract, builds=builds, own_profile=own_profile, by_variables=True)
    if shell:  # the variable itself is asked about already
        named = [place for place in named if place.by_build or place.region != shell[1]]
    others += [(place.where, place.region) for place in named]
    clouds.update({place.where: _BUILD for place in named})
    # The module's own first: a border is reported at the place that crosses it, and the module
    # says the ones between its own.
    places = own + ([shell] if shell else []) + others
    if not places and not on_aws:
        return []
    _refuse_unfilled(sovereignty)
    unread = on_aws and shell is None and not _pins_a_region(contract)
    if shell:
        clouds[shell[0]] = "aws"
    region_placed = frozenset(w for w, cloud in clouds.items() if cloud in placed_clouds)
    snowflake = frozenset(w for w, cloud in clouds.items() if cloud == "snowflake")
    unshown = frozenset({shell[0]} if shell else ()) | {
        place.where for place in named if not place.by_build and place.setting != BIGQUERY_DEFAULT
    }

    def found(asked: List[Placement]) -> List[Any]:
        return _violations(
            sovereignty,
            "run",
            asked,
            unshown,
            region_placed=region_placed,
            snowflake_placed=snowflake,
        )

    violations = found(places)
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        blocked = {clouds[v.expose_id] for v in errors}
        on = blocked.pop() if len(blocked) == 1 else "run"
        on = on if on in _NAMES else "run"
        refused = {v.expose_id for v in errors}
        raise _refusal(
            on,
            sovereignty,
            errors,
            shell[0] if shell else None,
            where=None if on == module else "this is where the apply would write",
            builds=[place for place in named if place.where in refused],
        )
    if unread and job_first:
        _refuse_unread("aws", sovereignty, _RUN_REGION_NOT_READ, _RUN_UNREAD_FIX)
    outside = {where for where, _region in others}
    # The border check stops at its first finding, which may be between the module's own.
    violations = violations + found(places[:1] + others)
    lines = [_lines(clouds[v.expose_id], [v]) for v in violations if v.expose_id in outside]
    return list(dict.fromkeys(line for said in lines for line in said))


#: What a local expose at an ``s3://`` location is on.
_BUCKET = "s3"

#: What a region that a build names is on: whatever cloud its engine writes to.
_BUILD = "build"


def refuses_an_unplaced_bucket(sovereignty: Mapping[str, Any]) -> bool:
    """Whether an apply from this environment refuses a local expose in a bucket whose region the
    contract does not name (:func:`refuse_blocked_run`): only a ``strict`` policy does, and not
    where the operator's own object store holds the bucket."""
    from ..policy.sovereignty import DEFAULT_ENFORCEMENT_MODE, EnforcementMode

    mode = sovereignty.get("enforcementMode", DEFAULT_ENFORCEMENT_MODE)
    return bool(mode == EnforcementMode.STRICT.value) and not _own_object_store()


def _own_object_store() -> bool:
    """Whether the operator's environment sends S3 to a store that is not AWS, as the local
    provider's own reader of it does (``build_runners/duckdb/runner.py::_s3_endpoint_override``)."""
    from urllib.parse import urlsplit

    from .s3_endpoint import AWS_DOMAINS, ENDPOINT_ENV_VARS, IGNORE_ENV

    if os.environ.get(IGNORE_ENV, "").strip().lower() == "true":
        return False
    urls = (os.environ.get(name, "").strip() for name in ENDPOINT_ENV_VARS)
    url = next((url for url in urls if url), "")
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not host or "@" in parsed.netloc:
        return False  # the writer ignores such a value and goes to AWS
    return not any(host == domain or host.endswith("." + domain) for domain in AWS_DOMAINS)


_RUN_REGION_NOT_READ = (
    "the contract does not name one AWS region, and none is set here, so where its AWS tables go "
    "cannot be checked before the managed job starts"
)

_RUN_UNREAD_FIX = (
    "Set AWS_REGION to a region the policy allows, or name one region in binding.location.region "
    "of every aws expose."
)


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

#: The same on a cloud whose exposes each name their own region.
_PLAN_FIX_ELSEWHERE = (
    "Make the plan again with binding.location.region of every {cloud} expose in a region the "
    "policy allows (the variable it names, if it names one), then apply that plan."
)

#: What a finding calls a region in the plan an apply makes for itself, and the way on.
_OWN_PLAN_REGION = "the region in the plan of this apply"

_OWN_PLAN_FIX = (
    "Set AWS_REGION to a region the policy allows in the shell that runs this. The region came "
    "from a source only the AWS provider reads, such as the machine's own."
)

_OWN_PLAN_NOT_READ = (
    "no region is set here, and the plan of this apply could not be read back to find the one the "
    "AWS provider read, so where it puts data was not checked"
)

_PLAN_PLACE_NOT_KNOWN = (
    "the saved plan was made for a region the region tables do not know, and the contract now "
    "names another one, so where the plan puts data was not checked"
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
    unknown: bool = False,
    holds: bool = False,
    own_plan: bool = False,
) -> List[str]:
    """Raise when the policy blocks a region a saved OpenTofu plan was made for.

    ``regions`` are the ones the plan names: its record (``opentofuPlan.target``), or what it
    creates and updates. The AWS provider writes its region on each planned resource that has one,
    also a region forge cannot read (a machine's own). From a shell in another region it stops
    halfway: what has no region, such as a role, exists by then. ``unread`` says no region is
    known from either: unless the module names its own, ``strict`` refuses that and the other
    modes return a line. Only on AWS: elsewhere each expose names its region.

    ``unknown``: the plan recorded that an expose had a region the tables do not know, whose text
    it does not hold. That is only no finding while the contract still names such a one.
    ``holds``: the plan puts something there though no expose is on ``cloud``. ``own_plan``: it is
    the plan this apply made for itself, not a saved one.

    Returns the lines to log, as :func:`refuse_blocked_placements` does, about the plan alone. A
    region that one asks about anyway (an expose's, the shell's) is left to it.

    Raises:
        SovereigntyViolationError: naming the plan's region, the policy and what to do.
    """
    from ..policy.sovereignty import may_show_region

    sovereignty = contract.get("sovereignty")
    if not cloud or not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    exposes = cloud_placements(contract, cloud)
    if not exposes and not holds:
        return []
    _refuse_unfilled(sovereignty)
    if unread and cloud == "aws":
        return _unread_plan_region(contract, sovereignty)
    fix = _PLAN_FIX if cloud == "aws" else _PLAN_FIX_ELSEWHERE.format(cloud=cloud)
    lines: List[str] = []
    if unknown and all(region is None or may_show_region(region) for _where, region in exposes):
        severity = _refuse_unread(cloud, sovereignty, _PLAN_PLACE_NOT_KNOWN, fix)
        lines.append(_line(cloud, severity, f"{_PLAN_PLACE_NOT_KNOWN}."))
    # With the exposes, as a transfer across a border shows only beside them; their own
    # findings are the module's to say.
    shell = _shell_region(contract) if cloud == "aws" else None
    # In any case: Google writes a multi-region either way (``EU``, ``eu``).
    asked = {str(region).lower() for _where, region in [*exposes, *([shell] if shell else [])]}
    new = sorted(region for region in set(regions) if region.lower() not in asked)
    name = _OWN_PLAN_REGION if own_plan else _PLAN_REGION
    own = {f"{name} ({position})": region for position, region in enumerate(new, 1)}
    if len(new) == 1:
        own = {name: new[0]}
    violations = [
        v for v in _violations(sovereignty, cloud, [*exposes, *own.items()]) if v.expose_id in own
    ]
    errors = [v for v in violations if v.severity == "error"]
    if errors:
        made_for = (
            f"this is the region the {'plan of this apply' if own_plan else 'saved plan'} names"
        )
        way_on = _OWN_PLAN_FIX if own_plan else fix
        raise _refusal(cloud, sovereignty, errors, None, fix=way_on, where=made_for)
    return lines + _lines(cloud, violations)


def _unread_plan_region(contract: Mapping[str, Any], sovereignty: Mapping[str, Any]) -> List[str]:
    if _pins_a_region(contract):
        return []
    severity = _refuse_unread("aws", sovereignty, _PLAN_REGION_NOT_READ, _PLAN_FIX)
    return [f"aws sovereignty ({severity}): {_PLAN_REGION_NOT_READ}."]


def refuse_unreadable_own_plan(contract: Mapping[str, Any]) -> List[str]:
    """For :func:`region_not_read` when the plan of the apply cannot be read back either."""
    sovereignty = contract["sovereignty"]
    severity = _refuse_unread("aws", sovereignty, _OWN_PLAN_NOT_READ, _RUN_UNREAD_FIX)
    return [_line("aws", severity, f"{_OWN_PLAN_NOT_READ}.")]


def region_not_read(contract: Mapping[str, Any], cloud: Optional[str]) -> bool:
    """Whether an AWS module goes to a region that only its provider can read, under a policy.
    The plan names it then: :func:`refuse_blocked_plan_region` with ``own_plan``."""
    if cloud != "aws" or not contract.get("sovereignty"):
        return False
    return not _pins_a_region(contract) and _shell_region(contract) is None


def places_to_record(contract: Mapping[str, Any], cloud: str) -> Dict[str, Optional[str]]:
    """``exposeId -> region`` of the exposes on ``cloud``, for the record of a saved plan. The
    apply may fill the contract in differently, and Snowflake and Databricks resources name no
    region. A region the tables do not know could be any variable's value: it is ``None``."""
    from ..policy.sovereignty import may_show_region

    placed = [(where, region) for where, region in cloud_placements(contract, cloud) if region]
    return {where: region if may_show_region(region) else None for where, region in placed}


def _refuse_unread(cloud: str, sovereignty: Mapping[str, Any], what: str, fix: str) -> str:
    """Refuse a region nobody read under ``strict``; the severity it has in the other modes."""
    from .._errors import SovereigntyViolationError, doc_url
    from ..policy.sovereignty import DEFAULT_ENFORCEMENT_MODE, EnforcementMode, severity_for

    mode = sovereignty.get("enforcementMode", DEFAULT_ENFORCEMENT_MODE)
    severity = severity_for(EnforcementMode(mode))
    if severity != "error":
        return severity
    raise SovereigntyViolationError(
        what=f"{_NAMES.get(cloud, cloud)} placement refused by the sovereignty policy: {what}",
        why=f"contract.sovereignty is enforced ({mode}), and a region nobody read cannot be shown "
        "to be one it allows.",
        fix=fix,
        doc=doc_url("sovereignty"),
    )


def shell_region_findings(
    contract: Mapping[str, Any], cloud: Optional[str], *, holds: bool = False
) -> List[str]:
    """What the policy says about the region the shell gives an AWS module that names none, as
    lines. For ``fluid plan --tofu``: it refuses nothing, the apply of the plan does. ``holds``:
    the module holds something, whether or not an expose is on AWS."""
    sovereignty = contract.get("sovereignty")
    if cloud != "aws" or not isinstance(sovereignty, Mapping) or not sovereignty:
        return []
    exposes = cloud_placements(contract, cloud)
    if not (exposes or holds) or _pins_a_region(contract):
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
    builds: Sequence[BuildPlace] = (),
) -> Exception:
    """The refusal for ``errors``; ``shell`` is what they call the region the shell sets, and
    ``fix`` replaces the way on that follows from the two, ``where`` what the places are.
    ``builds`` are the refused ones that a build names."""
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
    on = "each expose above to a" if cloud == "run" else f"every {cloud} expose to one"
    way_on = f"Set binding.location.region on {on} region the policy allows, or change the policy."
    refused = {v.expose_id for v in errors}
    if shell in refused:
        allowed_shell = "Set AWS_REGION to a region the policy allows in the shell that runs this"
        way_on = f"{allowed_shell}." if refused == {shell} else f"{allowed_shell}. {way_on}"
    if builds:
        ways = " ".join(dict.fromkeys(_way_on_for_a_build(place) for place in builds))
        only = refused == {place.where for place in builds}
        way_on = f"{ways} Or change the policy." if only else f"{ways} {way_on}"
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


def _way_on_for_a_build(place: BuildPlace) -> str:
    from .._build_region import BIGQUERY_DEFAULT
    from .._gcp_project import GCP_REGION_ENV

    if place.by_build:
        return f"Set {place.setting} of build {place.build_id} to a region the policy allows."
    if place.setting == BIGQUERY_DEFAULT:
        return (
            f"Nothing names a location for build {place.build_id}, so dbt takes the default: name "
            "one the policy allows in binding.location.region of its tables."
        )
    key = "location" if place.setting == GCP_REGION_ENV else "region"
    return (
        f"Build {place.build_id} names no region, so it takes {place.setting}: set that to a "
        f"region the policy allows, or name one in execution.runtime.resources.{key} of the build."
    )


__all__ = [
    "check_module_placement",
    "cloud_placements",
    "places_to_record",
    "refuse_blocked_job",
    "refuse_blocked_module_region",
    "refuse_blocked_placements",
    "refuse_blocked_plan_region",
    "refuse_blocked_run",
    "refuse_unreadable_own_plan",
    "region_not_read",
    "shell_region_findings",
]
