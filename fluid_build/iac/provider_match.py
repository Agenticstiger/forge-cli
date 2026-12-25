# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cloud detection + the ``--provider``/binding cross-check.

Two commands take a ``--provider`` override — ``fluid generate iac`` and
``fluid apply`` — and both resolve it through the same
``generate_iac._resolve_provider``. Before this module existed, an explicit
override was honoured verbatim: ``--provider gcp`` on an AWS-bound contract
emitted a module against the GCP plugin, which found no GCP bindings and
wrote a resource-free ``main.tf.json`` with exit 0. Worse, an expose whose
binding is shape-compatible across clouds (an object-store location, say)
emitted the *wrong* cloud's resources — a ``google_storage_bucket`` named
after an S3 bucket, carrying ``location: us-east-1``, which is not a valid
GCS location.

``--provider`` was never a retargeting switch. It exists to disambiguate:
``_resolve_provider`` raises ``generate_iac_ambiguous_provider`` when a
contract spans clouds and tells the operator to pass it, and
``generate_iac_no_provider`` when nothing is detectable at all. Retargeting
is done by editing ``binding`` — see ``examples/sovereignty-platform-swap``,
which swaps one product across AWS / GCP / Snowflake with three contract
files and never once passes ``--provider``.

So the rule is: *the requested provider must be among the clouds the
contract declares*. Both documented uses survive it (an ambiguous contract
declares every cloud you could pick; an undetectable one declares none, and
a mismatch needs something to mismatch against), while the contradiction is
rejected before a byte is emitted.

The detection table lives here, not in the caller, deliberately. PR #475's
post-mortem found a user-blocking bug caused by a validator hand-rolling a
second copy of the emitter's storage-scheme table and letting the two
desync; the fix was to give both sides one importable resolver. Same shape
here: ``generate_iac`` re-exports these helpers rather than owning them, so
a new alias cannot land on one side of the gate only.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, List, Mapping, Optional, Tuple

# Cloud aliases → canonical IaC plugin name. The contract surface uses a few
# interchangeable spellings (``binding.provider: aws`` vs ``binding.platform:
# aws``; ``google``/``bigquery`` for GCP; ``duckdb`` for the in-process local
# runner). Normalising here means a contract authored with any documented
# spelling auto-detects, instead of only the single ``exposes[].binding.platform``
# token the pre-2026-06 resolver inspected.
PROVIDER_ALIASES = {
    "aws": "aws",
    "s3": "aws",
    "glue": "aws",
    "athena": "aws",
    "redshift": "aws",
    "gcp": "gcp",
    "google": "gcp",
    "gcs": "gcp",
    "bigquery": "gcp",
    "snowflake": "snowflake",
    # Confluent Cloud Tableflow (managed Kafka->Iceberg) — ``binding.platform:
    # confluent`` auto-detects to the OpenTofu confluent plugin, matching its
    # entry in OPENTOFU_DEFAULT_PROVIDERS.
    "confluent": "confluent",
    # Databricks Unity Catalog — ``binding.platform: databricks`` auto-detects
    # to the OpenTofu databricks plugin. Without this entry the contract
    # detects as no cloud at all and ``fluid apply`` falls back to the native
    # path, which has no Databricks apply.
    "databricks": "databricks",
    # A Kafka-API broker (Apache Kafka, Redpanda, Strimzi, MSK without Glue): the ``kafka``
    # plugin creates its topics. A companion cloud, see COMPANION_CLOUDS.
    "kafka": "kafka",
    # ``local`` (and its DuckDB engine) is a recognised target but has no
    # OpenTofu plugin — it runs in-process. Detected so we can emit an
    # actionable error rather than the misleading "no supported cloud".
    "local": "local",
    "duckdb": "local",
}

# An unambiguous AWS region (``us-east-1``, ``eu-west-2`` …) is a last-resort
# detection hint — GCP regions (``us-central1``) and the dash-suffixed AWS form
# are distinguishable by the trailing ``-<n>``.
AWS_REGION_RE = re.compile(r"^[a-z]{2}-[a-z]+-\d+$")

#: Clouds a build may run on that no IaC module compiles builds for: the
#: Databricks plugin manages exposes only, so a dbt build on Databricks next to
#: exposes on another cloud says where that build runs, not a second cloud. It
#: would make the contract ambiguous, and ``fluid apply`` then falls back to the
#: native engine. With no other cloud declared it still counts (see
#: ``_without_build_only``). Drop a cloud from here once its plugin emits build
#: resources.
BUILD_ONLY_CLOUDS = frozenset({"databricks"})


#: Clouds that provision a plane beside another cloud's, never instead of it: the ``kafka``
#: plugin creates a contract's topics, whatever cloud its tables are on. Automatic
#: resolution (:func:`detect_clouds`) drops one when another cloud is declared, so a
#: contract that applies through the aws, gcp or snowflake plugin today (an MSK product with
#: its tables on aws) applies the same way with the same module. ``--provider kafka`` still
#: names it: :func:`detect_cloud_declarations` keeps it, and that pass has its own state.
COMPANION_CLOUDS = frozenset({"kafka"})


class ProviderBindingMismatch(Exception):
    """``--provider X`` contradicts every cloud the contract declares.

    Carries the structured facts so each caller can render them in its own
    idiom (``CLIError`` payload for the CLI, log fields for the audit
    trail) without re-deriving them from the message string.
    """

    def __init__(self, requested: str, detected: List[str], source: Optional[str] = None):
        self.requested = requested
        self.detected = list(detected)
        self.source = source
        where = f" ({source})" if source else ""
        super().__init__(
            f"--provider {requested} contradicts the contract's binding.\n"
            f"  requested:         {requested}\n"
            f"  contract declares: {', '.join(self.detected)}{where}\n\n"
            "The emitted module would not match the contract — it would be "
            "empty, or describe the wrong cloud. Either change the contract's "
            "`binding` to target "
            f"{requested}, or drop --provider and let it auto-detect."
        )


def canonical_cloud(token: object) -> str:
    """Map a raw contract platform/provider token to a canonical cloud name.

    Returns the canonical name (``aws``/``gcp``/``snowflake``/``confluent``/
    ``databricks``/``local``), the name of an installed IaC plugin platform
    (an entry point in ``fluid_build.iac_providers``; names only, nothing is
    imported), or ``""`` when the token is empty or unrecognised.
    """
    if not isinstance(token, str):
        return ""
    key = token.strip().lower().replace("-", "_")
    cloud = PROVIDER_ALIASES.get(key, "")
    if cloud or not key:
        return cloud
    from .registry import is_iac_entrypoint_platform

    return key if is_iac_entrypoint_platform(key) else ""


def is_cloud(binding: object, cloud: str) -> bool:
    """Does ``binding`` (a mapping) declare a platform belonging to ``cloud``?

    The per-exposure half of the same question :func:`detect_cloud_declarations`
    answers for the whole contract, and it must use the same table. Each IaC
    plugin filters ``exposes[]`` with this rather than comparing
    ``binding.platform`` to a literal cloud name, because the two questions —
    "which plugin runs?" and "which exposures are mine?" — are answered by
    different code and a literal on one side desyncs them: ``platform: glue``
    auto-detected as AWS and was then skipped by every AWS filter, emitting an
    empty module for a correctly-detected provider.
    """
    if not isinstance(binding, Mapping):
        return False
    return canonical_cloud(binding.get("platform")) == cloud


def names_another_platform(binding: Mapping[str, Any], cloud: str) -> bool:
    """Whether ``binding`` says that it is not on ``cloud``.

    One that names no platform does not say so, nor one whose platform is still a template:
    ``fluid validate`` reads those unresolved."""
    platform = binding.get("platform")
    if not isinstance(platform, str) or not platform.strip() or "{{" in platform:
        return False
    return not is_cloud(binding, cloud)


def binds_cloud(contract: Mapping[str, Any], cloud: str) -> bool:
    """Does any expose bind ``cloud``? Reads a contract of any shape without raising."""
    exposes = contract.get("exposes")
    return isinstance(exposes, list) and any(
        isinstance(expose, Mapping) and is_cloud(expose.get("binding"), cloud) for expose in exposes
    )


def first_bound_cloud(contract: Mapping[str, Any]) -> str:
    """The cloud of the first expose that names a platform, or ``""``; any shape is read.

    The expose ``cli._common.resolve_provider_from_contract`` plans with, for a contract
    too malformed for it to read.
    """
    exposes = contract.get("exposes")
    for expose in exposes if isinstance(exposes, list) else []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        platform = binding.get("platform") if isinstance(binding, Mapping) else None
        if platform and isinstance(platform, str):
            return canonical_cloud(platform)
    return ""


def candidate_regions(contract: Mapping[str, Any]) -> List[str]:
    """Region strings declared on the top-level / expose bindings."""
    regions: List[str] = []

    def _collect(binding: object) -> None:
        if not isinstance(binding, dict):
            return
        for value in (binding.get("region"), (binding.get("location") or {}).get("region")):
            if isinstance(value, str) and value:
                regions.append(value)

    _collect(contract.get("binding"))
    for exposure in contract.get("exposes") or []:
        _collect((exposure or {}).get("binding") or {})
    return regions


def _build_declarations(contract: Mapping[str, Any]) -> Iterator[Tuple[object, str]]:
    """``builds[].provider`` and ``builds[].execution.runtime.platform`` tokens."""
    for i, build in enumerate(contract.get("builds") or []):
        if not isinstance(build, dict):
            continue
        runtime = (build.get("execution") or {}).get("runtime") or {}
        platform = runtime.get("platform") if isinstance(runtime, dict) else None
        yield build.get("provider"), f"builds[{i}].provider"
        yield platform, f"builds[{i}].execution.runtime.platform"


def _without_build_only(found: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """``found`` less a :data:`BUILD_ONLY_CLOUDS` cloud only a build declared, when
    another cloud is declared too. Alone it stays: the contract then applies on
    that cloud, through its plugin, whose refusals (a build that names its own
    host) must keep running."""
    kept = [
        (cloud, source)
        for cloud, source in found
        if not (cloud in BUILD_ONLY_CLOUDS and source.startswith("builds["))
    ]
    return kept or found


def detect_cloud_declarations(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """Every canonical cloud the contract declares, with where it said so.

    Inspects, in the order the spec documents them:

    * ``exposes[].binding.provider`` / ``exposes[].binding.platform``
    * top-level ``binding.provider`` / ``binding.platform`` (Snowflake- and
      single-binding contracts that declare the cloud once at the root)
    * ``builds[].provider`` and ``builds[].execution.runtime.platform``

    Falls back to an unambiguous AWS region (``binding.region`` /
    ``binding.location.region``) only when no platform/provider token was
    found, so a region never overrides an explicit binding.

    Companion clouds (:data:`COMPANION_CLOUDS`) are included: this is what ``--provider`` is
    checked against. Returns ``(cloud, source_path)`` pairs, order-preserving and de-duplicated
    on the cloud — the first declaration of a cloud is the one reported, since
    that is the one an operator reading the error will find first. The
    source path is dotted contract notation (``exposes[0].binding.platform``)
    so the mismatch error can point at a line rather than at the file.
    """
    found: List[Tuple[str, str]] = []
    seen = set()

    def _add(token: object, source: str) -> None:
        cloud = canonical_cloud(token)
        if cloud and cloud not in seen:
            seen.add(cloud)
            found.append((cloud, source))

    # exposes[] data-plane bindings (most specific).
    for i, exposure in enumerate(contract.get("exposes") or []):
        binding = (exposure or {}).get("binding") or {}
        if isinstance(binding, dict):
            _add(binding.get("platform"), f"exposes[{i}].binding.platform")
            _add(binding.get("provider"), f"exposes[{i}].binding.provider")

    # Top-level binding — Snowflake-style + contracts that declare the cloud
    # once at the root via either ``platform`` or ``provider``.
    top_binding = contract.get("binding")
    if isinstance(top_binding, dict):
        _add(top_binding.get("platform"), "binding.platform")
        _add(top_binding.get("provider"), "binding.provider")

    for token, source in _build_declarations(contract):
        _add(token, source)

    # Region fallback: only consulted when nothing stronger was declared. A companion cloud
    # that did not opt in (a Kafka topic with no ``binding.properties.topic`` block, as an MSK
    # product names one) is not a declaration of a cloud, so the region still decides, as before.
    named = [
        c for c, _source in found if c not in COMPANION_CLOUDS or _companion_opted_in(contract, c)
    ]
    if not named:
        for region in candidate_regions(contract):
            if AWS_REGION_RE.match(region.strip().lower()):
                found.append(("aws", f"region {region}"))
                break

    # A companion is not "another cloud" for a build-only one: the Databricks build that runs
    # beside Kafka topics is still the contract's cloud.
    companions = [item for item in found if item[0] in COMPANION_CLOUDS]
    core = _without_build_only([item for item in found if item[0] not in COMPANION_CLOUDS])
    return [item for item in found if item in core or item in companions]


def _companion_opted_in(contract: Mapping[str, Any], cloud: str) -> bool:
    if cloud == "kafka":
        from .kafka_topics import declares_topic_block

        return declares_topic_block(contract)
    return True


def detect_clouds(contract: Mapping[str, Any]) -> List[str]:
    """The canonical clouds an automatic choice looks at, order-preserving.

    Every declared cloud (:func:`detect_cloud_declarations`) less a
    :data:`COMPANION_CLOUDS` one. A companion that is the only cloud stays only when the contract
    opted in (for ``kafka``: a ``binding.properties.topic`` block).
    """
    declared = detect_cloud_declarations(contract)
    kept = [(cloud, source) for cloud, source in declared if cloud not in COMPANION_CLOUDS]
    if kept:
        return [cloud for cloud, _source in kept]
    # Only a companion is declared. It is chosen without a flag only for a contract that opted
    # in: an existing product that names Kafka topics to describe them, and whose Flink job or
    # connector creates them, keeps the apply it has (and ``--provider kafka`` still names it).
    return [cloud for cloud, _source in declared if _companion_opted_in(contract, cloud)]


def check_provider_matches_contract(contract: Mapping[str, Any], requested: str) -> None:
    """Raise ``ProviderBindingMismatch`` if ``requested`` contradicts the contract.

    A no-op when ``requested`` is falsy or ``"auto"`` (nothing was
    overridden), and when the contract declares no cloud at all — the latter
    is the documented ``generate_iac_no_provider`` escape hatch, where
    ``--provider`` is the *only* way to name a target and there is nothing
    for it to contradict.
    """
    if not requested or requested == "auto":
        return
    declarations = detect_cloud_declarations(contract)
    if requested not in COMPANION_CLOUDS:
        # A companion's topics say nothing about where the rest of the contract applies, so
        # they never contradict another provider (``--provider local`` on a kafka-only
        # contract was, and stays, the way to apply it with no kafka pass).
        declarations = [d for d in declarations if d[0] not in COMPANION_CLOUDS]
    if not declarations:
        return
    if any(cloud == requested for cloud, _ in declarations):
        return
    raise ProviderBindingMismatch(
        requested=requested,
        detected=[cloud for cloud, _ in declarations],
        source=declarations[0][1],
    )
