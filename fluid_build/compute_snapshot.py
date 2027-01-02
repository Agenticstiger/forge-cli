# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The compute policy a release carries.

``fluid bundle`` packs the bytes of ``fluid.compute.yaml`` into the bundle, under the MANIFEST
digest, for a contract that targets Snowflake. A bundle is then read from that snapshot only,
never from the file on disk, so a release says which warehouses it was made for. ``fluid plan``
records what each Snowflake build's class is (:func:`plan_record`), and an apply of that plan runs
on what it records (``compute_run``). Nothing here starts a session.
"""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build import compute_policy as cp
from fluid_build.forge.core.bundle import (
    COMPUTE_POLICY_MEMBER,
    read_bundle_source,
    read_tar_member_bounded,
    validate_manifest,
)

__all__ = [
    "bundle_findings",
    "plan_record",
    "read_bundle_policy",
    "record_on_plan",
    "take",
    "targets_snowflake",
]


def _bindings(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    exposes = contract.get("exposes")
    held = [contract] + [e for e in (exposes if isinstance(exposes, list) else [])]
    return [
        binding
        for binding in (h.get("binding") for h in held if isinstance(h, Mapping))
        if isinstance(binding, Mapping)
        and str(binding.get("platform") or "").lower() == "snowflake"
    ]


def _builds(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    builds = contract.get("builds")
    return [b for b in (builds if isinstance(builds, list) else []) if isinstance(b, Mapping)]


def targets_snowflake(contract: Mapping[str, Any]) -> bool:
    """Whether the contract has a Snowflake binding or a build that runs on Snowflake."""
    return bool(_bindings(contract)) or any(cp.runs_on_snowflake(b) for b in _builds(contract))


def take(
    contract: Mapping[str, Any], contract_path: Any, env: Optional[str] = None
) -> Tuple[Optional[bytes], List[str]]:
    """``(the policy bytes to pack or None, warnings)`` for a bundle of ``contract``.

    Raises :class:`~fluid_build.compute_policy.ComputePolicyError` when the policy file at the
    workspace root cannot be used, whether or not a class is named: a bundle without it would run
    on other settings than the contract does. A contract that names a class is also refused with
    what ``fluid validate`` says about it. The one file that is left out with a warning is a
    policy above the trusted root, which is not this workspace's, for a contract naming no
    class."""
    # A bundle holds the contract as written; a compute class stands where its file has it.
    from fluid_build._contract_loader import contract_for_engines

    contract = contract_for_engines(contract, names=False)
    named = bool(cp.declared_classes(contract))
    if not named and not targets_snowflake(contract):
        return None, []
    data: Optional[bytes] = None
    policy: Optional[cp.ComputePolicy] = None
    problem: Optional[cp.ComputePolicyError] = None
    where = str(Path(str(contract_path)).resolve().parent)
    try:
        root, path = cp.locate(contract_path)
        where = str(root)
        if path is not None:
            data, policy = cp.read_policy(path)
    except cp.ComputePolicyError as exc:
        problem = exc
    if problem is not None and problem.kind != "compute-policy-outside-repository":
        raise cp.ComputePolicyError(
            problem.kind, f"{problem} {problem.remediation}".strip(), problem.remediation
        )
    if not named:
        if problem is None:
            return data, []
        return None, [
            f"The bundle carries no compute policy. {problem} {problem.remediation}".strip()
        ]
    findings = cp.contract_findings(
        contract, policy=policy, policy_problem=problem, where=where, environment=env
    )
    if findings:
        from fluid_build._written_places import text

        # Said by the caller, which is bundle or verify: name the places of the file here.
        raise cp.ComputePolicyError("compute-class-invalid", text(" ".join(findings), contract))
    return data, []


def _unusable_member() -> cp.ComputePolicyError:
    return cp.ComputePolicyError(
        "compute-policy-unreadable",
        f"{COMPUTE_POLICY_MEMBER} in the bundle is not a file the MANIFEST covers.",
        "Build the bundle again with fluid bundle.",
    )


def read_bundle_policy(bundle: Any) -> Optional[cp.ComputePolicy]:
    """The policy the bundle carries, or ``None`` for a bundle without one. Every member is
    checked against the MANIFEST before the policy is parsed, and the bytes parsed are bytes the
    MANIFEST names: a link or another non-file under the policy's name is refused.

    Raises :class:`ValueError` for a bundle that fails that check, and
    :class:`~fluid_build.compute_policy.ComputePolicyError` for a snapshot that is no policy."""
    validate_manifest(Path(bundle))
    with tarfile.open(bundle, mode="r:gz") as tar:
        members = [member for member in tar.getmembers() if member.name == COMPUTE_POLICY_MEMBER]
        if not members:
            return None
        manifest = json.loads(read_tar_member_bounded(tar, "MANIFEST.json").decode("utf-8"))
        expected = (manifest.get("files") or {}).get(COMPUTE_POLICY_MEMBER)
        if expected is None or not all(member.isreg() for member in members):
            raise _unusable_member()
        try:
            data = read_tar_member_bounded(tar, COMPUTE_POLICY_MEMBER, cap=cp.MAX_POLICY_BYTES)
        except ValueError:
            raise cp.ComputePolicyError(
                "compute-policy-too-large",
                f"{COMPUTE_POLICY_MEMBER} in the bundle is larger than "
                f"{cp.MAX_POLICY_BYTES // 1024} KB.",
                "A compute policy maps classes to warehouses; split what else it holds out.",
            ) from None
    if "sha256:" + hashlib.sha256(data).hexdigest() != expected:
        raise _unusable_member()
    return cp.parse_policy(data, source=cp.POLICY_FILENAME)


def bundle_findings(
    contract: Mapping[str, Any], bundle: Any, env: Optional[str] = None
) -> Optional[List[str]]:
    """What is wrong with the classes ``contract`` names, judged by the bundle's own snapshot and
    the environment the bundle was built for. A Snowflake contract also gets a snapshot that is
    no policy reported when it names no class, as ``fluid plan`` refuses it. ``None`` for a
    bundle without a snapshot."""
    problem: Optional[cp.ComputePolicyError] = None
    policy: Optional[cp.ComputePolicy] = None
    try:
        policy = read_bundle_policy(bundle)
        if policy is None:
            return None
    except cp.ComputePolicyError as exc:
        problem = exc
    built = (read_bundle_source(Path(bundle)) or {}).get("env")
    findings = cp.contract_findings(
        contract,
        policy=policy,
        policy_problem=problem,
        where="the bundle",
        environment=built or env,
    )
    if not findings and problem is not None and targets_snowflake(contract):
        return [f"{problem} {problem.remediation}".strip()]
    return findings


def record_on_plan(
    plan: Dict[str, Any], contract: Mapping[str, Any], source: Any, env: Optional[str], logger: Any
) -> None:
    """Add ``attribution.compute`` to ``plan``, before its digests. ``source`` is what
    ``fluid plan`` was given: a bundle is read from its snapshot, a contract file from the policy
    at its workspace root. A contract file whose policy cannot answer is planned without a record,
    with a warning; a bundle whose snapshot is no policy raises."""
    if not targets_snowflake(contract):
        return
    if str(source).lower().endswith((".tgz", ".tar.gz")):
        policy = read_bundle_policy(source)  # raises for a snapshot that is no policy
    else:
        try:
            path = cp.locate(source)[1]
            policy = cp.load_policy(path) if path is not None else None
        except cp.ComputePolicyError as exc:
            _warn_no_record(logger, exc)
            # A file above the trusted root is not this workspace's, as in a run of the contract.
            if exc.kind != "compute-policy-outside-repository" or cp.declared_classes(contract):
                _record_unresolved(plan, exc)
            return
    if policy is None:
        return
    try:
        rows = plan_record(contract, policy, env)
    except cp.ComputePolicyError as exc:
        _warn_no_record(logger, exc)
        _record_unresolved(plan, exc)
        return
    # An empty list too: it says a policy answered, so an apply of the plan runs as one of the
    # contract does.
    plan["attribution"]["compute"] = rows


def _record_unresolved(plan: Dict[str, Any], exc: cp.ComputePolicyError) -> None:
    """Say in the plan, under its digest, that a policy was there and could not answer: an
    apply of the plan is then refused, as an apply of the contract is."""
    plan["attribution"]["computeUnresolved"] = exc.kind


def _warn_no_record(logger: Any, exc: cp.ComputePolicyError) -> None:
    logger.warning("compute: the plan records no warehouse. %s %s", exc, exc.remediation)


def plan_record(
    contract: Mapping[str, Any], policy: cp.ComputePolicy, env: Optional[str]
) -> List[Dict[str, Any]]:
    """``attribution.compute`` of a plan: what the policy says for each Snowflake build whose
    runner applies a class (``compute_run.runner_kind``). A build that names no class is left
    out when the contract names a warehouse for it, which comes before the policy's default
    class. A dbt build records no statement timeouts: no run of it sets one.

    Raises :class:`~fluid_build.compute_policy.ComputePolicyError` when a class or environment
    cannot be resolved."""
    from fluid_build.compute_run import DBT

    return [
        {
            "build": d.build,
            "class": d.class_name,
            "source": d.source,
            "environment": d.environment,
            "warehouse": d.warehouse,
            "statementTimeoutSeconds": None if d.runner == DBT else d.statement_timeout_seconds,
            "statementQueuedTimeoutSeconds": (
                None
                if d.runner == DBT
                else policy.snowflake_classes[d.class_name].statement_queued_timeout_seconds
            ),
        }
        for d in cp.build_decisions(contract, policy, env, applied_only=True)
        if d.class_name is not None
    ]
