# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a managed Flink build puts data and runs, checked against ``contract.sovereignty``.

A managed job writes its own table, so no module holds it and the check every module passes
(``iac/placement.py``) never sees it. :func:`check_managed_placement` asks the same policy
engine, in the same words, before anything is deployed, about

- each expose a managed build writes, with the other exposes on the same cloud;
- the region the job gives its S3 and catalog clients, as ``fluid validate`` and ``fluid plan``
  do (``policy.sovereignty.client_regions``);
- the region an AWS host or an EKS cluster ARN states, for the endpoint, the catalog and the
  cluster or SQL Gateway that runs the job.

Nothing here makes a request. A cluster, a gateway or an AWS host whose name states no region is
said, not refused, and the region of a bucket is not known here at all.
"""

from __future__ import annotations

import re
from typing import Any, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from fluid_build.iac.placement import Placement, refuse_blocked_job
from fluid_build.iac.provider_match import canonical_cloud
from fluid_build.iac.s3_endpoint import AWS_DOMAINS
from fluid_build.policy.sovereignty import REGION_PLACED_PLATFORMS as _PLACED
from fluid_build.policy.sovereignty import binding_region
from fluid_build.streaming.compiler import (
    client_region,
    managed_builds,
    managed_config,
    managed_outputs,
)

#: An AWS region code. Closer than ``word-word-1``: a bucket may be a label of an S3 host.
_REGION = (
    r"(?:af|ap|ca|cn|eu|eusc|il|me|mx|sa|us)(?:-(?:gov|iso[a-z]?|de))?"
    r"-(?:north|south)?(?:east|west|north|south|central)-\d{1,2}"
)
#: The name ``aws eks update-kubeconfig`` gives a context unless ``--alias`` names another.
_EKS_CLUSTER = re.compile(r"arn:aws[a-z-]*:eks:([a-z0-9-]+):\d*:cluster/.+")
#: The name ``eksctl`` gives one: ``user@cluster.region.eksctl.io``.
_EKSCTL_CLUSTER = re.compile(r"(?:.+@)?[^@]+\.([a-z0-9-]+)\.eksctl\.io")
#: One label of an AWS host; ``s3-us-west-2`` is S3's older spelling.
_REGION_LABEL = re.compile(rf"(?:s3-)?(?:fips-)?({_REGION})")
#: Labels from before AWS wrote the region into every host: all are in us-east-1.
_FIRST_REGION_LABELS = frozenset({"compute-1", "s3-external-1"})
#: The domains of AWS hosts: its APIs, those of its other partitions, and the ones a gateway
#: may have.
_DOMAINS = (
    *AWS_DOMAINS,
    "api.amazonwebservices.com.cn",
    "api.amazonwebservices.eu",
    "c2s.ic.gov",
    "sc2s.sgov.gov",
    "cloud.adc-e.uk",
    "csp.hci.ic.gov",
    "compute.internal",
    "on.aws",
    "awsapprunner.com",
)


class _Job(NamedTuple):
    places: List[Placement]
    unread: List[str]


def check_managed_placement(contract: Mapping[str, Any], view: Mapping[str, Any]) -> List[str]:
    """Raise when the policy blocks where a managed build of ``contract`` puts data or runs.

    ``contract`` is what the job is compiled from. ``view`` is the part the policy reads of it
    (``policy.sovereignty.placement_view``), filled in from the environment. Returns the lines to log once:
    what does not refuse, and each cluster or gateway whose region is not known.

    Raises:
        SovereigntyViolationError: naming each place, the policy and what to write.
    """
    builds = managed_builds(contract)
    jobs = [_job(contract, build) for build in builds]
    return refuse_blocked_job(
        {**view, "exposes": _exposes(contract, view)},
        managed_outputs(contract),
        [place for job in jobs for place in job.places],
        [text for job in jobs for text in job.unread],
    )


def _exposes(contract: Mapping[str, Any], view: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The exposes to ask about, each under its cloud's own name: the ones the managed builds
    write, last, after the others on the same clouds."""
    managed = managed_outputs(contract)
    own: List[Mapping[str, Any]] = []
    others: List[Mapping[str, Any]] = []
    for expose in view["exposes"]:
        platform = expose["binding"]["platform"]
        binding = {**expose["binding"], "platform": canonical_cloud(platform) or platform}
        (own if expose["exposeId"] in managed else others).append({**expose, "binding": binding})
    clouds = {expose["binding"]["platform"] for expose in own}
    return [e for e in others if e["binding"]["platform"] in clouds] + own


def _job(contract: Mapping[str, Any], build: Mapping[str, Any]) -> _Job:
    """The hosts and the cluster one managed build names, and what states no region."""
    cfg = managed_config(build) or {}
    name = f"build {build.get('id')}"
    given = cfg.get("catalogProperties") or {}
    binding = _binding(contract, build)
    location = binding.get("location") or {}
    platform = canonical_cloud(binding.get("platform")) or binding.get("platform")
    places: List[Placement] = []
    unread: List[str] = []
    region = binding_region({**binding, "platform": platform})
    if not client_region(cfg, location.get("region")) and (region or platform not in _PLACED):
        # Else the expose, on a cloud with regions, is the finding: it names none.
        unread.append(f"{name}: neither client.region nor its expose names the region of its S3")
    for label, url in (
        ("the catalogProperties.s3.endpoint host", given.get("s3.endpoint")),
        ("the catalog host", location.get("uri")),
    ):
        region = _host_region(url)
        if region:
            places.append((f"{name}, {label}", region))
        elif _aws_domain(_host(url)):
            unread.append(f"{name}: no region could be read from {label} {_host(url)}")
    where, region = _cluster(cfg)
    if region:
        places.append((f"{name}, {where}", region))
    else:
        unread.append(f"{name}: no region could be read from the name of {where}")
    return _Job(places, unread)


def _cluster(cfg: Mapping[str, Any]) -> Tuple[str, Optional[str]]:
    """What runs the job, by name, and the region that name states."""
    if cfg.get("management") == "session":
        url = (cfg.get("session") or {}).get("gateway")
        return f"the SQL Gateway {urlsplit(str(url)).hostname}", _host_region(url)
    context = str((cfg.get("deployment") or {}).get("context"))
    stated = _EKS_CLUSTER.fullmatch(context) or _EKSCTL_CLUSTER.fullmatch(context)
    return f"the cluster of the kube context {context}", stated.group(1) if stated else None


def _binding(contract: Mapping[str, Any], build: Mapping[str, Any]) -> Mapping[str, Any]:
    """The binding of the one expose a managed build writes."""
    written = build.get("outputs") or []
    for expose in contract.get("exposes") or []:
        if isinstance(expose, Mapping) and expose.get("exposeId") in written:
            return expose.get("binding") or {}
    return {}


def _host(url: Any) -> str:
    return (urlsplit(url).hostname or "").rstrip(".") if isinstance(url, str) else ""


def _aws_domain(host: str) -> Optional[str]:
    """The domain of AWS ``host`` is in, or ``None``."""
    return next((domain for domain in _DOMAINS if host.endswith("." + domain)), None)


def _host_region(url: Any) -> Optional[str]:
    """The region an AWS host names, the label nearest its domain first; ``None`` elsewhere."""
    host = _host(url)
    if host.endswith(".ec2.internal"):
        return "us-east-1"
    domain = _aws_domain(host)
    if domain is None:
        return None
    for label in reversed(host[: -len(domain) - 1].split(".")):
        if label in _FIRST_REGION_LABELS:
            return "us-east-1"
        stated = _REGION_LABEL.fullmatch(label)
        if stated:
            return stated.group(1)
    return None


__all__ = ["check_managed_placement"]
